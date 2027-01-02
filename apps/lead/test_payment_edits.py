"""Payment correction requests (US-1/3/4).

Asking requires lead.change_payment and always creates a pending request.
Approving/rejecting requires lead.approve_paymentchangerequest and cannot be self.
"""
from datetime import timedelta
from decimal import Decimal

from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.utils import timezone

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')


class PaymentEditTests(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, 'lead.change_payment')
        self.approver = self._person('Approver', *SEE, 'lead.approve_paymentchangerequest')

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pe.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def edit(self, expect, payment=None, **body):
        payment = payment or self.payment
        response = self.client.post(self._url(self.enrollment, f'payments/{payment.id}/edit/'), body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def test_ask(self):
        self._as(self.asker)
        with self.captureOnCommitCallbacks(execute=True):
            data = self.edit(202, amount='6000', reason='Typed 5000, paid 6000')
        self.assertFalse(data['applied'])
        self.assertEqual(data['change']['status'], 'pending')
        self.assertIsNotNone(data['payment']['pending_change'])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))  # not applied yet
        self.assertTrue(Notification.objects.filter(recipient=self.approver, title='Payment edit to approve').exists())

    def test_nothing_changed_refusal(self):
        self._as(self.asker)
        resp = self.client.post(self._url(self.enrollment, f'payments/{self.payment.id}/edit/'),
                                {'amount': '5000', 'reason': 'no change'}, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_amount_too_high(self):
        self._as(self.asker)
        resp = self.client.post(self._url(self.enrollment, f'payments/{self.payment.id}/edit/'),
                                {'amount': '30001', 'reason': 'too much'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('more than what is left', str(resp.data))

    def test_one_waiting_request_per_payment(self):
        self._as(self.asker)
        self.edit(202, amount='7000', reason='Wrong amount')
        resp = self.client.post(self._url(self.enrollment, f'payments/{self.payment.id}/edit/'),
                                {'amount': '8000', 'reason': 'Again'}, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('already waiting', str(resp.data))

    def test_approve(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        self._as(self.asker)
        data = self.edit(202, amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                         transaction_reference='TX-1', reason='Typed 5000, paid 6000')
        change_id = data['change']['id']

        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.client.post(f'/api/payment-changes/{change_id}/approve/')
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.data['status'], 'approved')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.account, self.payment.transaction_reference),
                         (Decimal('6000'), self.bank, 'TX-1'))
        self.assertEqual(self.payment.payment_date, when)
        # Old receipt cancelled and a new one made.
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertIn('Typed 5000, paid 6000', row.reason)
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))

    def test_reject(self):
        self._as(self.asker)
        data = self.edit(202, amount='7000', reason='Wrong amount')
        change_id = data['change']['id']
        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(f'/api/payment-changes/{change_id}/reject/', {'reason': 'Bank shows 5000'}, format='json')
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual((rejected.data['status'], rejected.data['reject_reason']), ('rejected', 'Bank shows 5000'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment edit rejected').exists())

    def test_self_approval_refused(self):
        # Approver has approve right but is also the requester - must not be able to approve own request.
        self._as(self.approver)
        # give approver ask right too to create request
        self.approver = give_rights(self.approver, *SEE, 'lead.approve_paymentchangerequest', 'lead.change_payment')
        data = self.edit(202, amount='7000', reason='Wrong amount')
        change_id = data['change']['id']
        resp = self.client.post(f'/api/payment-changes/{change_id}/approve/')
        self.assertEqual(resp.status_code, 403)
        resp2 = self.client.post(f'/api/payment-changes/{change_id}/reject/', {'reason': 'no'}, format='json')
        self.assertEqual(resp2.status_code, 403)

    def test_outdated_after_a_void(self):
        self._as(self.asker)
        data = self.edit(202, amount='7000', reason='Wrong amount')
        change_id = data['change']['id']
        # void the payment
        self._as(self.asker)
        void = self.client.post(self._url(self.enrollment, f'payments/{self.payment.id}/void/'),
                                {'reason': 'mistake'}, format='json')
        self.assertEqual(void.status_code, 200)
        change = PaymentChange.objects.get(pk=change_id)
        self.assertEqual(change.status, PaymentChange.Status.OUTDATED)

    def test_workspace_scoping(self):
        # create a request in current workspace
        self._as(self.asker)
        data = self.edit(202, amount='7000', reason='Wrong amount')
        change_id = data['change']['id']

        # other workspace should not see it
        from apps.workspace.models import Workspace
        from apps.workspace.context import use_workspace
        from apps.lead.payment_edits import PaymentChangeViewSet
        from rest_framework.test import APIRequestFactory, force_authenticate

        ws2 = Workspace.objects.create(name='Other WS', slug='other-ws')
        other = User.objects.create_user(email='other@pe.test', name='Other', password='x')
        other.workspaces.add(ws2)
        other = give_rights(other, *SEE, 'lead.approve_paymentchangerequest')

        factory = APIRequestFactory()
        req = factory.get('/api/payment-changes/', {'status': 'pending'})
        force_authenticate(req, user=other)
        with use_workspace(ws2.id):
            resp = PaymentChangeViewSet.as_view({'get': 'list'})(req)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(change_id, [r['id'] for r in resp.data['results']])

        req2 = factory.post(f'/api/payment-changes/{change_id}/approve/')
        force_authenticate(req2, user=other)
        with use_workspace(ws2.id):
            resp2 = PaymentChangeViewSet.as_view({'post': 'approve'})(req2, pk=change_id)
        self.assertEqual(resp2.status_code, 404)

    def test_receipt_reissued_on_amount_change(self):
        old_receipt = self.receipts()
        self._as(self.asker)
        data = self.edit(202, amount='6000', reason='fix amount')
        self._as(self.approver)
        self.client.post(f'/api/payment-changes/{data["change"]["id"]}/approve/')
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)

    def test_inbox_list_fixed_query_count(self):
        # create multiple pending requests
        admin = self.admin
        for i in range(2):
            e = self._student(self._batch(f'B{i}'), paid='1000')
            p = e.payments.get()
            self._as(self.asker)
            self.client.post(self._url(e, f'payments/{p.id}/edit/'), {'amount': '2000', 'reason': f'r{i}'}, format='json')
            self._as(admin)
        self._as(self.approver)
        with CaptureQueriesContext(connection) as ctx2:
            r1 = self.client.get('/api/payment-changes/', {'status': 'pending'})
        self.assertEqual(r1.status_code, 200)
        self.assertGreaterEqual(len(r1.data['results']), 2)

        self._as(admin)
        for i in range(2, 5):
            e = self._student(self._batch(f'B{i}'), paid='1000')
            p = e.payments.get()
            self._as(self.asker)
            self.client.post(self._url(e, f'payments/{p.id}/edit/'), {'amount': '2000', 'reason': f'r{i}'}, format='json')
            self._as(admin)
        self._as(self.approver)
        with CaptureQueriesContext(connection) as ctx5:
            r2 = self.client.get('/api/payment-changes/', {'status': 'pending'})
        self.assertEqual(r2.status_code, 200)
        self.assertGreaterEqual(len(r2.data['results']), 5)
        self.assertEqual(len(ctx5), len(ctx2))
