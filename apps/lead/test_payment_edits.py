"""US-1, US-3, US-4: correcting a payment, two-person.

A payment is never edited directly. Someone with lead.change_payment asks for a
correction; someone else with lead.approve_paymentchangerequest approves it (it
is applied then) or rejects it. Nobody decides their own request. A request goes
Outdated when the payment changes, is voided or deleted in the meantime.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id
from apps.workspace.models import Workspace

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')
ASK = 'lead.change_payment'
APPROVE = 'lead.approve_paymentchangerequest'


class PaymentCorrectionTests(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.requester = self._person('Requester', *SEE, ASK)
        self.approver = self._person('Approver', *SEE, APPROVE)

    # ---- helpers

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pc.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def request_correction(self, expect, payment=None, **body):
        payment = payment or self.payment
        response = self.client.post(
            self._url(self.enrollment, f'payments/{payment.id}/request-correction/'), body, format='json',
        )
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def ask_amount(self, amount='7000', reason='Wrong amount', **extra):
        """The requester asks for a correction and returns the waiting change id."""
        body = {'reason': reason, **extra}
        if amount is not None:
            body['amount'] = amount
        self._as(self.requester)
        with self.captureOnCommitCallbacks(execute=True):
            data = self.request_correction(202, **body)
        return data['change']['id']

    def receipts(self, status='active'):
        return list(
            Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True),
        )

    def approve(self, change_id):
        return self.client.post(f'/api/payment-changes/{change_id}/approve/')

    def reject(self, change_id, reason='Bank shows 5000'):
        return self.client.post(f'/api/payment-changes/{change_id}/reject/', {'reason': reason})

    # ---- US-1: asking

    def test_asking_needs_the_change_right_and_waits_for_a_second_person(self):
        nobody = self._person('Nobody', *SEE)
        self._as(nobody)
        self.request_correction(403, amount='7000', reason='x')

        change_id = self.ask_amount('7000')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))  # nothing changed yet
        # The approver hears of it; the requester can't decide it.
        self.assertTrue(
            Notification.objects.filter(recipient=self.approver, title='Payment correction to approve').exists(),
        )
        self.assertFalse(Notification.objects.filter(recipient=self.requester).exists())
        change = PaymentChange.objects.get(pk=change_id)
        self.assertEqual(change.status, 'pending')

    def test_nothing_changed_is_refused(self):
        self._as(self.requester)
        self.assertIn('Nothing changed', str(self.request_correction(400, amount='5000', reason='x')))

    def test_a_reason_is_required(self):
        self._as(self.requester)
        self.assertIn('Say why', str(self.request_correction(400, amount='6000', reason='  ')['reason']))

    def test_amount_more_than_is_left_is_refused_counting_this_payment(self):
        # Fee 30000: this payment can be at most 30000 (25000 left + its own 5000).
        self._as(self.requester)
        self.assertIn('more than what is left', str(self.request_correction(400, amount='30001', reason='x')['amount']))
        self.request_correction(202, amount='30000', reason='Paid in full')

    def test_only_one_waiting_request_per_payment(self):
        self.ask_amount('7000')
        self._as(self.requester)
        self.assertIn('already waiting', str(self.request_correction(400, amount='8000', reason='Again')))

    def test_a_voided_payment_cannot_get_a_request(self):
        Payment.objects.filter(pk=self.payment.pk).update(status='voided')
        self._as(self.requester)
        self.assertIn('voided payment', str(self.request_correction(400, notes='x', reason='x')))

    # ---- US-3: applying safely

    def test_approving_applies_it_with_a_new_receipt_and_history(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        self._as(self.requester)
        with self.captureOnCommitCallbacks(execute=True):
            data = self.request_correction(
                202, amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                transaction_reference='TX-1', reason='Typed 5000, paid 6000',
            )
        change_id = data['change']['id']

        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.approve(change_id)
        self.assertEqual((approved.status_code, approved.data['status']), (200, 'approved'))
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.account, self.payment.transaction_reference),
            (Decimal('6000'), self.bank, 'TX-1'),
        )
        self.assertEqual(self.payment.payment_date, when)
        # The old receipt is cancelled and a new one (new number) made.
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))
        # History names both people.
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertEqual(row.performed_by, self.approver)
        self.assertIn('Asked by Requester', row.reason)
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))
        self.assertTrue(
            Notification.objects.filter(recipient=self.requester, title='Payment correction approved').exists(),
        )

    def test_a_note_alone_keeps_the_receipt(self):
        receipt = self.receipts()
        change_id = self.ask_amount(reason='Note', amount=None, notes='Paid by the father')
        self._as(self.approver)
        self.assertEqual(self.approve(change_id).status_code, 200)
        self.assertEqual(self.receipts(), receipt)  # unchanged
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.notes, 'Paid by the father')

    def test_amount_is_checked_again_at_approval(self):
        # Ask for 30000 (the whole fee). Then another successful payment comes in,
        # so 30000 is now too much and approval is refused.
        change_id = self.ask_amount('30000', reason='Paid in full')
        Payment.objects.create(
            enrollment=self.enrollment, amount=Decimal('10000'), status='successful',
            payment_date=timezone.now(),
        )
        self._as(self.approver)
        refused = self.approve(change_id)
        self.assertEqual(refused.status_code, 400)
        self.assertIn('more than what is left', str(refused.data))

    def test_voiding_the_payment_makes_the_request_outdated(self):
        change_id = self.ask_amount('7000')
        # Admin voids the payment the correction was asked for.
        self.client.force_authenticate(self.admin)
        self.assertEqual(
            self.client.post(self._url(self.enrollment, f'payments/{self.payment.id}/void/'),
                             {'reason': 'Cheque bounced'}, format='json').status_code,
            200,
        )
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'outdated')
        # Approving an outdated request is refused and changes nothing.
        self._as(self.approver)
        self.assertEqual(self.approve(change_id).status_code, 400)

    def test_an_edit_made_meanwhile_makes_the_approval_outdated(self):
        change_id = self.ask_amount('7000')
        # The payment's amount changes under it (e.g. another approved correction).
        Payment.objects.filter(pk=self.payment.pk).update(amount=Decimal('6000'))
        self._as(self.approver)
        refused = self.approve(change_id)
        self.assertEqual(refused.status_code, 400)
        self.assertIn('outdated', str(refused.data).lower())
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('6000'))  # unchanged by the refusal
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'outdated')

    # ---- US-4: two people, rights, scoping

    def test_nobody_approves_their_own_request_even_with_the_right(self):
        # A user who can both ask and approve still can't decide their own.
        both = self._person('Both', *SEE, ASK, APPROVE)
        self._as(both)
        with self.captureOnCommitCallbacks(execute=True):
            change_id = self.request_correction(202, amount='7000', reason='Wrong amount')['change']['id']
        self.assertEqual(self.approve(change_id).status_code, 403)
        self.assertEqual(self.reject(change_id).status_code, 403)
        self.client.post(f'/api/payment-changes/{change_id}/cancel/')  # clear it
        # The super admin can't approve their own either.
        self.client.force_authenticate(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            mine = self.request_correction(202, payment=self.payment, amount='8000', reason='Admin asks')['change']['id']
        self.assertEqual(self.approve(mine).status_code, 403)

    def test_rejecting_needs_the_approve_right_a_reason_and_changes_nothing(self):
        change_id = self.ask_amount('7000')
        # Requester (no approve right) can't reject.
        self._as(self.requester)
        self.assertEqual(self.reject(change_id).status_code, 403)
        self._as(self.approver)
        self.assertIn('Say why', str(self.client.post(f'/api/payment-changes/{change_id}/reject/', {}).data))
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.reject(change_id, 'Bank shows 5000')
        self.assertEqual((rejected.data['status'], rejected.data['reject_reason']), ('rejected', 'Bank shows 5000'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertTrue(
            Notification.objects.filter(recipient=self.requester, title='Payment correction rejected').exists(),
        )

    def test_the_requester_can_withdraw_while_it_waits(self):
        change_id = self.ask_amount('7000')
        # Someone else can't withdraw it.
        self._as(self.approver)
        self.assertEqual(self.client.post(f'/api/payment-changes/{change_id}/cancel/').status_code, 403)
        self._as(self.requester)
        self.assertEqual(self.client.post(f'/api/payment-changes/{change_id}/cancel/').data['status'], 'cancelled')

    def test_a_request_from_another_workspace_is_404(self):
        change_id = self.ask_amount('7000')
        # Move the course (and so the request) to another workspace.
        other = Workspace.objects.create(name='Pokhara WS', slug='pkr-ws')
        self.enrollment.course.workspace = other
        self.enrollment.course.save(update_fields=['workspace'])
        self._as(self.approver)  # stays in the default workspace
        self.assertEqual(self.client.get(f'/api/payment-changes/{change_id}/').status_code, 404)
        self.assertEqual(self.approve(change_id).status_code, 404)
        self.assertNotIn(change_id, [r['id'] for r in self.client.get('/api/payment-changes/').data['results']])

    def test_two_approvers_at_once_apply_it_only_once(self):
        change_id = self.ask_amount('7000')
        second = self._person('Approver2', *SEE, APPROVE)
        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.approve(change_id).status_code, 200)
        self._as(second)
        self.assertEqual(self.approve(change_id).status_code, 400)  # already approved
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('7000'))

    def test_the_inbox_runs_a_fixed_number_of_queries(self):
        # One waiting request.
        self.ask_amount('7000')
        self._as(self.approver)
        self.client.get('/api/payment-changes/', {'status': 'pending'})  # warm up auth/session caches
        with CaptureQueriesContext(connection) as one:
            self.client.get('/api/payment-changes/', {'status': 'pending'})
        baseline = len(one)

        # More waiting requests, on more payments, must not add queries.
        for i in range(3):
            payment = Payment.objects.create(
                enrollment=self.enrollment, amount=Decimal('100'), status='pending', payment_date=timezone.now(),
            )
            PaymentChange.objects.create(
                payment=payment, before={'amount': '100.00'}, after={'amount': '200.00'},
                reason='x', requested_by=self.requester,
            )
        with self.assertNumQueries(baseline):
            self.client.get('/api/payment-changes/', {'status': 'pending'})
