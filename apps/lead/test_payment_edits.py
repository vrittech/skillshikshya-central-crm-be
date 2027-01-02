"""Requirement 20: editing a payment. A correction waits until a second person,
with lead.approve_paymentchangerequest, approves it."""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChange
from apps.lead.services import void_payment
from apps.workspace.models import Workspace
from apps.workspace.context import default_workspace_id

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')


class PaymentEditTests(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, 'lead.add_paymentchange')
        self.approver = self._person('Approver', *SEE, 'lead.change_payment', 'lead.approve_paymentchangerequest')

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pe.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def edit(self, expect, payment=None, **body):
        payment = payment or self.payment
        response = self.client.post(self._url(self.enrollment, f'payments/{payment.id}/edit/'), body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def correct(self, **body):
        """One person asks, another approves. Returns the approved change."""
        self._as(self.asker)
        change = self.edit(202, **body)['change']['id']
        self._as(self.approver)
        response = self.client.post(f'/api/payment-changes/{change}/approve/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def test_an_approved_correction_makes_a_new_receipt_and_history(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        data = self.correct(amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                            transaction_reference='TX-1', reason='Typed 5000, paid 6000')
        self.assertEqual(data['status'], 'approved')
        self.assertEqual(data['summary'][0], 'Amount: NPR 5,000 → NPR 6,000')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.account, self.payment.transaction_reference),
                         (Decimal('6000'), self.bank, 'TX-1'))
        self.assertEqual(self.payment.payment_date, when)
        # The old receipt is cancelled and a new one made.
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertIn('Typed 5000, paid 6000', row.reason)
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))

    def test_a_note_alone_keeps_the_receipt(self):
        receipt = self.receipts()
        self.correct(notes='Paid by the father', reason='Note')
        self.assertEqual(self.receipts(), receipt)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.notes, 'Paid by the father')

    def test_without_the_right_it_waits_and_applies_when_approved(self):
        self._as(self.asker)
        with self.captureOnCommitCallbacks(execute=True):
            data = self.edit(202, amount='7000', reason='Wrong amount')
        self.assertFalse(data['applied'])
        self.assertEqual((data['change']['status'], data['change']['can_cancel'], data['change']['can_decide']),
                         ('pending', True, False))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertEqual(data['payment']['pending_change']['summary'], ['Amount: NPR 5,000 → NPR 7,000'])
        # One at a time.
        self.assertIn('already waiting', str(self.edit(400, amount='8000', reason='Again')))
        # Approvers hear of it; the asker can't approve.
        self.assertTrue(Notification.objects.filter(recipient=self.approver, title='Payment edit to approve').exists())
        self.assertFalse(Notification.objects.filter(recipient=self.asker).exists())
        url = f"/api/payment-changes/{data['change']['id']}/"
        self.assertEqual(self.client.post(f'{url}approve/').status_code, 403)

        self._as(self.approver)
        listed = self.client.get('/api/payment-changes/', {'status': 'pending', 'lead': self.enrollment.lead_id})
        self.assertEqual([row['id'] for row in listed.data['results']], [data['change']['id']])
        self.assertTrue(listed.data['results'][0]['can_decide'])
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.client.post(f'{url}approve/')
        self.assertEqual((approved.status_code, approved.data['status']), (200, 'approved'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('7000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertEqual(row.performed_by, self.approver)
        self.assertIn('Asked by Asker', row.reason)
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment edit approved').exists())

    def test_rejected_or_cancelled_changes_nothing(self):
        self._as(self.asker)
        first = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(f'/api/payment-changes/{first}/reject/', {'reason': 'Bank shows 5000'})
        self.assertEqual((rejected.data['status'], rejected.data['reject_reason']), ('rejected', 'Bank shows 5000'))
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment edit rejected').exists())

        self._as(self.asker)
        second = self.edit(202, notes='x', reason='Note')['change']['id']
        self._as(self.approver)
        self.assertEqual(self.client.post(f'/api/payment-changes/{second}/cancel/').status_code, 403)
        self._as(self.asker)
        self.assertEqual(self.client.post(f'/api/payment-changes/{second}/cancel/').data['status'], 'cancelled')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.notes), (Decimal('5000'), None))
        self.assertEqual(self.client.post(f'/api/payment-changes/{second}/cancel/').status_code, 400)

    def test_refusals(self):
        # Fee 30000: this payment can be at most 30000 (25000 left + its own 5000).
        self.assertIn('more than what is left', str(self.edit(400, amount='30001', reason='x')['amount']))
        self.correct(amount='30000', reason='Paid in full')
        self.assertIn('Nothing changed', str(self.edit(400, amount='30000', reason='x')))
        self.assertIn('Say why', str(self.edit(400, amount='100', reason=' ')['reason']))
        self.assertIn('more than 0', str(self.edit(400, amount='0', reason='x')['amount']))
        inactive = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('in use', str(self.edit(400, account=inactive.id, reason='x')['account']))
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', str(self.edit(400, amount='100', reason='x')))
        self.correct(transaction_reference='FP-9', reason='Reference')
        Payment.objects.filter(pk=self.payment.pk).update(status='voided')
        self.assertIn('voided payment', str(self.edit(400, notes='x', reason='x')))
        nobody = self._person('Nobody', *SEE)
        self._as(nobody)
        self.edit(403, notes='x', reason='x')

    def test_an_edit_made_meanwhile_stops_the_approval(self):
        self._as(self.asker)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        PaymentChange.objects.filter(pk=change).update(status='cancelled')
        self._as(self.approver)
        self.correct(amount='6000', reason='Fixed in between')
        PaymentChange.objects.filter(pk=change).update(status='pending')
        refused = self.client.post(f'/api/payment-changes/{change}/approve/')
        self.assertEqual(refused.status_code, 400)
        self.assertIn('changed since', str(refused.data))
        self.assertEqual(PaymentChange.objects.get(pk=change).status, 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('6000'))

    def test_asking_never_applies_at_once_even_for_an_approver(self):
        self._as(self.approver)
        data = self.edit(202, amount='6000', reason='My own mistake')
        self.assertFalse(data['applied'])
        self.assertFalse(data['change']['can_decide'])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_nobody_decides_their_own_request_not_even_the_super_admin(self):
        boss = User.objects.create_superuser(email='boss@pe.test', name='Boss', password='x')
        boss.workspaces.add(default_workspace_id())
        for person in (self.approver, boss):
            self._as(person)
            change = self.edit(202, amount='6000', reason='Mine')['change']['id']
            for action in ('approve', 'reject'):
                response = self.client.post(f'/api/payment-changes/{change}/{action}/')
                self.assertEqual(response.status_code, 403, response.data)
            self.assertEqual(self.client.post(f'/api/payment-changes/{change}/cancel/').status_code, 200)

    def test_voiding_the_payment_makes_the_request_outdated(self):
        self._as(self.asker)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        void_payment(self.payment, reason='Test', user=self.approver)
        self.assertEqual(PaymentChange.objects.get(pk=change).status, 'outdated')
        self._as(self.approver)
        self.assertEqual(self.client.post(f'/api/payment-changes/{change}/approve/').status_code, 400)

    def test_a_reference_alone_keeps_the_receipt(self):
        receipt = self.receipts()
        self.correct(transaction_reference='TX-9', reason='Reference')
        self.assertEqual(self.receipts(), receipt)

    def test_the_inbox_needs_the_approve_right(self):
        self._as(self.asker)
        self.edit(202, amount='7000', reason='Wrong amount')
        url, waiting = '/api/payment-changes/', {'status': 'pending'}
        self._as(self._person('Viewer', 'lead.view_payment'))
        self.assertEqual(self.client.get(url, waiting).data['count'], 0)
        self._as(self._person('Manager', 'lead.approve_paymentchangerequest'))
        self.assertEqual(self.client.get(url, waiting).data['count'], 1)

    def test_rejecting_needs_a_reason(self):
        self._as(self.asker)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self._as(self.approver)
        response = self.client.post(f'/api/payment-changes/{change}/reject/', {'reason': ' '})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(PaymentChange.objects.get(pk=change).status, 'pending')

    def test_the_inbox_runs_the_same_queries_for_more_requests(self):
        self._as(self.asker)
        self.edit(202, amount='7000', reason='One')
        self._as(self.approver)
        url = '/api/payment-changes/?status=pending'
        self.client.get(url)
        with CaptureQueriesContext(connection) as one:
            self.client.get(url)
        expected = len(one)  # read now: the next request clears the query log
        self.assertGreater(expected, 0)
        for number in range(3):
            payment = Payment.objects.create(
                enrollment=self.enrollment, amount=100 + number, status='pending',
                payment_date=timezone.now(), payment_method='cash',
            )
            PaymentChange.objects.create(
                payment=payment, before={'notes': None}, after={'notes': 'x'},
                reason='More', requested_by=self.asker,
            )
        self._as(self.approver)
        self.client.get(url)
        with self.assertNumQueries(expected):
            response = self.client.get(url)
        self.assertEqual(len(response.data['results']), 4)

    def test_a_request_from_another_workspace_is_not_found(self):
        self._as(self.asker)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self.approver.workspaces.add(Workspace.objects.get(slug='masterclass'))
        self.client.force_authenticate(None)
        self.client.credentials(
            HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.approver)}', HTTP_X_WORKSPACE='masterclass',
        )
        for action in ('approve', 'reject'):
            response = self.client.post(f'/api/payment-changes/{change}/{action}/', {'reason': 'No'})
            self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(PaymentChange._base_manager.get(pk=change).status, 'pending')
