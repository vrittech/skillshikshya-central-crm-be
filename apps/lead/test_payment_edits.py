"""Payment correction requests, decisions and balances."""
from datetime import timedelta
from decimal import Decimal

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

    def request_change(self, **body):
        self._as(self.asker)
        return self.edit(202, reason='Bank statement correction', **body)['change']['id']

    def decide(self, change, action, **body):
        self._as(self.approver)
        return self.client.post(f'/api/payment-changes/{change}/{action}/', body, format='json')

    def test_approval_updates_balance_history_and_receipt(self):
        original = self.receipts()
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        with self.captureOnCommitCallbacks(execute=True):
            change = self.request_change(amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                                         transaction_reference='TX-1')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertTrue(Notification.objects.filter(recipient=self.approver).exists())
        with self.captureOnCommitCallbacks(execute=True):
            result = self.decide(change, 'approve')
        self.assertEqual((result.status_code, result.data['status']), (200, 'approved'))
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.account, self.payment.payment_date),
                         (Decimal('6000'), self.bank, when))
        self.assertEqual(self.receipts('cancelled'), original)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), original)
        self.assertEqual(self.enrollment.remaining_amount, Decimal('24000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertEqual((row.before['amount'], row.after['amount'], row.performed_by),
                         ('5000.00', '6000.00', self.approver))
        self.assertEqual(row.get_action_display(), 'Payment corrected')
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment edit approved').exists())

    def test_reference_and_note_keep_receipt(self):
        original = self.receipts()
        change = self.request_change(transaction_reference='TX-2', notes='Paid by father')
        self.assertEqual(self.decide(change, 'approve').data['status'], 'approved')
        self.assertEqual(self.receipts(), original)

    def test_separate_requester_and_approver_even_with_both_rights(self):
        self._as(self.admin)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        for action in ('approve', 'reject'):
            self.assertEqual(self.client.post(f'/api/payment-changes/{change}/{action}/').status_code, 403)
        mine = self.client.get('/api/payment-changes/', {'mine': 'true'})
        self.assertEqual([row['id'] for row in mine.data['results']], [change])
        self._as(self.asker)
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)
        mine = self.client.get('/api/payment-changes/', {'mine': 'true'})
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine.data['results'], [])
        self.assertEqual(self.client.post(f'/api/payment-changes/{change}/approve/').status_code, 403)
        self.assertEqual(self.decide(change, 'reject', reason='Bank shows 5000').data['status'], 'rejected')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_one_waiting_and_cancel(self):
        change = self.request_change(amount='7000')
        self.assertIn('already waiting', str(self.edit(400, amount='8000', reason='Again')))
        self.assertEqual(self.decide(change, 'cancel').status_code, 403)
        self._as(self.asker)
        self.assertEqual(self.client.post(f'/api/payment-changes/{change}/cancel/').data['status'], 'cancelled')

    def test_stale_amount_and_balance_are_outdated(self):
        change = self.request_change(notes='Correct note')
        Payment.objects.filter(pk=self.payment.pk).update(amount=Decimal('6000'))
        self.assertEqual(self.decide(change, 'approve').data['status'], 'outdated')
        change = self.request_change(amount='29000')
        self.enrollment.payments.create(amount=Decimal('3000'), status='pending', payment_date=timezone.now())
        self.assertEqual(self.decide(change, 'approve').data['status'], 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('6000'))

    def test_void_and_delete_expire_waiting_requests(self):
        from apps.lead.services import void_payment
        from apps.lead.hard_delete import delete_payment

        change = self.request_change(notes='Note')
        void_payment(self.payment, reason='Duplicate', user=self.admin)
        self.assertEqual(PaymentChange._base_manager.get(pk=change).status, 'outdated')
        self.assertEqual(self.decide(change, 'approve').status_code, 400)
        other = self.enrollment.payments.create(amount=Decimal('1000'), status='pending', payment_date=timezone.now())
        self._as(self.asker)
        change = self.edit(202, payment=other, amount='1200', reason='Wrong amount')['change']['id']
        delete_payment(other, reason='Duplicate', user=self.admin)
        row = PaymentChange._base_manager.get(pk=change)
        self.assertIsNone(row.payment_id)
        self.assertEqual(row.status, 'outdated')
        self._as(self.approver)
        result = self.client.get('/api/payment-changes/', {'status': 'outdated'})
        self.assertIn(change, [r['id'] for r in result.data['results']])

    def test_status_change_expires_request(self):
        change = self.request_change(notes='Correct note')
        Payment.objects.filter(pk=self.payment.pk).update(status='pending')
        result = self.decide(change, 'approve')
        self.assertEqual(result.data['status'], 'outdated')
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.notes)

    def test_rejection_reason_is_visible_to_requester(self):
        change = self.request_change(notes='Correct note')
        self.decide(change, 'reject', reason='Check the statement')
        self._as(self.asker)
        url = self._url(self.enrollment, f'payments/{self.payment.pk}/')
        self.assertEqual(self.client.get(url).data['latest_rejection']['reason'], 'Check the statement')
        self._as(self.approver)
        self.assertIsNone(self.client.get(url).data['latest_rejection'])

    def test_rejection_requires_a_reason(self):
        change = self.request_change(notes='Correct note')
        response = self.decide(change, 'reject', reason='  ')
        self.assertEqual(response.status_code, 400)
        self.assertIn('reason', response.data)
        self.assertEqual(PaymentChange._base_manager.get(pk=change).status, 'pending')
        response = self.decide(change, 'reject', reason='The bank statement does not match.')
        self.assertEqual((response.status_code, response.data['status']), (200, 'rejected'))

    def test_validation(self):
        self._as(self.asker)
        self.assertIn('more than what is left', str(self.edit(400, amount='30001', reason='x')['amount']))
        self.assertIn('Nothing changed', str(self.edit(400, amount='5000', reason='x')))
        self.assertIn('Say why', str(self.edit(400, amount='100', reason=' ')['reason']))
        self.assertIn('more than 0', str(self.edit(400, amount='0', reason='x')['amount']))
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', str(self.edit(400, amount='100', reason='x')))
        nobody = self._person('Nobody', *SEE)
        self._as(nobody)
        self.edit(403, notes='x', reason='x')

    def test_pending_total_uses_prefetched_payments(self):
        from apps.lead.models import Enrollment

        self.enrollment.payments.create(amount=Decimal('4000'), status='pending', payment_date=timezone.now())
        enrollment = Enrollment.objects.prefetch_related('payments', 'adjustments').get(pk=self.enrollment.pk)
        with self.assertNumQueries(0):
            self.assertEqual(enrollment.pending_total, Decimal('4000'))
            self.assertEqual(enrollment.total_paid, Decimal('5000'))
            self.assertEqual(enrollment.remaining_amount, Decimal('25000'))
        self._as(self.admin)
        response = self.client.get(self._url(self.enrollment, '').rstrip('/') + '/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['pending_total'], '4000.00')

    def test_pending_total_ignores_successful_and_voided_payments(self):
        from apps.lead.models import Enrollment

        self.enrollment.payments.create(amount=Decimal('4000'), status='pending', payment_date=timezone.now())
        self.enrollment.payments.create(amount=Decimal('3000'), status='voided', payment_date=timezone.now())
        enrollment = Enrollment.objects.prefetch_related('payments').get(pk=self.enrollment.pk)
        self.assertEqual(enrollment.pending_total, Decimal('4000'))

    def test_corrections_inbox_query_count_does_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.request_change(notes='One')
        self._as(self.approver)
        with CaptureQueriesContext(connection) as one:
            self.client.get('/api/payment-changes/')
        second_payment = self.enrollment.payments.create(
            amount=Decimal('1000'), status='pending', payment_date=timezone.now(),
        )
        self._as(self.asker)
        self.edit(202, payment=second_payment, notes='Two', reason='Correction')
        self._as(self.approver)
        with CaptureQueriesContext(connection) as two:
            self.client.get('/api/payment-changes/')
        self.assertEqual(len(one), len(two))

    def test_payments_list_query_count_does_not_grow_with_rows(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self._as(self.approver)
        # Prime the permission cache so the comparison measures list queries.
        self.client.get('/api/payments/')
        with CaptureQueriesContext(connection) as one:
            self.client.get('/api/payments/')
        self.enrollment.payments.create(amount=Decimal('1000'), status='pending', payment_date=timezone.now())
        with CaptureQueriesContext(connection) as two:
            self.client.get('/api/payments/')
        self.assertEqual(len(one), len(two))

    def test_correction_from_another_workspace_is_not_visible(self):
        from apps.workspace.models import Workspace

        other = Workspace.objects.create(slug='correction-other', name='Other workspace')
        change = PaymentChange._base_manager.create(
            workspace=other,
            payment=self.payment,
            payment_snapshot={'payment': self.payment.pk, 'enrollment': self.enrollment.pk, 'lead': self.enrollment.lead_id},
            before={'notes': None}, after={'notes': 'Other workspace'},
            reason='Workspace isolation', requested_by=self.asker,
        )
        self._as(self.approver)
        self.assertEqual(self.client.get(f'/api/payment-changes/{change.pk}/').status_code, 404)
        response = self.client.get('/api/payment-changes/')
        self.assertNotIn(change.pk, [row['id'] for row in response.data['results']])
