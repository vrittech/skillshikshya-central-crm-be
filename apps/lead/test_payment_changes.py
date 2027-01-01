"""Payment corrections: one person asks, another approves (apps.lead.payment_changes)."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChangeRequest
from apps.lead.test_flow_money import MoneyFlowBase
from apps.workspace.models import Workspace

ASK = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment', 'lead.change_payment')
APPROVE = 'lead.approve_paymentchangerequest'


class PaymentChangeBase(MoneyFlowBase):
    """Fee 30000 with 5000 paid at confirm. Sita asks and Hari approves."""

    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.first_payment(self.enrollment)
        self.sita = self.person('Sita', *ASK)
        self.hari = self.person('Hari', *ASK, APPROVE)
        self.sign_in(self.sita)

    def person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@change.test', name=name, password='x')
        user.workspaces.add(Workspace.objects.get(slug='b2c'))
        return give_rights(user, *rights)

    def sign_in(self, user):
        self.client.force_authenticate(user)

    def ask(self, expect=201, payment=None, reason='Typing mistake', **fields):
        payment = payment or self.payment
        response = self.client.post(
            self.url(self.enrollment, f'payments/{payment.id}/request-change/'), {**fields, 'reason': reason},
            format='json',
        )
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def decide(self, change, action, expect=200, **body):
        response = self.client.post(f"/api/payment-changes/{change['id']}/{action}/", body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def status_of(self, change):
        return PaymentChangeRequest.objects.get(pk=change['id']).status

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def row(self):
        """The payment as the lead page gets it."""
        return self.client.get(self.url(self.enrollment, f'payments/{self.payment.id}/')).data


class AskTests(PaymentChangeBase):
    def test_asking_changes_nothing_yet(self):
        change = self.ask(amount='15000')
        self.assertEqual((change['status'], change['changes']), ('pending', {'amount': '15000.00'}))
        self.assertEqual(change['diff'], [{'label': 'Amount', 'before': 'NPR 5,000', 'after': 'NPR 15,000'}])
        self.assertEqual(self.row()['amount'], '5000.00')
        self.assertEqual(self.row()['pending_change']['id'], change['id'])
        self.assertEqual(self.card(self.enrollment)['remaining_amount'], '25000.00')

    def test_nothing_changed_is_refused(self):
        refused = self.ask(400, amount='5000.00', transaction_reference='', notes=' ')
        self.assertEqual(refused['detail'], 'Nothing changed. Change a value first.')

    def test_a_reason_is_needed(self):
        self.assertIn('reason', self.ask(400, amount='6000', reason='  '))

    def test_a_date_in_the_future_is_refused(self):
        late = timezone.now() + timedelta(days=3)
        self.assertIn('payment_date', self.ask(400, payment_date=late.isoformat()))

    def test_the_amount_can_use_what_is_left_and_the_payments_own_amount(self):
        # 25000 left + its own 5000
        self.assertIn('NPR 30,000', str(self.ask(400, amount='30001')['amount']))
        self.ask(amount='30000')

    def test_other_pending_payments_count_but_not_the_one_corrected(self):
        pending = Payment.objects.get(pk=self.paid_as_admin('4000', status='pending'))
        # 25000 left - 4000 pending + its own 5000
        self.assertIn('NPR 26,000', str(self.ask(400, amount='26001')['amount']))
        # The pending one: 25000 left, its own 4000 not taken off
        self.assertIn('NPR 25,000', str(self.ask(400, payment=pending, amount='25001')['amount']))
        self.ask(payment=pending, amount='25000')

    def paid_as_admin(self, amount, **kwargs):
        self.sign_in(self.admin)
        payment_id = self.paid_id(self.enrollment, amount, **kwargs)
        self.sign_in(self.sita)
        return payment_id

    def test_a_fully_paid_enrollment_can_still_have_its_reference_corrected(self):
        self.paid_as_admin('25000')
        self.ask(transaction_reference='TX-1')

    def test_the_amount_cannot_drop_below_what_was_refunded(self):
        self.sign_in(self.admin)
        self.added(self.enrollment, 'refund', '3000')
        self.sign_in(self.sita)
        self.assertIn('refunds', str(self.ask(400, amount='2000')['amount']))

    def test_one_waiting_request_at_a_time(self):
        self.ask(amount='6000')
        self.assertIn('already waiting', self.ask(400, amount='7000')['detail'])

    def test_a_voided_payment_cannot_be_corrected(self):
        self.void(self.enrollment, self.payment.id)
        self.assertIn("voided payment can't", self.ask(400, amount='6000')['detail'])

    def test_an_online_payment_keeps_its_amount_and_account(self):
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('Fonepay', self.ask(400, amount='6000')['detail'])
        self.ask(notes='Paid by the father')

    def test_an_account_not_in_use_is_refused(self):
        closed = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('account', self.ask(400, account=closed.id))

    def test_approvers_are_told_and_the_asker_is_not(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.ask(amount='15000')
        told = Notification.objects.filter(title='Payment correction to approve')
        self.assertEqual({note.recipient for note in told}, {self.hari, self.admin})


class DecideTests(PaymentChangeBase):
    def test_approving_corrects_the_payment_the_receipt_and_the_history(self):
        old = self.receipts()
        self.assertEqual(len(old), 1)
        bank = PaymentAccount.objects.create(name='Nabil Bank')
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        change = self.ask(
            amount='15000', payment_date=when.isoformat(), account=bank.id, transaction_reference='TX-1', notes='Father',
        )
        self.sign_in(self.hari)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.decide(change, 'approve')['status'], 'approved')

        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.payment_date, self.payment.account,
             self.payment.transaction_reference, self.payment.notes),
            (Decimal('15000'), when, bank, 'TX-1', 'Father'),
        )
        card = self.card(self.enrollment)
        self.assertEqual((card['total_paid'], card['remaining_amount']), ('15000.00', '15000.00'))

        # One new receipt, with the right amount, in place of the old one.
        self.assertEqual(self.receipts('cancelled'), old)
        receipt = Invoice.objects.get(payment=self.payment, status='active')
        self.assertEqual((receipt.amount, receipt.remaining_balance), (Decimal('15000'), Decimal('15000')))

        history = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='correct_payment')
        self.assertEqual((history.before['amount'], history.after['amount']), ('5000.00', '15000.00'))
        self.assertEqual((history.after['asked_by'], history.after['approved_by']), ('Sita', 'Hari'))
        for part in ('NPR 5,000 → NPR 15,000', 'Typing mistake', 'asked by Sita, approved by Hari'):
            self.assertIn(part, history.reason)

        row = self.row()
        self.assertIsNone(row['pending_change'])
        self.assertEqual(row['last_correction']['id'], change['id'])
        self.assertTrue(Notification.objects.filter(recipient=self.sita, title='Payment correction approved').exists())

    def test_a_new_date_makes_a_new_receipt(self):
        old = self.receipts()
        change = self.ask(payment_date=(timezone.now() - timedelta(days=2)).isoformat())
        self.sign_in(self.hari)
        self.decide(change, 'approve')
        self.assertEqual(self.receipts('cancelled'), old)
        self.assertEqual(len(self.receipts()), 1)

    def test_a_reference_or_notes_keep_the_receipt(self):
        old = self.receipts()
        change = self.ask(transaction_reference='TX-1', notes='Father')
        self.sign_in(self.hari)
        self.decide(change, 'approve')
        self.assertEqual(self.receipts(), old)

    def test_rejecting_needs_a_reason_and_the_asker_sees_it(self):
        change = self.ask(amount='15000')
        self.sign_in(self.hari)
        self.assertIn('reason', self.decide(change, 'reject', 400))
        self.decide(change, 'reject', reason='The bank shows 5000')
        self.assertIsNone(self.row()['my_rejected_change'])  # Hari didn't ask
        self.sign_in(self.sita)
        self.assertEqual(self.row()['amount'], '5000.00')
        self.assertEqual(self.row()['my_rejected_change']['reject_reason'], 'The bank shows 5000')
        # Asking again takes its place.
        self.ask(amount='14000')
        self.assertIsNone(self.row()['my_rejected_change'])

    def test_a_request_is_decided_once(self):
        change = self.ask(amount='15000')
        self.sign_in(self.hari)
        self.decide(change, 'approve')
        self.assertIn('already approved', self.decide(change, 'approve', 400)['detail'])
        self.assertIn('already approved', self.decide(change, 'reject', 400, reason='No')['detail'])
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)
        self.assertEqual(len(self.receipts()), 1)

    def test_the_amount_is_checked_again_when_approved(self):
        change = self.ask(amount='30000')
        self.sign_in(self.admin)
        self.paid_id(self.enrollment, '1000')
        self.sign_in(self.hari)
        self.assertIn('NPR 29,000', str(self.decide(change, 'approve', 400)['amount']))
        self.assertEqual(self.status_of(change), 'pending')

    def test_if_a_step_fails_nothing_changes(self):
        old = self.receipts()
        change = self.ask(amount='15000')
        self.sign_in(self.hari)
        with mock.patch('apps.lead.payment_changes.reissue_receipt', side_effect=RuntimeError('no receipt')):
            with self.assertRaises(RuntimeError):
                self.decide(change, 'approve')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertEqual((self.receipts(), self.status_of(change)), (old, 'pending'))
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())


class OutdatedTests(PaymentChangeBase):
    def test_a_payment_changed_meanwhile_makes_it_outdated(self):
        change = self.ask(amount='15000')
        bank = PaymentAccount.objects.create(name='Nabil Bank')
        moved = self.client.post(
            self.url(self.enrollment, f'payments/{self.payment.id}/account/'),
            {'account': bank.id, 'reason': 'Went to the bank'}, format='json',
        )
        self.assertEqual(moved.status_code, 200, moved.data)
        self.sign_in(self.hari)
        self.assertIn('outdated', self.decide(change, 'approve', 400)['detail'])
        self.assertEqual(self.status_of(change), 'outdated')
        self.assertEqual(self.row()['amount'], '5000.00')

    def test_voiding_makes_it_outdated(self):
        change = self.ask(amount='15000')
        self.void(self.enrollment, self.payment.id)
        self.assertEqual(self.status_of(change), 'outdated')
        self.sign_in(self.hari)
        self.assertIn('already outdated', self.decide(change, 'approve', 400)['detail'])

    def test_deleting_makes_it_outdated_and_keeps_it_in_the_inbox(self):
        change = self.ask(amount='15000')
        self.sign_in(self.admin)
        deleted = self.client.delete(
            self.url(self.enrollment, f'payments/{self.payment.id}/'), {'reason': 'Entered twice'}, format='json',
        )
        self.assertEqual(deleted.status_code, 204)
        row = self.client.get('/api/payment-changes/', {'status': 'outdated'}).data['results'][0]
        self.assertEqual((row['id'], row['payment'], row['enrollment']), (change['id'], None, self.enrollment.id))


class TwoPeopleTests(PaymentChangeBase):
    def test_nobody_decides_their_own_request_not_even_the_super_admin(self):
        for asker in (self.hari, self.admin):
            self.sign_in(asker)
            change = self.ask(amount='15000')
            self.assertIn('someone else', self.decide(change, 'approve', 403)['detail'])
            self.decide(change, 'reject', 403, reason='Mine')
            self.assertEqual(self.status_of(change), 'pending')
            self.assertEqual(self.decide(change, 'cancel')['status'], 'cancelled')
        self.assertEqual(self.row()['amount'], '5000.00')

    def test_only_the_asker_withdraws_it(self):
        change = self.ask(amount='15000')
        self.sign_in(self.hari)
        self.decide(change, 'cancel', 403)
        self.sign_in(self.sita)
        self.decide(change, 'cancel')
        self.assertIn('already withdrawn', self.decide(change, 'cancel', 400)['detail'])
        self.ask(amount='14000')

    def test_each_step_needs_its_right(self):
        change = self.ask(amount='15000')
        # Sita may ask, but not see the inbox or decide.
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)
        gita = self.person('Gita', *ASK)
        self.sign_in(gita)
        self.decide(change, 'approve', 403)
        self.decide(change, 'reject', 403, reason='No')
        # Approving alone doesn't let someone ask.
        self.sign_in(self.person('Ram', 'lead.view_payment', APPROVE))
        self.ask(403, amount='14000')
        self.assertEqual(self.client.get('/api/payment-changes/').data['count'], 1)

    def test_another_workspaces_request_is_not_found(self):
        change = self.ask(amount='15000')
        other = self.person('Maya', *ASK, APPROVE)
        other.workspaces.set([Workspace.objects.get(slug='masterclass')])
        # A real token, so the request goes through the workspace check.
        self.client.force_authenticate(None)
        self.client.credentials(
            HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(other)}', HTTP_X_WORKSPACE='masterclass',
        )
        self.assertEqual(self.client.get('/api/payment-changes/').data['count'], 0)
        self.assertEqual(self.client.get(f"/api/payment-changes/{change['id']}/").status_code, 404)
        self.decide(change, 'approve', 404)
        self.decide(change, 'reject', 404, reason='No')


class QueryCountTests(PaymentChangeBase):
    """The lists take the same number of queries however many rows they have."""

    def more_requests(self):
        for _ in range(3):
            self.sign_in(self.admin)
            enrollment = self.confirmed(paid='5000')
            self.sign_in(self.sita)
            response = self.client.post(
                self.url(enrollment, f'payments/{self.first_payment(enrollment).id}/request-change/'),
                {'amount': '6000', 'reason': 'Typing mistake'}, format='json',
            )
            self.assertEqual(response.status_code, 201, response.data)

    def assertSameQueries(self, url, rows):
        self.sign_in(self.hari)
        self.client.get(url)  # the first call also reads the user's rights
        with CaptureQueriesContext(connection) as captured:
            self.client.get(url)
        queries = len(captured)  # now: the next request clears the log
        self.more_requests()
        self.sign_in(self.hari)
        self.client.get(url)
        with self.assertNumQueries(queries):
            response = self.client.get(url)
        self.assertEqual(response.data['count'], rows)

    def test_the_inbox(self):
        self.ask(amount='15000')
        self.assertSameQueries('/api/payment-changes/?status=pending', rows=4)

    def test_the_payments_list(self):
        self.ask(amount='15000')
        self.assertSameQueries('/api/payments/', rows=4)
