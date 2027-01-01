"""Payment corrections: asking for a payment to be corrected (apps.lead.payment_changes)."""
from datetime import timedelta, timezone as dt_timezone

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.lead.models import Payment, PaymentAccount, PaymentChangeRequest
from apps.lead.test_flow_money import MoneyFlowBase
from apps.workspace.models import Workspace


class PaymentChangeAskTests(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        self.b2c = Workspace.objects.get(slug='b2c')
        self.cash = PaymentAccount.objects.get(workspace=self.b2c, name='Cash')

    def ask(self, enrollment, payment_id, **body):
        return self.client.post(
            self.url(enrollment, f'payments/{payment_id}/request-change/'), body, format='json',
        )

    def test_ask_creates_a_waiting_request_with_only_the_changed_fields_and_a_snapshot(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        expected_date = payment.payment_date.astimezone(dt_timezone.utc).isoformat()
        response = self.ask(
            enrollment, payment.id,
            amount='10000', payment_date=payment.payment_date.isoformat(),
            account=None, transaction_reference='  REF-42 ', notes='',
            reason='Wrong reference typed',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['status'], 'pending')
        self.assertEqual(response.data['changes'], {'transaction_reference': 'REF-42'})
        self.assertEqual(response.data['snapshot'], {
            'amount': '10000.00',
            'payment_date': expected_date,
            'account': None,
            'transaction_reference': '',
            'notes': '',
            'status': 'successful',
        })
        self.assertEqual(response.data['requested_by'], self.admin.id)
        self.assertEqual(response.data['requested_by_name'], 'Admin')
        change = PaymentChangeRequest.objects.get(pk=response.data['id'])
        self.assertEqual((change.payment_id, change.enrollment_id), (payment.id, enrollment.id))
        self.assertEqual(
            (change.reason, change.status, change.decided_by_id, change.decided_at),
            ('Wrong reference typed', 'pending', None, None),
        )
        payment.refresh_from_db()
        self.assertIsNone(payment.transaction_reference)
        listed = self.client.get(self.url(enrollment, 'payments/')).data['results']
        row = next(p for p in listed if p['id'] == payment.id)
        self.assertEqual(row['pending_change'], change.id)

    def test_super_admin_ask_waits_and_never_changes_the_payment(self):
        # self.admin is the super admin: they still only ask, never change it at once.
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        history_before = len(self.history(enrollment))
        response = self.ask(
            enrollment, payment.id, amount='12000', reason='Typed 10000 instead of 12000',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['status'], 'pending')
        self.assertEqual(response.data['changes'], {'amount': '12000.00'})
        payment.refresh_from_db()
        self.assertEqual(payment.amount, 10000)
        change = PaymentChangeRequest.objects.get(pk=response.data['id'])
        self.assertEqual((change.decided_by_id, change.decided_at), (None, None))
        self.assertEqual(len(self.history(enrollment)), history_before)

    def test_nothing_changed_is_refused_as_a_form_error(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        unchanged = {
            'amount': str(payment.amount),
            'payment_date': payment.payment_date.isoformat(),
            'account': payment.account_id,
            'transaction_reference': payment.transaction_reference or '',
            'notes': payment.notes or '',
            'reason': 'Nothing really changed',
        }
        response = self.ask(enrollment, payment.id, **unchanged)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('detail', response.data)
        for field in ('amount', 'payment_date', 'account', 'transaction_reference', 'notes'):
            self.assertNotIn(field, response.data)
        only_reason = self.ask(enrollment, payment.id, reason='Nothing changed')
        self.assertEqual(only_reason.status_code, 400, only_reason.data)
        self.assertIn('detail', only_reason.data)
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_amount_too_high_is_refused_on_the_amount_field(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        response = self.ask(enrollment, payment.id, amount='30000.01', reason='Should be 30000')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data, {
            'amount': ['This is more than what is left to pay (NPR 30,000). Check the amount.'],
        })
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_correcting_a_successful_payment_counts_its_own_amount(self):
        # Agreed 30,000, paid 10,000: 20,000 left. Being replaced, 10,000 is free again.
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        response = self.ask(enrollment, payment.id, amount='25000', reason='Should be 25000')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['changes'], {'amount': '25000.00'})

    def test_correcting_a_pending_payment_leaves_only_itself_out(self):
        # Agreed 30,000, paid 10,000 successful: 20,000 left. Another 4,000 is pending here.
        enrollment = self.confirmed(paid='10000', agreed='30000')
        pending_id = self.paid_id(enrollment, '4000', status='pending')
        too_high = self.ask(enrollment, pending_id, amount='20000.01', reason='Bank transfer was 20000')
        self.assertEqual(too_high.status_code, 400, too_high.data)
        self.assertEqual(too_high.data, {
            'amount': ['This is more than what is left to pay (NPR 20,000). Check the amount.'],
        })
        response = self.ask(enrollment, pending_id, amount='20000', reason='Bank transfer was 20000')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['changes'], {'amount': '20000.00'})
        self.assertEqual(response.data['snapshot']['status'], 'pending')

    def test_a_second_waiting_request_on_the_same_payment_is_refused(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        first = self.ask(enrollment, payment.id, transaction_reference='REF-1', reason='Wrong reference')
        self.assertEqual(first.status_code, 201, first.data)
        second = self.ask(enrollment, payment.id, transaction_reference='REF-2', reason='Wrong reference')
        self.assertEqual(second.status_code, 400, second.data)
        self.assertIn('detail', second.data)
        self.assertEqual(PaymentChangeRequest.objects.filter(payment=payment).count(), 1)
        # Another payment of the same enrollment can still ask.
        other = self.paid_id(enrollment, '1000')
        self.assertEqual(self.ask(
            enrollment, other, transaction_reference='REF-3', reason='Wrong reference',
        ).status_code, 201)

    def test_failed_refunded_and_voided_payments_cannot_ask(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        for status in ('failed', 'refunded'):
            payment = Payment.objects.create(
                enrollment=enrollment, amount=1000, payment_date=timezone.now(), status=status,
            )
            response = self.ask(enrollment, payment.id, transaction_reference='REF', reason='Wrong reference')
            self.assertEqual(response.status_code, 400, (status, response.data))
            self.assertIn('detail', response.data)
        voided_id = self.paid_id(enrollment, '2000')
        self.assertEqual(self.void(enrollment, voided_id, reason='Entered twice').status_code, 200)
        response = self.ask(enrollment, voided_id, transaction_reference='REF', reason='Wrong reference')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('voided', response.data['detail'])
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_asking_needs_the_change_payment_right(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        self.client.force_authenticate(self.role_user('Counselor'))
        denied = self.ask(enrollment, payment.id, transaction_reference='REF-1', reason='Wrong reference')
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertFalse(PaymentChangeRequest.objects.exists())
        accountant = self.role_user('Accountant')
        self.client.force_authenticate(accountant)
        allowed = self.ask(enrollment, payment.id, transaction_reference='REF-2', reason='Wrong reference')
        self.assertEqual(allowed.status_code, 201, allowed.data)
        self.assertEqual(allowed.data['requested_by'], accountant.id)

    def test_a_blank_reason_is_refused(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        for body in (
            {'transaction_reference': 'REF-1', 'reason': '   '},
            {'transaction_reference': 'REF-1'},
        ):
            response = self.ask(enrollment, payment.id, **body)
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('reason', response.data)
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_date_and_account_are_checked_on_their_fields(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        future = self.ask(
            enrollment, payment.id,
            payment_date=(timezone.now() + timedelta(days=5)).isoformat(), reason='Wrong date',
        )
        self.assertEqual(future.status_code, 400, future.data)
        self.assertEqual(future.data, {'payment_date': ['The payment date is in the future. Check the date.']})
        closed = PaymentAccount.objects.create(workspace=self.b2c, name='Closed Bank', is_active=False)
        inactive = self.ask(enrollment, payment.id, account=closed.id, reason='Wrong account')
        self.assertEqual(inactive.status_code, 400, inactive.data)
        self.assertIn('account', inactive.data)
        self.assertFalse(PaymentChangeRequest.objects.exists())
        allowed = self.ask(
            enrollment, payment.id, account=self.cash.id, notes='  Corrected note  ',
            reason='Wrong account',
        )
        self.assertEqual(allowed.status_code, 201, allowed.data)
        self.assertEqual(allowed.data['changes'], {'account': self.cash.id, 'notes': 'Corrected note'})

    def test_several_fields_can_change_together(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        new_date = payment.payment_date - timedelta(days=2)
        response = self.ask(
            enrollment, payment.id, amount='12000', payment_date=new_date.isoformat(),
            account=self.cash.id, transaction_reference='REF-9', notes='Fixed entry',
            reason='Several typos',
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['changes'], {
            'amount': '12000.00',
            'payment_date': new_date.astimezone(dt_timezone.utc).isoformat(),
            'account': self.cash.id,
            'transaction_reference': 'REF-9',
            'notes': 'Fixed entry',
        })

    def test_payment_from_another_workspace_is_not_found(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.admin)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = 'masterclass'
        response = self.ask(enrollment, payment.id, transaction_reference='REF-1', reason='Wrong reference')
        self.assertEqual(response.status_code, 404, response.data)
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_pending_change_is_an_id_or_null_and_queries_stay_flat(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        first = self.first_payment(enrollment)
        asked = self.ask(enrollment, first.id, transaction_reference='REF-1', reason='Wrong reference')
        change_id = asked.data['id']
        second = Payment.objects.get(pk=self.paid_id(enrollment, '1000'))
        # A decided request is not waiting: pending_change stays null.
        PaymentChangeRequest.objects.create(
            enrollment=enrollment, payment=second, changes={'notes': 'old'}, snapshot={},
            reason='Old request', status=PaymentChangeRequest.Status.REJECTED,
            requested_by=self.admin,
        )
        url = self.url(enrollment, 'payments/')
        with CaptureQueriesContext(connection) as small:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        rows = {row['id']: row['pending_change'] for row in response.data['results']}
        self.assertEqual(rows[first.id], change_id)
        self.assertIsNone(rows[second.id])
        count = len(small)
        for index in range(4):
            payment_id = self.paid_id(enrollment, '1000')
            response = self.ask(
                enrollment, payment_id,
                transaction_reference=f'REF-MORE-{index}', reason='Wrong reference',
            )
            self.assertEqual(response.status_code, 201, response.data)
        with self.assertNumQueries(count):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 6)
        rows = {row['id']: row['pending_change'] for row in response.data['results']}
        for payment_id, pending in rows.items():
            if payment_id == second.id:
                self.assertIsNone(pending)
            else:
                self.assertIsNotNone(pending)

    def test_global_payments_list_includes_notes_and_the_waiting_request(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        payment.notes = 'Original note'
        payment.save(update_fields=['notes'])
        asked = self.ask(
            enrollment, payment.id, transaction_reference='REF-1', reason='Wrong reference',
        )
        self.assertEqual(asked.status_code, 201, asked.data)
        response = self.client.get('/api/payments/')
        self.assertEqual(response.status_code, 200, response.data)
        row = next(p for p in response.data['results'] if p['id'] == payment.id)
        self.assertEqual(row['notes'], 'Original note')
        self.assertEqual(row['pending_change'], asked.data['id'])
