"""Payment corrections: one person asks (lead.change_payment), another approves
(lead.approve_paymentchangerequest). See apps.lead.payment_edits."""
from datetime import timedelta
from unittest import mock

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.course.models import Course
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import (
    Adjustment, Enrollment, EnrollmentHistory, Lead, Notification, Payment, PaymentAccount, PaymentChange,
)
from apps.lead.test_flow_money import MoneyFlowBase, money
from apps.workspace.context import default_workspace_id, use_workspace
from apps.workspace.models import Workspace

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')
INBOX = '/api/payment-changes/'


class CorrectionBase(MoneyFlowBase):
    """A fee of 30000 with 5000 paid, someone who asks and someone who approves."""

    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.first_payment(self.enrollment)
        self.asker = self.person('Asker', *SEE, 'lead.change_payment')
        self.approver = self.person('Approver', *SEE, 'lead.approve_paymentchangerequest')

    def person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@correct.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def ask(self, expect=201, *, by=None, payment=None, reason='Typed it wrong', **fields):
        self.client.force_authenticate(by or self.asker)
        payment = payment or self.payment
        response = self.client.post(
            self.url(payment.enrollment, f'payments/{payment.id}/request-change/'),
            {**fields, 'reason': reason}, format='json',
        )
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def decide(self, change, action, expect=200, *, by=None, **body):
        self.client.force_authenticate(by or self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{INBOX}{change['id']}/{action}/", body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def status(self, change):
        return PaymentChange.objects.get(pk=change['id']).status

    def amount(self):
        self.payment.refresh_from_db()
        return self.payment.amount

    def row(self, user=None):
        """The payment as the lead page lists it."""
        self.client.force_authenticate(user or self.admin)
        return self.client.get(self.url(self.enrollment, f'payments/{self.payment.id}/')).data

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status))


class AskTests(CorrectionBase):
    def test_asking_changes_nothing_and_shows_on_the_payment(self):
        with self.captureOnCommitCallbacks(execute=True):
            change = self.ask(amount='7000')
        self.assertEqual((change['status'], change['can_decide'], change['can_cancel']), ('pending', False, True))
        self.assertEqual(change['changes'], [
            {'field': 'amount', 'label': 'Amount', 'before': 'NPR 5,000', 'after': 'NPR 7,000'},
        ])
        self.assertEqual(self.amount(), 5000)
        self.assertEqual(self.row()['pending_change']['id'], change['id'])
        told = set(Notification.objects.filter(title='Payment correction to approve').values_list('recipient', flat=True))
        self.assertIn(self.approver.pk, told)
        self.assertNotIn(self.asker.pk, told)

    def test_nothing_changed_is_refused(self):
        refused = self.ask(400, amount='5000', payment_date=self.payment.payment_date.isoformat(), notes='')
        self.assertIn('Nothing changed', refused['detail'])

    def test_a_reason_is_needed(self):
        self.assertIn('reason', self.ask(400, amount='7000', reason=' '))

    def test_amount_is_checked_like_a_new_payment(self):
        # 25000 is left, plus this payment's own 5000, less 4000 on its way.
        Payment.objects.create(
            enrollment=self.enrollment, amount=4000, payment_date=timezone.now(),
            status='pending', received_by=self.admin,
        )
        self.assertIn('NPR 26,000', str(self.ask(400, amount='26000.01')['amount']))
        self.assertIn('more than 0', str(self.ask(400, amount='0')['amount']))
        self.ask(amount='26000')

    def test_a_pending_payment_does_not_count_its_own_amount_twice(self):
        pending = Payment.objects.create(
            enrollment=self.enrollment, amount=4000, payment_date=timezone.now(),
            status='pending', received_by=self.admin,
        )
        self.assertIn('NPR 25,000', str(self.ask(400, payment=pending, amount='25000.01')['amount']))
        self.ask(payment=pending, amount='25000')

    def test_amount_stays_above_what_was_refunded(self):
        Adjustment.objects.create(
            enrollment=self.enrollment, kind='refund', amount=3000, reason='x', created_by=self.admin,
        )
        self.assertIn('refunds', str(self.ask(400, amount='2000')['amount']))

    def test_date_and_account_are_checked(self):
        late = (timezone.now() + timedelta(days=3)).isoformat()
        self.assertIn('future', str(self.ask(400, payment_date=late)['payment_date']))
        closed = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('in use', str(self.ask(400, account=closed.id)['account']))

    def test_one_waiting_request_per_payment(self):
        self.ask(amount='7000')
        self.assertIn('already waiting', self.ask(400, amount='8000')['detail'])
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentChange.objects.create(enrollment=self.enrollment, payment=self.payment, reason='x')

    def test_only_pending_and_successful_payments(self):
        for status in ('voided', 'failed', 'refunded'):
            Payment.objects.filter(pk=self.payment.pk).update(status=status)
            self.assertIn('can’t be corrected', self.ask(400, notes='x')['detail'])

    def test_an_online_payment_keeps_its_amount(self):
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', self.ask(400, amount='100')['detail'])
        self.ask(transaction_reference='FP-9')


class DecideTests(CorrectionBase):
    def test_approving_applies_it_with_history(self):
        bank = PaymentAccount.objects.create(name='Nabil Bank')
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        change = self.ask(
            amount='7000', payment_date=when.isoformat(), account=bank.id, transaction_reference='TX-1', notes='Father',
        )
        approved = self.decide(change, 'approve')
        self.assertEqual((approved['status'], approved['decided_by_name']), ('approved', 'Approver'))

        self.assertEqual(self.amount(), 7000)
        self.assertEqual(
            (self.payment.payment_date, self.payment.account, self.payment.transaction_reference, self.payment.notes),
            (when, bank, 'TX-1', 'Father'),
        )
        self.client.force_authenticate(self.admin)
        card = self.card(self.enrollment)
        self.assertEqual((card['total_paid'], card['remaining_amount']), ('7000.00', '23000.00'))

        row = next(r for r in self.history(self.enrollment) if r['action'] == 'correct_payment')
        self.assertEqual((row['action_display'], row['performed_by_name']), ('Payment corrected', 'Approver'))
        self.assertIn('asked by Asker, approved by Approver', row['reason'])
        self.assertEqual((row['before']['amount'], row['after']['amount']), ('5000.00', '7000.00'))
        self.assertEqual(self.row()['last_correction']['id'], change['id'])
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment correction approved').exists())

    def test_an_amount_or_date_change_makes_a_new_receipt(self):
        for fields in ({'amount': '7000'}, {'payment_date': (timezone.now() - timedelta(days=2)).isoformat()}):
            old = self.receipts()
            self.assertEqual(len(old), 1)
            self.decide(self.ask(**fields), 'approve')
            new = self.receipts()
            self.assertEqual(len(new), 1)
            self.assertNotEqual(new, old)
            self.assertIn(old[0], self.receipts('cancelled'))
            self.assertEqual(new[0].amount, self.amount())

    def test_a_reference_or_note_change_keeps_the_receipt(self):
        receipts = self.receipts()
        self.decide(self.ask(transaction_reference='TX-2', notes='Paid by the father'), 'approve')
        self.assertEqual(self.receipts(), receipts)

    def test_amount_is_checked_again_when_approved(self):
        change = self.ask(amount='30000')
        self.client.force_authenticate(self.admin)
        self.paid_id(self.enrollment, '1000')
        self.assertIn('NPR 29,000', str(self.decide(change, 'approve', 400)['amount']))
        self.assertEqual((self.amount(), self.status(change)), (5000, 'pending'))

    def test_when_a_step_fails_nothing_changes(self):
        change = self.ask(amount='7000')
        receipts = self.receipts()
        self.client.raise_request_exception = False
        self.client.force_authenticate(self.approver)
        with mock.patch('apps.lead.services.reissue_receipt', side_effect=RuntimeError('disk full')):
            self.assertEqual(self.client.post(f"{INBOX}{change['id']}/approve/").status_code, 500)
        self.assertEqual((self.amount(), self.status(change)), (5000, 'pending'))
        self.assertEqual(self.receipts(), receipts)
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())

    def test_it_is_decided_once(self):
        change = self.ask(amount='7000')
        self.decide(change, 'approve')
        self.assertIn('already approved', self.decide(change, 'approve', 400)['detail'])
        self.decide(change, 'reject', 400, reason='Late')
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)

    def test_rejecting_needs_a_reason_and_tells_who_asked(self):
        change = self.ask(amount='7000')
        self.assertIn('reason', self.decide(change, 'reject', 400))
        rejected = self.decide(change, 'reject', reason='The bank shows 5000')
        self.assertEqual((rejected['status'], rejected['reject_reason']), ('rejected', 'The bank shows 5000'))
        self.assertEqual(self.amount(), 5000)
        self.assertEqual(self.row(self.asker)['my_rejected_change']['reject_reason'], 'The bank shows 5000')
        self.assertIsNone(self.row(self.approver)['my_rejected_change'])
        self.ask(amount='6000')  # asked again: the rejected one is no longer the latest
        self.assertIsNone(self.row(self.asker)['my_rejected_change'])


class OutdatedTests(CorrectionBase):
    def test_voiding_the_payment(self):
        change = self.ask(amount='7000')
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.void(self.enrollment, self.payment.id).status_code, 200)
        self.assertEqual(self.status(change), 'outdated')
        self.assertIn('already outdated', self.decide(change, 'approve', 400)['detail'])

    def test_deleting_the_payment_keeps_the_request(self):
        change = self.ask(amount='7000')
        self.client.force_authenticate(self.admin)
        url = self.url(self.enrollment, f'payments/{self.payment.id}/')
        self.assertEqual(self.client.delete(url, {'reason': 'Twice'}, format='json').status_code, 204)
        self.client.force_authenticate(self.approver)
        row = self.client.get(INBOX, {'status': 'outdated'}).data['results'][0]
        self.assertEqual((row['id'], row['payment'], row['lead']), (change['id'], None, self.enrollment.lead_id))
        self.assertEqual(row['reject_reason'], 'The payment was deleted.')

    def test_a_change_to_any_field_meanwhile(self):
        """The request is about the amount; the account changed."""
        change = self.ask(amount='7000')
        self.client.force_authenticate(self.admin)
        bank = PaymentAccount.objects.create(name='Nabil Bank')
        moved = self.client.post(
            self.url(self.enrollment, f'payments/{self.payment.id}/account/'),
            {'account': bank.id, 'reason': 'Wrong account'}, format='json',
        )
        self.assertEqual(moved.status_code, 200)
        self.assertIn('outdated', self.decide(change, 'approve', 400)['detail'])
        self.assertEqual((self.amount(), self.status(change)), (5000, 'outdated'))
        self.ask(amount='7000')  # and it can be asked again

    def test_confirming_a_pending_payment_is_not_a_change(self):
        Payment.objects.filter(pk=self.payment.pk).update(status='pending')
        change = self.ask(amount='7000')
        self.client.force_authenticate(self.admin)
        self.client.post(self.url(self.enrollment, f'payments/{self.payment.id}/confirm/'))
        self.decide(change, 'approve')
        self.assertEqual([r.amount for r in self.receipts()], [money('7000')])


class RightsTests(CorrectionBase):
    def test_asking_needs_the_edit_right(self):
        self.ask(403, by=self.approver, amount='7000')

    def test_nobody_decides_their_own(self):
        both = self.person('Both', *SEE, 'lead.change_payment', 'lead.approve_paymentchangerequest')
        for user in (both, self.admin):
            change = self.ask(by=user, amount='7000')
            self.assertFalse(change['can_decide'])
            self.decide(change, 'approve', 403, by=user)
            self.decide(change, 'reject', 403, by=user, reason='x')
            self.assertEqual((self.amount(), self.status(change)), (5000, 'pending'))
            self.assertEqual(self.decide(change, 'cancel', by=user)['status'], 'cancelled')

    def test_only_who_asked_withdraws_it(self):
        change = self.ask(amount='7000')
        self.decide(change, 'cancel', 403, by=self.approver)
        self.decide(change, 'cancel', by=self.asker)
        self.decide(change, 'approve', 400)

    def test_the_inbox_needs_the_approve_right(self):
        change = self.ask(amount='7000')
        self.assertEqual(self.client.get(INBOX).status_code, 403)
        self.decide(change, 'approve', 403, by=self.asker)
        # Who asks can still follow their own requests, and only those.
        other = self.ask(by=self.admin, payment=self.other_payment(), amount='10')
        self.client.force_authenticate(self.asker)
        mine = self.client.get(INBOX, {'mine': 'true'}).data['results']
        self.assertEqual([row['id'] for row in mine], [change['id']])
        self.client.force_authenticate(self.approver)
        ids = [row['id'] for row in self.client.get(INBOX, {'status': 'pending'}).data['results']]
        self.assertEqual(ids, [other['id'], change['id']])  # newest first

    def other_payment(self):
        self.client.force_authenticate(self.admin)
        return self.first_payment(self.confirmed(paid='5000'))

    def test_another_workspace_is_not_found(self):
        other = Workspace.objects.exclude(pk=default_workspace_id()).first()
        with use_workspace(other.id):
            enrollment = Enrollment.objects.create(
                lead=Lead.objects.create(full_name='Elsewhere', phone='9822200000'),
                course=Course.objects.create(name='Elsewhere', full_amount=100),
                enrollment_date=self.today, listed_fee=100, agreed_amount=100, created_by=self.admin,
            )
            payment = Payment.objects.create(
                enrollment=enrollment, amount=10, payment_date=timezone.now(), received_by=self.admin,
            )
            change = PaymentChange.objects.create(
                enrollment=enrollment, payment=payment, reason='x', requested_by=self.asker, after={'notes': 'x'},
            )
        # A real token, so the request goes through the workspace check.
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.approver)}')
        self.assertEqual(self.client.get(INBOX).data['count'], 0)
        for action in ('approve', 'reject', 'cancel'):
            response = self.client.post(f'{INBOX}{change.id}/{action}/', {'reason': 'x'}, format='json')
            self.assertEqual(response.status_code, 404, action)


class QueryCountTests(CorrectionBase):
    def corrected_payments(self, count):
        """More payments, each with an approved and a waiting correction."""
        for _ in range(count):
            payment = Payment.objects.create(
                enrollment=self.enrollment, amount=100, payment_date=timezone.now(), received_by=self.admin,
            )
            for status in ('approved', 'pending'):
                PaymentChange.objects.create(
                    enrollment=self.enrollment, payment=payment, requested_by=self.asker, decided_by=self.approver,
                    status=status, reason='x', before={'notes': None}, after={'notes': 'x'},
                )

    def assertSameQueries(self, url, queries):
        self.corrected_payments(1)
        with self.assertNumQueries(queries):
            self.client.get(url)
        self.corrected_payments(6)
        with self.assertNumQueries(queries):
            self.assertGreaterEqual(self.client.get(url).data['count'], 7)

    def test_the_inbox(self):
        self.assertSameQueries(INBOX, 2)  # the count and the rows

    def test_the_payments_lists(self):
        # The count, the payments, their receipts, their corrections, who asked and who decided.
        self.assertSameQueries(self.url(self.enrollment, 'payments/'), 6)
        self.assertSameQueries('/api/payments/', 6)
