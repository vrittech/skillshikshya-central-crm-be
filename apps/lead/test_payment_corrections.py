"""US-1 to US-4: a payment correction is asked for by one person and applied when
another approves it (apps.lead.payment_corrections)."""
import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.contrib.auth.models import Group
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account import rights
from apps.account.models import User
from apps.course.models import Course
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead import payment_corrections
from apps.lead.models import (
    Enrollment, EnrollmentHistory, Lead, Payment, PaymentAccount, PaymentChangeRequest,
)
from apps.lead.services import ActionRefused
from apps.lead.test_flow_money import MoneyFlowBase
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace

INBOX = '/api/payment-corrections/'
SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')
ASK, DECIDE = 'lead.change_payment', 'lead.approve_paymentchangerequest'


class CorrectionBase(MoneyFlowBase):
    """Fee 30000, one successful payment of 5000 with its receipt: 25000 left."""

    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.first_payment(self.enrollment)
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self.person('Asker', *SEE, ASK)
        self.approver = self.person('Approver', *SEE, DECIDE)
        self.client.force_authenticate(self.asker)

    def person(self, name, *names):
        user = User.objects.create_user(email=f'{name.lower()}@pc.test', name=name, password='x')
        return give_rights(user, *names)

    def act_as(self, user):
        self.client.force_authenticate(user)

    def ask(self, expect=201, payment=None, reason='Typed wrong', **fields):
        payment = payment or self.payment
        response = self.client.post(
            self.url(payment.enrollment, f'payments/{payment.id}/request-correction/'),
            {**fields, 'reason': reason}, format='json',
        )
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def decide(self, correction, verb, expect=200, user=None, **body):
        self.act_as(user or self.approver)
        response = self.client.post(f"{INBOX}{correction['id']}/{verb}/", body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def status_of(self, correction):
        return PaymentChangeRequest.objects.get(pk=correction['id']).status

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment_id=self.payment.pk, status=status).values_list('invoice_number', flat=True))

    def assertUnchanged(self):
        before = (self.payment.amount, self.payment.payment_date, self.payment.account_id,
                  self.payment.transaction_reference, self.payment.notes)
        self.payment.refresh_from_db()
        self.assertEqual(before, (self.payment.amount, self.payment.payment_date, self.payment.account_id,
                                  self.payment.transaction_reference, self.payment.notes))


class AskTests(CorrectionBase):
    def test_asking_keeps_both_sets_of_values_and_changes_nothing(self):
        receipt = self.receipts()
        data = self.ask(amount='6000', account=self.bank.id, transaction_reference=' TX-1 ', reason=' Typed 5000 ')
        self.assertEqual((data['status'], data['reason'], data['requested_by_name']), ('waiting', 'Typed 5000', 'Asker'))
        self.assertEqual((data['original_amount'], data['requested_amount']), ('5000.00', '6000.00'))
        self.assertEqual((data['original_account_name'], data['requested_account_name']), ('Cash', 'Nabil Bank'))
        self.assertEqual((data['original_transaction_reference'], data['requested_transaction_reference']), (None, 'TX-1'))
        self.assertEqual(data['original_payment_date'], data['requested_payment_date'])
        self.assertEqual(data['summary'], [
            'Amount: NPR 5,000 → NPR 6,000', 'Account: Cash → Nabil Bank', 'Reference: – → TX-1',
        ])
        self.assertEqual((data['can_decide'], data['can_withdraw']), (False, True))
        self.assertIsNone(data['decided_at'])
        self.assertUnchanged()
        self.assertEqual(self.receipts(), receipt)
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())
        # The payment shows that a correction waits.
        row = self.client.get(self.url(self.enrollment, f'payments/{self.payment.id}/')).data
        self.assertEqual((row['waiting_correction']['id'], row['amount']), (data['id'], '5000.00'))

    def test_a_pending_payment_can_be_corrected_too(self):
        self.act_as(self.admin)
        pending = Payment.objects.get(pk=self.paid_id(self.enrollment, '2000', status='pending'))
        self.act_as(self.asker)
        correction = self.ask(payment=pending, amount='2500')
        self.decide(correction, 'approve')
        pending.refresh_from_db()
        self.assertEqual((pending.amount, pending.status), (Decimal('2500'), 'pending'))
        self.assertFalse(pending.invoices.exists())  # no receipt before the money is confirmed

    def test_nothing_changed_is_refused(self):
        for same in ({}, {'amount': '5000.00'}, {'notes': '', 'transaction_reference': '  '},
                     {'payment_date': self.payment.payment_date.isoformat()}):
            self.assertEqual(self.ask(400, **same)['detail'], 'Nothing changed. Change a value first.', same)
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_a_reason_is_needed(self):
        for reason in ('', '   '):
            self.assertIn('reason', self.ask(400, amount='6000', reason=reason))

    def test_bad_values_are_refused(self):
        self.assertIn('amount', self.ask(400, amount='0'))
        self.assertIn('amount', self.ask(400, amount='10.001'))
        self.assertIn('payment_date', self.ask(400, payment_date=(timezone.now() + timedelta(days=3)).isoformat()))
        closed = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('account', self.ask(400, account=closed.id))

    def test_the_amount_can_take_the_payment_s_own_money_but_not_pending_money(self):
        self.act_as(self.admin)
        self.paid_id(self.enrollment, '4000', status='pending')
        self.act_as(self.asker)
        # 30000 fee - 4000 on its way = 26000, the payment's own 5000 included.
        refused = self.ask(400, amount='26000.01')
        self.assertEqual(refused['amount'], ['This is more than what is left to pay (NPR 26,000). Check the amount.'])
        self.ask(amount='26000')

    def test_the_amount_can_t_drop_below_what_was_refunded(self):
        self.act_as(self.admin)
        self.added(self.enrollment, 'refund', '3000')
        self.act_as(self.asker)
        self.assertIn('amount', self.ask(400, amount='2999'))
        self.ask(amount='3000')

    def test_one_request_waits_per_payment(self):
        first = self.ask(amount='6000')
        self.assertIn('already waiting', self.ask(400, amount='7000')['detail'])
        self.decide(first, 'withdraw', user=self.asker)
        self.ask(amount='7000')
        # The database holds to it as well, whatever the code does.
        with self.assertRaises(IntegrityError), transaction.atomic():
            row = PaymentChangeRequest.objects.get(status='waiting')
            row.pk = None
            row.save()

    def test_voided_and_failed_payments_can_t_be_corrected(self):
        for status in ('voided', 'failed', 'refunded'):
            Payment.objects.filter(pk=self.payment.pk).update(status=status)
            self.ask(400, amount='6000')

    def test_a_payment_is_not_changed_by_patch_or_put(self):
        url = self.url(self.enrollment, f'payments/{self.payment.id}/')
        for call in (self.client.patch, self.client.put):
            self.assertEqual(call(url, {'amount': '1'}, format='json').status_code, 405)
        self.assertUnchanged()

    def test_an_online_payment_keeps_its_amount_and_account(self):
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.ask(400, amount='6000')
        self.ask(400, account=self.bank.id)
        self.ask(transaction_reference='FP-9')


class ApproveTests(CorrectionBase):
    def test_approving_applies_it_and_writes_the_history(self):
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        correction = self.ask(
            amount='6000', payment_date=when.isoformat(), account=self.bank.id, transaction_reference='TX-1',
            notes='Paid by the father', reason='The bank slip says 6000',
        )
        data = self.decide(correction, 'approve')
        self.assertEqual((data['status'], data['decided_by_name']), ('approved', 'Approver'))
        self.assertIsNotNone(data['decided_at'])
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.payment_date, self.payment.account, self.payment.transaction_reference,
             self.payment.notes, self.payment.status),
            (Decimal('6000'), when, self.bank, 'TX-1', 'Paid by the father', 'successful'),
        )
        self.act_as(self.admin)
        self.assertEqual(self.card(self.enrollment)['remaining_amount'], '24000.00')
        row = next(r for r in self.history(self.enrollment) if r['action'] == 'correct_payment')
        self.assertEqual((row['action_display'], row['performed_by_name']), ('Payment corrected', 'Approver'))
        self.assertIn('Amount: NPR 5,000 → NPR 6,000', row['reason'])
        self.assertIn('The bank slip says 6000', row['reason'])
        self.assertIn('Asked by Asker, approved by Approver', row['reason'])
        self.assertEqual((row['before']['amount'], row['before']['account_name']), ('5000.00', 'Cash'))
        self.assertEqual(
            (row['after']['amount'], row['after']['account_name'], row['after']['requested_by'], row['after']['approved_by']),
            ('6000.00', 'Nabil Bank', 'Asker', 'Approver'),
        )

    def test_a_new_amount_makes_a_new_receipt(self):
        old = self.receipts()
        self.assertEqual(len(old), 1)
        self.decide(self.ask(amount='6000'), 'approve')
        self.assertEqual(self.receipts('cancelled'), old)
        new = Invoice.objects.get(payment=self.payment, status='active')
        self.assertNotIn(new.invoice_number, old)
        self.assertEqual(
            (new.amount, new.total_paid_so_far, new.remaining_balance),
            (Decimal('6000'), Decimal('6000'), Decimal('24000')),
        )

    def test_a_new_date_makes_a_new_receipt(self):
        old = self.receipts()
        self.decide(self.ask(payment_date=(timezone.now() - timedelta(days=3)).isoformat()), 'approve')
        self.assertEqual(self.receipts('cancelled'), old)
        self.assertEqual(len(self.receipts()), 1)

    def test_a_new_reference_note_or_account_keeps_the_receipt(self):
        receipt = self.receipts()
        for change in ({'transaction_reference': 'TX-2'}, {'notes': 'Cheque'}, {'account': self.bank.id}):
            self.act_as(self.asker)
            self.decide(self.ask(**change), 'approve')
            self.assertEqual((self.receipts(), self.receipts('cancelled')), (receipt, []), change)

    def test_the_amount_is_checked_again(self):
        correction = self.ask(amount='30000')
        self.act_as(self.admin)
        extra = self.paid_id(self.enrollment, '10000')  # fits beside 5000, not beside 30000
        refused = self.decide(correction, 'approve', 400)
        self.assertEqual(refused['amount'], ['This is more than what is left to pay (NPR 20,000). Check the amount.'])
        self.assertUnchanged()
        self.assertEqual(len(self.receipts()), 1)
        # It still fits the payment, so it waits: once there is room it can be approved.
        self.assertEqual(self.status_of(correction), 'waiting')
        self.act_as(self.admin)
        self.assertEqual(self.void(self.enrollment, extra).status_code, 200)
        self.decide(correction, 'approve')

    def test_it_can_t_be_decided_twice(self):
        correction = self.ask(amount='6000')
        self.decide(correction, 'approve')
        for verb in ('approve', 'reject'):
            self.assertIn('already approved', self.decide(correction, verb, 400, reason='x')['detail'])
        self.decide(correction, 'withdraw', 400, user=self.asker)
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)

    def test_a_failure_half_way_undoes_everything(self):
        correction = self.ask(amount='6000')
        receipt = self.receipts()
        with mock.patch('apps.lead.payment_corrections.reissue_receipt', side_effect=ActionRefused('No receipt')):
            self.decide(correction, 'approve', 400)
        self.assertUnchanged()
        self.assertEqual((self.receipts(), self.status_of(correction)), (receipt, 'waiting'))
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())


class RejectAndWithdrawTests(CorrectionBase):
    def test_rejecting_needs_a_reason_and_changes_nothing(self):
        correction = self.ask(amount='6000')
        for body in ({}, {'reason': ' '}):
            self.assertIn('reason', self.decide(correction, 'reject', 400, **body))
        data = self.decide(correction, 'reject', reason='The bank shows 5000')
        self.assertEqual(
            (data['status'], data['reject_reason'], data['decided_by_name']),
            ('rejected', 'The bank shows 5000', 'Approver'),
        )
        self.assertUnchanged()
        self.assertIn('already rejected', self.decide(correction, 'approve', 400)['detail'])

    def rejected_on_rows(self, user):
        """rejected_correction on the enrollment's payments and on the all-payments list, which must agree."""
        self.act_as(user)
        rows = []
        for url in (self.url(self.enrollment, 'payments/'), '/api/payments/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            rows.append(next(r for r in response.data['results'] if r['id'] == self.payment.id)['rejected_correction'])
        self.assertEqual(rows[0], rows[1])
        return rows[0]

    def test_who_asked_sees_the_rejection_on_the_payment(self):
        self.assertIsNone(self.rejected_on_rows(self.asker))
        correction = self.ask(amount='6000', reason='Typed 5000')
        self.assertIsNone(self.rejected_on_rows(self.asker))
        self.decide(correction, 'reject', reason='The bank shows 5000')

        row = self.rejected_on_rows(self.asker)
        self.assertEqual(
            (row['id'], row['summary'], row['reason'], row['reject_reason'], row['decided_by_name']),
            (correction['id'], ['Amount: NPR 5,000 → NPR 6,000'], 'Typed 5000', 'The bank shows 5000', 'Approver'),
        )
        self.assertIsNone(self.rejected_on_rows(self.approver))

    def test_the_rejection_goes_once_the_payment_is_asked_about_again(self):
        self.decide(self.ask(amount='6000'), 'reject', reason='No')
        self.act_as(self.asker)
        again = self.ask(amount='5500')
        self.assertIsNone(self.rejected_on_rows(self.asker))
        self.decide(again, 'withdraw', user=self.asker)
        self.assertEqual(self.rejected_on_rows(self.asker)['reject_reason'], 'No')
        self.act_as(self.asker)
        self.decide(self.ask(amount='5500'), 'approve')
        self.assertIsNone(self.rejected_on_rows(self.asker))

    def test_someone_elses_rejection_does_not_hide_mine(self):
        self.decide(self.ask(amount='6000'), 'reject', reason='Mine')
        other = self.person('Other', *SEE, ASK)
        self.act_as(other)
        self.decide(self.ask(amount='5500'), 'reject', reason='Theirs')
        self.assertEqual(self.rejected_on_rows(self.asker)['reject_reason'], 'Mine')
        self.assertEqual(self.rejected_on_rows(other)['reject_reason'], 'Theirs')

    def test_only_who_asked_withdraws_it(self):
        correction = self.ask(amount='6000')
        self.decide(correction, 'withdraw', 403, user=self.approver)
        self.decide(correction, 'withdraw', 403, user=self.admin)
        self.assertEqual(self.decide(correction, 'withdraw', user=self.asker)['status'], 'withdrawn')
        self.decide(correction, 'approve', 400)
        self.assertUnchanged()


class OutdatedTests(CorrectionBase):
    def test_voiding_the_payment_outdates_it(self):
        correction = self.ask(amount='6000')
        self.assertEqual(self.void(self.enrollment, self.payment.id).status_code, 200)
        self.assertEqual(self.status_of(correction), 'outdated')
        self.assertIn('already outdated', self.decide(correction, 'approve', 400)['detail'])

    def test_cancelling_the_enrollment_with_its_payments_outdates_it(self):
        correction = self.ask(amount='6000')
        self.act_as(self.admin)
        response = self.client.post(
            self.url(self.enrollment, 'cancel/'), {'reason': 'By mistake', 'void_payments': True}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.status_of(correction), 'outdated')

    def test_deleting_the_payment_outdates_it_and_keeps_the_request(self):
        correction = self.ask(amount='6000')
        self.act_as(self.admin)
        response = self.client.delete(self.url(self.enrollment, f'payments/{self.payment.id}/'), {'reason': 'Twice'}, format='json')
        self.assertEqual(response.status_code, 204)
        self.act_as(self.approver)
        row = self.client.get(f"{INBOX}{correction['id']}/").data
        self.assertEqual((row['status'], row['payment'], row['original_amount']), ('outdated', None, '5000.00'))
        self.assertEqual(row['lead'], self.enrollment.lead_id)
        self.decide(correction, 'approve', 400)

    def test_decided_requests_keep_their_status(self):
        correction = self.ask(amount='6000')
        self.decide(correction, 'reject', reason='No')
        self.act_as(self.admin)
        self.void(self.enrollment, self.payment.id)
        self.assertEqual(self.status_of(correction), 'rejected')

    def test_a_payment_changed_meanwhile_is_not_overwritten(self):
        """Any of the five values, even one the request doesn't change."""
        changes = {
            'amount': Decimal('5500'), 'payment_date': timezone.now() - timedelta(days=9), 'account': self.bank,
            'transaction_reference': 'TX-9', 'notes': 'Called the bank',
        }
        for field, value in changes.items():
            self.act_as(self.asker)
            correction = self.ask(amount='6000')
            old = getattr(self.payment, field)
            Payment.objects.filter(pk=self.payment.pk).update(**{field: value})
            refused = self.decide(correction, 'approve', 400)
            self.assertIn('changed since this was asked', refused['detail'], field)
            self.assertEqual(self.status_of(correction), 'outdated', field)
            self.payment.refresh_from_db()
            self.assertEqual(getattr(self.payment, field), value)
            Payment.objects.filter(pk=self.payment.pk).update(**{field: old})
            self.payment.refresh_from_db()

    def test_moving_every_payment_off_an_account_outdates_it(self):
        cash = PaymentAccount.objects.get(name='Cash', workspace__slug='b2c')
        Payment.objects.filter(pk=self.payment.pk).update(account=cash)
        correction = self.ask(amount='6000')
        self.act_as(self.admin)
        response = self.client.post(
            f'/api/payment-accounts/{cash.id}/move-and-delete/', {'move_to': self.bank.id}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.decide(correction, 'approve', 400)
        self.assertEqual(self.status_of(correction), 'outdated')

    def test_an_account_removed_meanwhile(self):
        """Asked-for account gone: outdated, never applied as 'no account'."""
        correction = self.ask(account=self.bank.id)
        self.act_as(self.admin)
        self.assertEqual(self.client.delete(f'/api/payment-accounts/{self.bank.id}/').status_code, 204)
        self.assertIn('Nabil Bank was removed', self.decide(correction, 'approve', 400)['detail'])
        self.assertEqual(self.status_of(correction), 'outdated')
        self.assertUnchanged()


class RightsTests(CorrectionBase):
    def test_asking_needs_the_payment_edit_right(self):
        for user in (self.person('Viewer', *SEE), self.approver, self.person('Recorder', *SEE, 'lead.add_payment', 'lead.add_paymentchange')):
            self.act_as(user)
            self.ask(403, amount='6000')

    def test_the_inbox_and_deciding_need_the_approve_right(self):
        correction = self.ask(amount='6000')
        other = self.person('Other', *SEE, ASK)
        for user in (self.asker, other):
            self.act_as(user)
            self.assertEqual(self.client.get(INBOX).status_code, 403)
            self.assertEqual(self.client.get(f"{INBOX}{correction['id']}/").status_code, 403)
            self.decide(correction, 'approve', 403, user=user)
            self.decide(correction, 'reject', 403, user=user, reason='x')
        self.act_as(self.approver)
        rows = self.client.get(INBOX, {'status': 'waiting'}).data['results']
        self.assertEqual([(r['id'], r['can_decide'], r['can_withdraw']) for r in rows], [(correction['id'], True, False)])
        self.assertEqual(self.client.get(INBOX, {'status': 'approved'}).data['results'], [])
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(INBOX).status_code, 401)

    def test_nobody_decides_their_own(self):
        both = self.person('Both', *SEE, ASK, DECIDE)
        for user in (both, self.admin):  # the super admin too
            self.act_as(user)
            correction = self.ask(amount='6000')
            self.assertFalse(correction['can_decide'])
            self.decide(correction, 'approve', 403, user=user)
            self.decide(correction, 'reject', 403, user=user, reason='x')
            self.assertEqual(self.status_of(correction), 'waiting')
            self.assertUnchanged()
            self.decide(correction, 'withdraw', user=user)

    def test_the_approve_right_is_on_the_roles_screen(self):
        self.assertIn(DECIDE, rights.offered_names())
        money = next(s for s in rights.grouped() if s['section'] == 'Money')
        group = next(g for g in money['groups'] if g['key'] == 'lead.paymentchangerequest')
        self.assertEqual([r['perm'] for r in group['rights']], [DECIDE])

    def test_only_the_administrator_role_gets_it_by_default(self):
        with_it = Group.objects.filter(permissions__codename='approve_paymentchangerequest').values_list('name', flat=True)
        self.assertLessEqual(set(with_it), {'Administrator'})


class WorkspaceTests(CorrectionBase):
    """Signed in with real tokens, so each request goes through the workspace check."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(None)
        self.other = Workspace.objects.get(slug='masterclass')
        for user in (self.asker, self.approver):
            user.workspaces.set(Workspace.objects.all())
        with use_workspace(self.other.id):
            lead = Lead.objects.create(full_name='Master Lead', phone='9822222222')
            course = Course.objects.create(name='Master', full_amount=9000)
            self.theirs = Enrollment.objects.create(
                lead=lead, course=course, enrollment_date=self.today, listed_fee=9000, agreed_amount=9000,
            )
            self.their_payment = Payment.objects.create(
                enrollment=self.theirs, amount=1000, payment_date=timezone.now(), payment_method='cash',
            )

    def act_as(self, user, workspace='b2c'):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}', HTTP_X_WORKSPACE=workspace)

    def test_another_workspace_s_payments_and_requests_are_not_found(self):
        self.act_as(self.asker, 'masterclass')
        correction = self.ask(payment=self.their_payment, amount='2000')
        url = f"{INBOX}{correction['id']}/"

        self.act_as(self.asker)
        self.ask(404, payment=self.their_payment, amount='3000')
        self.assertEqual(self.client.post(f'{url}withdraw/').status_code, 404)
        self.act_as(self.approver)
        self.assertEqual(self.client.get(INBOX).data['results'], [])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(f'{url}approve/').status_code, 404)
        self.assertEqual(self.client.post(f'{url}reject/', {'reason': 'x'}).status_code, 404)
        self.assertEqual(PaymentChangeRequest._base_manager.get(pk=correction['id']).status, 'waiting')

        self.act_as(self.approver, 'masterclass')
        self.assertEqual([r['id'] for r in self.client.get(INBOX).data['results']], [correction['id']])
        self.assertEqual(self.client.post(f'{url}approve/').status_code, 200)

    def test_a_filter_can_t_reach_into_another_workspace(self):
        self.act_as(self.asker, 'masterclass')
        self.ask(payment=self.their_payment, amount='2000')
        self.act_as(self.approver)
        for params in ({'payment': self.their_payment.id}, {'lead': self.theirs.lead_id}, {'enrollment': self.theirs.id}):
            self.assertEqual(self.client.get(INBOX, params).data['count'], 0, params)


class QueryTests(CorrectionBase):
    def more(self, count):
        for _ in range(count):
            self.act_as(self.admin)
            payment = self.first_payment(self.confirmed(paid='5000'))
            self.act_as(self.asker)
            self.ask(payment=payment, amount='6000', account=self.bank.id)

    def test_the_inbox_costs_the_same_however_many_wait(self):
        self.more(1)
        self.act_as(self.approver)
        self.client.get(INBOX)
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(self.client.get(INBOX).data['count'], 1)
        queries = len(one)  # read now: the next request clears the log
        self.assertGreater(queries, 0)
        self.more(5)
        self.act_as(self.approver)
        with self.assertNumQueries(queries):
            self.assertEqual(len(self.client.get(INBOX).data['results']), 6)

    def test_the_payments_list_has_no_query_per_rejected_correction(self):
        def reject_all():
            PaymentChangeRequest.objects.filter(status='waiting').update(
                status='rejected', decided_by=self.approver, decided_at=timezone.now(), reject_reason='No',
            )

        self.more(1)
        reject_all()
        self.act_as(self.asker)
        self.client.get('/api/payments/')
        with CaptureQueriesContext(connection) as few:
            self.client.get('/api/payments/')
        queries = len(few)
        self.assertGreater(queries, 0)
        self.more(5)
        reject_all()
        self.act_as(self.asker)
        with self.assertNumQueries(queries):
            rows = self.client.get('/api/payments/', {'page_size': 100}).data['results']
        self.assertEqual(sum(1 for r in rows if r['rejected_correction']), 6)

    def test_the_payments_list_has_no_query_per_waiting_correction(self):
        self.more(1)
        self.client.get('/api/payments/')
        with CaptureQueriesContext(connection) as few:
            self.client.get('/api/payments/')
        queries = len(few)
        self.assertGreater(queries, 0)
        self.more(5)
        with self.assertNumQueries(queries):
            self.client.get('/api/payments/', {'page_size': 100})


class ConcurrentApprovalTests(TransactionTestCase):
    """Real transactions on two connections: a TestCase has only one."""

    # Puts back the rows migrations made (workspaces, roles), which this class's clean-up empties.
    serialized_rollback = True

    def setUp(self):
        for target in ('celery.app.task.Task.apply_async', 'apps.live.events._group_send'):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.asker, self.one, self.two = (
            User.objects.create_user(email=f'{n}@race.test', name=n, password='x', is_superuser=True)
            for n in ('asker', 'one', 'two')
        )
        course = Course.objects.create(name='Python', full_amount=30000)
        lead = Lead.objects.create(full_name='Race', phone='9833333333', email='race@example.com')
        self.enrollment = Enrollment.objects.create(
            lead=lead, course=course, enrollment_date=timezone.localdate(), listed_fee=30000, agreed_amount=30000,
        )
        self.payment = Payment.objects.create(
            enrollment=self.enrollment, amount=5000, payment_date=timezone.now(), payment_method='cash', status='successful',
        )

    def together(self, *calls):
        """Run the calls at the same moment, each on its own connection. Returns 'ok' or the refusal of each."""
        gate, results = threading.Barrier(len(calls)), [None] * len(calls)

        def run(n, call):
            try:
                gate.wait(timeout=10)
                call()
                results[n] = 'ok'
            except Exception as error:  # noqa: BLE001 - checked by the test
                results[n] = f'{type(error).__name__}: {error}'
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(n, call)) for n, call in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads), 'The calls wait for each other')
        return sorted(results)

    def ask(self, amount):
        return payment_corrections.ask(self.payment, data={'amount': Decimal(amount)}, reason='Typo', actor=self.asker)

    def test_two_approvals_at_once_apply_it_once(self):
        correction = self.ask('6000')
        results = self.together(
            lambda: payment_corrections.approve(correction, actor=self.one),
            lambda: payment_corrections.approve(correction, actor=self.two),
        )
        self.assertEqual(results, ['ActionRefused: This correction was already approved.', 'ok'])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('6000'))
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)
        self.assertEqual(Invoice.objects.filter(payment=self.payment).count(), 1)

    def test_two_requests_at_once_leave_one_waiting(self):
        results = self.together(lambda: self.ask('6000'), lambda: self.ask('7000'))
        self.assertIn('ok', results)
        self.assertIn('already waiting', results[0])
        self.assertEqual(PaymentChangeRequest.objects.count(), 1)

    def test_a_void_at_the_same_moment_never_deadlocks_or_corrects_a_voided_payment(self):
        from apps.lead.services import void_payment

        for _ in range(5):
            self.payment = Payment.objects.create(
                enrollment=self.enrollment, amount=100, payment_date=timezone.now(), payment_method='cash', status='successful',
            )
            correction = self.ask('200')
            results = self.together(
                lambda: payment_corrections.approve(correction, actor=self.one),
                lambda: void_payment(self.payment, reason='Twice', user=self.two),
            )
            self.payment.refresh_from_db()
            correction.refresh_from_db()
            self.assertIn('ok', results)
            self.assertEqual(self.payment.status, 'voided', results)
            # Approved then voided, or voided first: never a changed amount with an outdated request.
            self.assertIn((correction.status, self.payment.amount), [('approved', Decimal('200')), ('outdated', Decimal('100'))])
            self.assertFalse(Invoice.objects.filter(payment=self.payment, status='active').exists())
