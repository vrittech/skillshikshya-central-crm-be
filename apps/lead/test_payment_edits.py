"""Payment corrections: ask, approve, reject, withdraw, and the safety rails."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id
from apps.workspace.models import Workspace

SEE = (
    'lead.view_lead', 'lead.view_enrollment', 'lead.view_payment',
    'lead.view_enrollmenthistory',
)
ASK = 'lead.change_payment'
DECIDE = 'lead.approve_paymentchangerequest'


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=False)
class PaymentCorrectionTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.client.defaults['HTTP_X_WORKSPACE'] = 'b2c'
        # Fee 30000, 5000 paid at confirm (successful, with a receipt).
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, ASK)
        self.approver = self._person('Approver', *SEE, DECIDE)
        self.other_approver = self._person('Other Approver', *SEE, DECIDE)

    def _person(self, name, *rights, superuser=False):
        user = User.objects.create_user(
            email=f'{name.lower().replace(" ", "")}@pc.test', name=name, password='x',
            is_staff=superuser, is_superuser=superuser,
        )
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights) if rights else user

    def ask(self, expect=201, payment=None, actor=None, **body):
        payment = payment or self.payment
        if actor is not None:
            self._as(actor)
        body.setdefault('reason', 'Typed the wrong amount')
        response = self.client.post(
            self._url(self.enrollment, f'payments/{payment.id}/correction-requests/'), body, format='json',
        )
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def decide(self, change_id, action, actor, **body):
        self._as(actor)
        return self.client.post(f'/api/payment-corrections/{change_id}/{action}/', body, format='json')

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def pay(self, enrollment, amount, status='successful'):
        response = self.client.post(self._url(enrollment, 'payments/'), {
            'amount': amount, 'payment_date': timezone.now().isoformat(),
            'payment_method': 'cash', 'status': status,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def void(self, enrollment, payment_id, reason='Typed the wrong amount'):
        response = self.client.post(
            self._url(enrollment, f'payments/{payment_id}/void/'), {'reason': reason}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)

    # ------------------------------------------------------------ asking

    def test_ask_waits_changes_nothing_and_marks_the_payment(self):
        data = self.ask(actor=self.asker, amount='6000', notes='Correct amount')
        self.assertEqual((data['status'], data['can_withdraw'], data['can_decide']), ('pending', True, False))
        self.assertEqual(data['summary'], ['Amount: NPR 5,000 → NPR 6,000', 'Note: – → Correct amount'])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        # Only one waiting request can exist for a payment.
        self.assertIn('already waiting', str(self.ask(expect=400, actor=self.asker, amount='7000')))
        # The payment row carries the waiting badge data.
        self._as(self.asker)
        row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertEqual(row['pending_correction']['summary'], [
            'Amount: NPR 5,000 → NPR 6,000', 'Note: – → Correct amount',
        ])
        self.assertEqual(row['correction_count'], 0)
        # Asking needs the change-payment right, not the old ask right.
        nobody = self._person('Nobody', *SEE)
        self.ask(expect=403, actor=nobody, notes='x')

    def test_nothing_changed_reason_and_bad_values_are_refused(self):
        self.ask(expect=400, actor=self.asker, notes=None, reason='No change')
        self.ask(expect=400, actor=self.asker, notes='x', reason='   ')
        self.ask(expect=400, actor=self.asker, amount='0')
        inactive = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        refused = self.ask(expect=400, actor=self.asker, account=inactive.id)
        self.assertIn('in use', str(refused))
        future = (timezone.now() + timedelta(days=3)).isoformat()
        refused = self.ask(expect=400, actor=self.asker, payment_date=future)
        self.assertIn('future', str(refused))
        # A voided payment can't get a correction.
        self.void(self.enrollment, self.payment.id)
        self.ask(expect=400, actor=self.asker, notes='x')

    def test_amount_room_counts_this_payment_and_other_pending_payments(self):
        # Successful 5000: room is 25000 left + its own 5000 = 30000.
        self.assertIn('more than what is left', str(self.ask(expect=400, actor=self.asker, amount='30001')))
        self.ask(actor=self.asker, amount='30000')
        # Withdraw so the next scenario starts clean.
        change = PaymentChange.objects.get(status='pending')
        self.assertEqual(self.decide(change.id, 'withdraw', self.asker).status_code, 200)

        # A pending 4000 payment is already spoken for in the Record payment dialog.
        self._as(self.admin)
        pending = self.pay(self.enrollment, '4000', status='pending')
        pending_payment = Payment.objects.get(pk=pending)
        # Correcting the pending payment itself: room = 25000 + 4000 - (4000 pending total) = 25000.
        self.assertIn('more than what is left', str(self.ask(
            expect=400, payment=pending_payment, actor=self.asker, amount='25001',
        )))
        self.ask(payment=pending_payment, actor=self.asker, amount='25000')
        change = PaymentChange.objects.get(status='pending')
        self.decide(change.id, 'withdraw', self.asker)
        # Correcting the successful one: room = 25000 + 5000 - 4000 = 26000.
        self.assertIn('(NPR 26,000)', str(self.ask(expect=400, actor=self.asker, amount='26001')))
        self.ask(actor=self.asker, amount='26000')

    # ------------------------------------------------------------ approval, rejection, withdrawal

    def test_approve_applies_history_receipt_and_balances(self):
        old_receipt = self.receipts()
        old_count = len(old_receipt)
        when = (timezone.now() - timedelta(hours=5)).replace(microsecond=0)
        data = self.ask(
            actor=self.asker, amount='6000', payment_date=when.isoformat(), account=self.bank.id,
            transaction_reference='TX-1', notes='Paid by father',
        )
        change_id = data['id']
        self._as(self.approver)
        listed = self.client.get('/api/payment-corrections/', {'status': 'pending'})
        self.assertEqual([r['id'] for r in listed.data['results']], [change_id])
        self.assertTrue(listed.data['results'][0]['can_decide'])
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.decide(change_id, 'approve', self.approver)
        self.assertEqual((approved.status_code, approved.data['status']), (200, 'approved'))
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.account_id, self.payment.transaction_reference,
             self.payment.notes, self.payment.payment_date),
            (Decimal('6000'), self.bank.id, 'TX-1', 'Paid by father', when),
        )
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(len(self.receipts('cancelled')), old_count)
        self.assertNotEqual(self.receipts(), old_receipt)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.remaining_amount, Decimal('24000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='payment_corrected')
        self.assertEqual(row.performed_by, self.approver)
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))
        self.assertEqual((row.before['requested_by'], row.after['approved_by']), ('Asker', 'Approver'))
        self.assertIn('Typed the wrong amount', row.reason)
        # The payment row now carries the Corrected marker.
        row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertEqual(row['correction_count'], 1)
        self.assertIsNone(row['pending_correction'])
        self.assertEqual(row['latest_correction']['summary'][0], 'Amount: NPR 5,000 → NPR 6,000')

    def test_reject_needs_a_reason_and_withdraw_is_only_for_the_requester(self):
        change_id = self.ask(actor=self.asker, amount='7000')['id']
        self.assertEqual(self.decide(change_id, 'reject', self.approver).status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.decide(change_id, 'reject', self.approver, reason='Bank shows 5000')
        self.assertEqual((rejected.status_code, rejected.data['status'], rejected.data['reject_reason']),
                         (200, 'rejected', 'Bank shows 5000'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        # The requester sees their rejected request and the reason on the payment row.
        self._as(self.asker)
        row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertEqual(row['my_rejected_correction']['reject_reason'], 'Bank shows 5000')

        second = self.ask(actor=self.asker, notes='A note')['id']
        self.assertEqual(self.decide(second, 'withdraw', self.approver).status_code, 403)
        self.assertEqual(self.decide(second, 'withdraw', self.other_approver).status_code, 403)
        self.assertEqual(self.decide(second, 'withdraw', self.asker).data['status'], 'cancelled')
        self.assertEqual(self.decide(second, 'withdraw', self.asker).status_code, 400)

    def test_requester_cannot_decide_their_own_request_even_as_super_admin(self):
        boss = self._person('Boss', superuser=True)
        change_id = self.ask(actor=boss, amount='7000')['id']
        self.assertEqual(self.decide(change_id, 'approve', boss).status_code, 403)
        self.assertEqual(self.decide(change_id, 'reject', boss, reason='No').status_code, 403)
        self.assertEqual(self.decide(change_id, 'approve', self.approver).status_code, 200)

    def test_deciding_needs_the_approval_right(self):
        change_id = self.ask(actor=self.asker, amount='7000')['id']
        # The requester has change_payment but not approve_paymentchangerequest.
        self._as(self.asker)
        self.assertEqual(self.client.get('/api/payment-corrections/').status_code, 403)
        self.assertEqual(self.client.post(f'/api/payment-corrections/{change_id}/approve/').status_code, 403)
        self.assertEqual(self.client.post('/api/payment-corrections/', {}).status_code, 403)
        self._as(self.approver)
        self.assertEqual(self.client.post('/api/payment-corrections/', {}).status_code, 405)
        # The old direct-edit endpoint is gone, so it can't bypass the flow.
        old = self._url(self.enrollment, f'payments/{self.payment.id}/edit/')
        self.assertEqual(self.client.post(old, {'amount': '9000', 'reason': 'x'}, format='json').status_code, 404)

    def test_receipt_rules_reference_and_note_keep_it(self):
        receipt = self.receipts()
        change_id = self.ask(actor=self.asker, transaction_reference='REF-9', notes='A note')['id']
        self.assertEqual(self.decide(change_id, 'approve', self.approver).status_code, 200)
        self.assertEqual(self.receipts(), receipt)
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.transaction_reference, self.payment.notes), ('REF-9', 'A note'))

    def test_date_and_account_changes_reissue_the_receipt(self):
        for i, body in enumerate([
            {'payment_date': (timezone.now() - timedelta(days=2)).replace(microsecond=0).isoformat()},
            {'account': self.bank.id},
        ]):
            old = self.receipts()
            change_id = self.ask(actor=self.asker, **body)['id']
            self.assertEqual(self.decide(change_id, 'approve', self.approver).status_code, 200, i)
            self.assertNotEqual(self.receipts(), old, i)
            self.assertTrue(set(old).issubset(set(self.receipts('cancelled'))), i)

    # ------------------------------------------------------------ outdated and re-checks

    def test_a_payment_changed_after_the_request_makes_it_outdated(self):
        change_id = self.ask(actor=self.asker, amount='6000')['id']
        # Somebody changes a guarded field outside the correction flow.
        Payment.objects.filter(pk=self.payment.pk).update(transaction_reference='MOVED-ON')
        refused = self.decide(change_id, 'approve', self.approver)
        self.assertEqual(refused.status_code, 400)
        self.assertIn('outdated', str(refused.data).lower())
        change = PaymentChange.objects.get(pk=change_id)
        self.assertEqual(change.status, 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        # It is really committed as Outdated, not rolled back with the error.
        listed = self.client.get('/api/payment-corrections/', {'status': 'outdated'}).data['results']
        self.assertEqual([r['id'] for r in listed], [change_id])

    def test_voiding_or_deleting_the_payment_makes_the_request_outdated(self):
        change_id = self.ask(actor=self.asker, amount='6000')['id']
        self.void(self.enrollment, self.payment.id)
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'outdated')
        self.assertEqual(self.decide(change_id, 'approve', self.approver).status_code, 400)

        # A pending payment with a waiting correction, then permanently deleted.
        self._as(self.admin)
        pending_id = self.pay(self.enrollment, '3000', status='pending')
        pending = Payment.objects.get(pk=pending_id)
        second = self.ask(payment=pending, actor=self.asker, amount='2000')['id']
        self._as(self.admin)
        deleted = self.client.delete(
            self._url(self.enrollment, f'payments/{pending_id}/'), {'reason': 'Entered twice'}, format='json',
        )
        self.assertEqual(deleted.status_code, 204, getattr(deleted, 'data', None))
        old = PaymentChange.objects.get(pk=second)
        self.assertEqual((old.status, old.payment_id), ('outdated', None))
        self.assertEqual((old.enrollment_id, old.snapshot['amount']), (self.enrollment.id, '3000.00'))
        self._as(self.approver)
        listed = self.client.get('/api/payment-corrections/', {'status': 'outdated'}).data['results']
        self.assertEqual({r['id'] for r in listed}, {change_id, second})
        self.assertTrue(all(r['lead'] == self.enrollment.lead_id for r in listed))

    def test_amount_is_checked_again_at_approval(self):
        change_id = self.ask(actor=self.asker, amount='30000')['id']
        # Another payment arrives while the request waits, leaving only 20000
        # of room: 15000 left + this payment's 5000.
        self._as(self.admin)
        self.pay(self.enrollment, '10000')
        refused = self.decide(change_id, 'approve', self.approver)
        self.assertEqual(refused.status_code, 400)
        self.assertIn('more than what is left', str(refused.data))
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'pending')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_second_approval_cannot_apply_twice(self):
        change_id = self.ask(actor=self.asker, amount='6000', payment_date=(
            timezone.now() - timedelta(days=1)
        ).replace(microsecond=0).isoformat())['id']
        first = self.decide(change_id, 'approve', self.approver)
        self.assertEqual(first.status_code, 200)
        receipts = self.receipts()
        second = self.decide(change_id, 'approve', self.other_approver)
        self.assertEqual(second.status_code, 400)
        self.assertIn('already approved', str(second.data).lower())
        self.assertEqual(self.receipts(), receipts)
        self.assertEqual(EnrollmentHistory.objects.filter(action='payment_corrected').count(), 1)

    # ------------------------------------------------------------ workspace and query counts

    def test_other_workspace_requests_are_404_not_403(self):
        change_id = self.ask(actor=self.asker, amount='6000')['id']
        masterclass = Workspace.objects.get(slug='masterclass')
        self.approver.workspaces.add(masterclass)
        self.approver = User.objects.get(pk=self.approver.pk)
        self.client.defaults['HTTP_X_WORKSPACE'] = 'masterclass'
        # JWT authentication picks up X-Workspace; force_authenticate skips it.
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.approver)}')
        self.assertEqual(self.client.get('/api/payment-corrections/').data['count'], 0)
        self.assertEqual(self.client.get(f'/api/payment-corrections/{change_id}/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/payment-corrections/{change_id}/approve/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/payment-corrections/{change_id}/reject/', {'reason': 'x'}).status_code, 404)
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'pending')

    def _query_count(self, fn):
        with CaptureQueriesContext(connection) as captured:
            fn()
        return len(captured)

    def test_inbox_query_count_is_fixed(self):
        self.ask(actor=self.asker, amount='6000')
        self._as(self.approver)
        self.client.get('/api/payment-corrections/')  # warm permission caches
        def inbox():
            response = self.client.get('/api/payment-corrections/?page_size=100')
            self.assertEqual(response.data['count'], PaymentChange.objects.count())
        for _ in range(5):
            self._as(self.admin)
            pending_id = self.pay(self.enrollment, '10', status='pending')
            self.ask(payment=Payment.objects.get(pk=pending_id), actor=self.asker, amount='20')
        self._as(self.approver)
        one_or_many = self._query_count(inbox)
        self._as(self.approver)
        # Adding more requests must not add queries.
        for _ in range(5):
            self._as(self.admin)
            pending_id = self.pay(self.enrollment, '10', status='pending')
            self.ask(payment=Payment.objects.get(pk=pending_id), actor=self.asker, amount='20')
        self._as(self.approver)
        self.assertNumQueries(one_or_many, inbox)

    def test_payments_list_query_count_is_fixed(self):
        self.ask(actor=self.asker, amount='6000')
        self._as(self.approver)
        self.client.get(self._url(self.enrollment, 'payments/'))
        def rows():
            return self.client.get(self._url(self.enrollment, 'payments/?page_size=100'))
        one = self._query_count(rows)
        for _ in range(5):
            self._as(self.admin)
            pending_id = self.pay(self.enrollment, '10', status='pending')
            self.ask(payment=Payment.objects.get(pk=pending_id), actor=self.asker, amount='20')
        self._as(self.approver)
        self.assertNumQueries(one, rows)


class PendingTotalTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.client.defaults['HTTP_X_WORKSPACE'] = 'b2c'
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()

    def pay(self, enrollment, amount, status='successful'):
        response = self.client.post(self._url(enrollment, 'payments/'), {
            'amount': amount, 'payment_date': timezone.now().isoformat(),
            'payment_method': 'cash', 'status': status,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def void(self, enrollment, payment_id, reason='Typed the wrong amount'):
        response = self.client.post(
            self._url(enrollment, f'payments/{payment_id}/void/'), {'reason': reason}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)

    def test_pending_total_counts_only_pending_payments(self):
        self.pay(self.enrollment, '4000', status='pending')
        for status, amount in [('voided', '100'), ('failed', '200'), ('refunded', '300')]:
            pid = self.pay(self.enrollment, amount, status='successful')
            Payment.objects.filter(pk=pid).update(status=status)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.pending_total, Decimal('4000'))
        self.assertEqual(self.enrollment.total_paid, Decimal('5000'))
        card = self.client.get(self._url(self.enrollment)).data
        self.assertEqual((card['pending_total'], card['total_paid'], card['remaining_amount']),
                         ('4000.00', '5000.00', '25000.00'))
        # Voiding the pending payment takes it out of pending_total.
        pending = self.enrollment.payments.get(status='pending')
        self.void(self.enrollment, pending.id)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.pending_total, Decimal('0'))

    def test_pending_total_does_not_add_a_query_per_enrollment(self):
        self.pay(self.enrollment, '4000', status='pending')
        lead = self.enrollment.lead
        url = f'/api/leads/{lead.id}/enrollments/?page_size=100'
        self.client.get(url)
        with CaptureQueriesContext(connection) as one:
            response = self.client.get(url)
        self.assertEqual(response.data['count'], 1)
        baseline = len(one.captured_queries)

        for i in range(4):
            enrollment = self._enroll(self._batch(f'Extra {i}'))
            Payment.objects.create(
                enrollment=enrollment, amount='1000', payment_date=timezone.now(), status='pending',
            )
        self.client.get(url)
        with self.assertNumQueries(baseline):
            response = self.client.get(url)
        rows = {r['id']: r for r in response.data['results']}
        self.assertEqual(rows[self.enrollment.id]['pending_total'], '4000.00')
        self.assertTrue(all(r['pending_total'] == '1000.00' for i, r in rows.items() if i != self.enrollment.id))
