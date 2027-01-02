"""Payment correction requests through the API."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.db import connection, connections
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.course.models import Course
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead import payment_edits
from apps.lead.models import Enrollment, EnrollmentHistory, Lead, Notification, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id, use_workspace
from apps.workspace.models import Workspace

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

    def edit(self, expect, payment=None, action='request-change', **body):
        payment = payment or self.payment
        response = self.client.post(self._url(self.enrollment, f'payments/{payment.id}/{action}/'), body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def apply(self, **body):
        self._as(self.asker)
        data = self.edit(202, **body)
        self._as(self.approver)
        reply = self.client.post(f"/api/payment-changes/{data['change']['id']}/approve/")
        self.assertEqual(reply.status_code, 200, reply.data)
        self._as(self.admin)
        return reply.data

    def test_approval_reissues_receipt_and_records_history(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        data = self.apply(amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                          transaction_reference='TX-1', reason='Typed 5000, paid 6000')
        self.assertEqual(data['status'], 'approved')
        self.assertEqual(data['summary'][0], 'Amount: NPR 5,000 → NPR 6,000')
        detail = self.client.get(self._url(self.enrollment, f'payments/{self.payment.pk}/')).data
        self.assertEqual((detail['amount'], detail['edit_count']), ('6000.00', 1))
        self.assertIsNone(detail['pending_change'])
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
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='correct_payment')
        self.assertIn('Typed 5000, paid 6000', row.reason)
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))

    def test_a_note_alone_keeps_the_receipt(self):
        receipt = self.receipts()
        self.apply(notes='Paid by the father', reason='Note')
        self.assertEqual(self.receipts(), receipt)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.notes, 'Paid by the father')

    def test_it_waits_and_applies_when_approved(self):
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
        self.assertTrue(Notification.objects.filter(recipient=self.approver, title='Payment correction to review').exists())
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
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='correct_payment')
        self.assertEqual(row.performed_by, self.approver)
        self.assertIn('Asked by Asker', row.reason)
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment correction approved').exists())

    def test_rejected_or_cancelled_changes_nothing(self):
        self._as(self.asker)
        first = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(f'/api/payment-changes/{first}/reject/', {'reason': 'Bank shows 5000'})
        self.assertEqual((rejected.data['status'], rejected.data['reject_reason']), ('rejected', 'Bank shows 5000'))
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment correction rejected').exists())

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
        self.apply(amount='30000', reason='Paid in full')
        self.assertIn('Nothing changed', str(self.edit(400, amount='30000', reason='x')))
        self.assertIn('Say why', str(self.edit(400, amount='100', reason=' ')['reason']))
        self.assertIn('more than 0', str(self.edit(400, amount='0', reason='x')['amount']))
        inactive = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('in use', str(self.edit(400, account=inactive.id, reason='x')['account']))
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', str(self.edit(400, amount='100', reason='x')))
        self.apply(transaction_reference='FP-9', reason='Reference')
        Payment.objects.filter(pk=self.payment.pk).update(status='voided')
        self.assertIn('voided payment', str(self.edit(400, notes='x', reason='x')))
        nobody = self._person('Nobody', *SEE)
        self._as(nobody)
        self.edit(403, notes='x', reason='x')

    def test_an_edit_made_meanwhile_stops_the_approval(self):
        self._as(self.asker)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        # Even a field outside the requested diff invalidates the snapshot.
        Payment.objects.filter(pk=self.payment.pk).update(notes='Bank called')
        self._as(self.approver)
        refused = self.client.post(f'/api/payment-changes/{change}/approve/')
        self.assertEqual(refused.status_code, 400)
        self.assertIn('changed since', str(refused.data))
        self.assertEqual(PaymentChange.objects.get(pk=change).status, 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_only_live_payments_can_be_corrected(self):
        for status in ('failed', 'refunded', 'voided'):
            with self.subTest(status=status):
                Payment.objects.filter(pk=self.payment.pk).update(status=status)
                self.edit(400, notes='x', reason='Typo')
        self.assertFalse(PaymentChange.objects.exists())

    def test_admin_cannot_decide_own_request_even_using_legacy_edit(self):
        data = self.edit(202, action='edit', notes='Checked', reason='Update')
        url = f"/api/payment-changes/{data['change']['id']}/"
        self.assertFalse(data['change']['can_decide'])
        for action in ('approve', 'reject'):
            self.assertEqual(self.client.post(url + action + '/', {'reason': 'No'}).status_code, 403)
        self.assertEqual(self.client.post(url + 'cancel/').status_code, 200)

    def test_permissions_and_requester_history(self):
        self._as(self.approver)
        self.edit(403, notes='x', reason='x')
        self._as(self.asker)
        pk = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)
        self._as(self.approver)
        url = f'/api/payment-changes/{pk}/reject/'
        self.assertEqual(self.client.post(url, {'reason': '   '}).status_code, 400)
        self.assertEqual(self.client.post(url, {'reason': 'Incorrect'}).status_code, 200)
        self._as(self.asker)
        rows = self.client.get('/api/payment-changes/?mine=true').data['results']
        self.assertEqual(rows[0]['reject_reason'], 'Incorrect')
        self._as(self._person('Other', *SEE))
        self.assertEqual(self.client.get('/api/payment-changes/?mine=true').data['count'], 0)
        self.assertEqual(self.client.get('/api/payment-changes/', {'payment': self.payment.pk}).data['count'], 0)

    def test_other_workspace_is_not_found(self):
        self._as(self.asker)
        pk = self.edit(202, notes='New', reason='Note')['change']['id']
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.admin)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = 'masterclass'
        self.assertEqual(self.client.get('/api/payment-changes/').data['count'], 0)
        for action in ('approve', 'reject', 'cancel'):
            reply = self.client.post(f'/api/payment-changes/{pk}/{action}/', {'reason': 'No'})
            self.assertEqual(reply.status_code, 404)

    def test_void_and_delete_keep_outdated_request(self):
        self.edit(202, notes='New', reason='Note')
        url = self._url(self.enrollment, f'payments/{self.payment.pk}/')
        self.assertEqual(self.client.post(url + 'void/', {'reason': 'Duplicate'}).status_code, 200)
        self.assertEqual(PaymentChange.objects.get().status, 'outdated')
        other = self._student(self._batch('Python B2'), paid='5000')
        self.enrollment = other
        payment = other.payments.get()
        self.edit(202, payment=payment, amount='6000', reason='Wrong amount')
        self.assertEqual(self.client.delete(self._url(other, f'payments/{payment.pk}/?reason=Duplicate')).status_code, 204)
        rows = self.client.get('/api/payment-changes/?status=outdated').data['results']
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]['payment'])
        self.assertEqual(rows[0]['enrollment'], other.pk)

    def test_pending_amount_and_revalidation(self):
        pending = Payment.objects.create(enrollment=self.enrollment, payment_date=timezone.now(), amount=4000)
        self.edit(400, payment=pending, amount='25000.01', reason='Too high')
        pk = self.edit(202, payment=pending, amount='25000', reason='Correct')['change']['id']
        Payment.objects.create(enrollment=self.enrollment, payment_date=timezone.now(), amount=1)
        self._as(self.approver)
        url = f'/api/payment-changes/{pk}/approve/'
        self.assertIn('amount', self.client.post(url).data)
        pending.refresh_from_db()
        self.assertEqual(pending.amount, 4000)
        self.assertFalse(pending.invoices.exists())

    def test_reference_keeps_receipt_and_date_replaces_it(self):
        original = self.receipts()
        self.apply(transaction_reference='TRX-1', reason='Reference')
        self.assertEqual(self.receipts(), original)
        self.apply(payment_date=(timezone.now() - timedelta(days=1)).isoformat(), reason='Date')
        self.assertEqual(self.receipts('cancelled'), original)
        self.assertEqual(len(self.receipts()), 1)

    def test_failure_rolls_back_and_retry_can_apply_only_once(self):
        original = self.receipts()
        pk = self.edit(202, amount='6000', reason='Typo')['change']['id']
        self._as(self.approver)
        url = f'/api/payment-changes/{pk}/approve/'
        with patch('apps.lead.services.reissue_receipt', side_effect=RuntimeError('Receipt failed')):
            with self.assertRaises(RuntimeError):
                self.client.post(url)
        self.assertEqual(self.receipts(), original)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, 5000)
        self.assertEqual(PaymentChange.objects.get().status, 'pending')
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)

    def test_list_queries_do_not_grow_per_payment(self):
        self.edit(202, notes='One', reason='New')
        urls = ['/api/payment-changes/', '/api/payments/', self._url(self.enrollment, 'payments/')]
        counts = {}
        for url in urls:
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).data['count'], 1)
            counts[url] = len(queries)
        for i in range(3):
            payment = Payment.objects.create(enrollment=self.enrollment, payment_date=timezone.now(), amount=100)
            self.edit(202, payment=payment, notes=str(i), reason='New')
        for url in urls:
            with self.assertNumQueries(counts[url]):
                self.assertEqual(self.client.get(url).data['count'], 4)


@skipUnlessDBFeature('has_select_for_update')
class ConcurrentApprovalTests(TransactionTestCase):
    def test_only_one_approver_applies_the_change(self):
        from rest_framework.exceptions import ValidationError

        workspace = Workspace.objects.create(name='Race', slug='race')
        with use_workspace(workspace.pk):
            requester, first, second = [
                User.objects.create_superuser(email=f'{name}@test.invalid', name=name)
                for name in ('Requester', 'First', 'Second')
            ]
            enrollment = Enrollment.objects.create(
                lead=Lead.objects.create(full_name='Demo', phone='9800000111'),
                course=Course.objects.create(name='Python', full_amount=30000),
                enrollment_date=timezone.localdate(), listed_fee=30000, agreed_amount=30000,
            )
            payment = Payment.objects.create(
                enrollment=enrollment, payment_date=timezone.now(), amount=5000, status='pending',
            )
            change = payment_edits.ask(payment, data={'amount': 6000}, reason='Typo', actor=requester)
        ready = Barrier(2, timeout=10)

        def decide(actor):
            try:
                with use_workspace(workspace.pk):
                    original = PaymentChange.objects.get(pk=change.pk)
                    ready.wait()
                    payment_edits.approve(original, actor=actor)
                    return 'applied'
            except ValidationError as error:
                if 'already approved' not in str(error.detail).lower():
                    raise
                return 'already approved'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(decide, [first, second]), ['applied', 'already approved'])
        payment.refresh_from_db()
        self.assertEqual(payment.amount, 6000)
        self.assertFalse(payment.invoices.exists())
        self.assertEqual(enrollment.history.filter(action='correct_payment').count(), 1)
