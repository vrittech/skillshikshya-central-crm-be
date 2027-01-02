"""Payment corrections: one person asks, someone else approves or rejects, and the
money, receipts and history follow. Also what the enrollment says is still pending."""
import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import connection, connections
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.branch.models import Branch
from apps.course.models import Course
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead import payment_edits, services
from apps.lead.models import (
    Enrollment, EnrollmentHistory, Lead, Notification, Payment, PaymentAccount, PaymentChange,
)
from apps.lead.test_flow_money import MoneyFlowBase, money
from apps.workspace.context import default_workspace_id
from apps.workspace.models import Workspace

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')
ASK, APPROVE = 'lead.change_payment', 'lead.approve_paymentchangerequest'
INBOX = '/api/payment-changes/'


class CorrectionBase(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self.person('Asker', *SEE, ASK)
        self.approver = self.person('Approver', *SEE, APPROVE)
        self.as_(self.asker)

    def person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pe.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def as_(self, user):
        self.client.force_authenticate(user)

    def ask(self, expect=201, payment=None, **body):
        """Ask as whoever is signed in."""
        payment = payment or self.payment
        body.setdefault('reason', 'Typed wrong')
        response = self.client.post(
            self.url(payment.enrollment, f'payments/{payment.id}/request-change/'), body, format='json',
        )
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def decide(self, change, action, expect=200, user=None, **body):
        self.as_(user or self.approver)
        response = self.client.post(f"{INBOX}{change['id']}/{action}/", body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def status_of(self, change):
        return PaymentChange.objects.get(pk=change['id']).status

    def receipts(self, status='active'):
        return list(
            Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True),
        )

    def figures(self):
        """Paid and left to pay, as the lead page gets them."""
        self.as_(self.admin)
        data = self.client.get(self.url(self.enrollment)).data
        return money(data['total_paid']), money(data['remaining_amount'])


class AskTests(CorrectionBase):
    def test_asking_changes_nothing_until_it_is_approved(self):
        with self.captureOnCommitCallbacks(execute=True):
            change = self.ask(amount='7000', reason='Typed 5000, paid 7000')
        self.assertEqual((change['status'], change['summary']), ('pending', ['Amount: NPR 5,000 → NPR 7,000']))
        self.assertEqual((change['can_decide'], change['can_cancel']), (False, True))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        row = self.client.get(self.url(self.enrollment, f'payments/{self.payment.id}/')).data
        self.assertEqual(row['pending_change']['id'], change['id'])
        told = Notification.objects.filter(title='Payment correction to approve')
        self.assertIn(self.approver.pk, told.values_list('recipient', flat=True))
        self.assertNotIn(self.asker.pk, told.values_list('recipient', flat=True))

    def test_the_super_admin_asks_too_and_nothing_applies_at_once(self):
        self.as_(self.admin)
        self.assertEqual(self.ask(amount='7000')['status'], 'pending')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_nothing_changed_or_no_reason_is_refused(self):
        same = {'amount': '5000.00', 'payment_date': self.payment.payment_date.isoformat(),
                'transaction_reference': '', 'notes': ' '}
        self.assertIn('Nothing changed', str(self.ask(400, **same)['detail']))
        self.assertIn('Say why', str(self.ask(400, amount='6000', reason=' ')['reason']))
        self.assertFalse(PaymentChange.objects.exists())

    def test_the_amount_may_take_back_what_this_payment_holds(self):
        # 25000 is left and this payment holds 5000: at most 30000.
        refused = self.ask(400, amount='30000.01')['amount']
        self.assertIn('NPR 30,000', str(refused))
        self.ask(amount='30000')

    def test_a_fully_paid_enrollment_can_still_be_corrected_down(self):
        self.as_(self.admin)
        last = Payment.objects.get(pk=self.paid_id(self.enrollment, '25000'))
        self.as_(self.asker)
        self.ask(payment=last, amount='20000')

    def test_other_pending_payments_count_but_not_its_own(self):
        self.as_(self.admin)
        pending = Payment.objects.get(pk=self.paid_id(self.enrollment, '4000', status='pending'))
        self.as_(self.asker)
        self.assertIn('NPR 26,000', str(self.ask(400, amount='26001')['amount']))
        self.assertIn('NPR 25,000', str(self.ask(400, payment=pending, amount='25001')['amount']))
        self.ask(payment=pending, amount='25000')

    def test_it_cannot_drop_below_what_was_refunded(self):
        self.as_(self.admin)
        self.added(self.enrollment, 'refund', '3000')
        self.as_(self.asker)
        self.assertIn('refunds', str(self.ask(400, amount='2999')['amount']))
        self.ask(amount='3000')

    def test_the_date_and_account_follow_the_rules_of_a_new_payment(self):
        future = (timezone.now() + timedelta(days=30)).isoformat()
        self.assertIn('future', str(self.ask(400, payment_date=future)['payment_date']))
        old = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('in use', str(self.ask(400, account=old.id)['account']))

    def test_one_waiting_request_per_payment(self):
        first = self.ask(amount='6000')
        self.assertIn('already waiting', str(self.ask(400, amount='7000')['detail']))
        self.decide(first, 'reject', reason='No')
        self.as_(self.asker)
        self.ask(amount='7000')

    def test_only_pending_and_successful_payments(self):
        for status in ('voided', 'failed', 'refunded'):
            Payment.objects.filter(pk=self.payment.pk).update(status=status)
            self.assertIn(f'A {status} payment', str(self.ask(400, amount='6000')['detail']))

    def test_an_online_payment_keeps_its_amount_and_account(self):
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', str(self.ask(400, amount='6000')['detail']))
        self.ask(transaction_reference='FP-9')


class ApproveTests(CorrectionBase):
    def test_an_amount_change_moves_the_money_the_receipt_and_the_history(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        change = self.ask(amount='7000', account=self.bank.id, reason='Typed 5000, paid 7000')
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.decide(change, 'approve')['status'], 'approved')
        self.assertEqual(self.figures(), (money(7000), money(23000)))
        # The old receipt is cancelled, and the one active receipt has the new figures.
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        receipt = Invoice.objects.get(payment=self.payment, status='active')
        self.assertEqual(
            (receipt.amount, receipt.total_paid_so_far, receipt.remaining_balance),
            (Decimal('7000'), Decimal('7000'), Decimal('23000')),
        )
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='correct_payment')
        self.assertEqual(row.get_action_display(), 'Payment corrected')
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '7000.00'))
        self.assertEqual(row.after['account'], 'Nabil Bank')
        self.assertEqual((row.after['requested_by'], row.after['approved_by']), ('Asker', 'Approver'))
        self.assertEqual((row.performed_by, row.reason), (self.approver, 'Typed 5000, paid 7000'))
        self.assertTrue(
            Notification.objects.filter(recipient=self.asker, title='Payment correction approved').exists(),
        )
        listed = self.client.get(self.url(self.enrollment, f'payments/{self.payment.id}/')).data
        self.assertEqual(listed['last_correction']['decided_by_name'], 'Approver')
        self.assertIsNone(listed['pending_change'])

    def test_a_date_change_makes_a_new_receipt(self):
        old = self.receipts()
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        self.decide(self.ask(payment_date=when.isoformat()), 'approve')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.payment_date, when)
        self.assertEqual(self.receipts('cancelled'), old)
        self.assertEqual(len(self.receipts()), 1)

    def test_a_reference_or_note_keeps_the_receipt(self):
        old = self.receipts()
        self.decide(self.ask(transaction_reference='TX-1', notes='Paid by the father'), 'approve')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.transaction_reference, self.payment.notes), ('TX-1', 'Paid by the father'))
        self.assertEqual((self.receipts(), self.receipts('cancelled')), (old, []))

    def test_a_pending_payment_gets_no_receipt(self):
        self.as_(self.admin)
        pending = Payment.objects.get(pk=self.paid_id(self.enrollment, '4000', status='pending'))
        self.as_(self.asker)
        self.decide(self.ask(payment=pending, amount='6000'), 'approve')
        pending.refresh_from_db()
        self.assertEqual((pending.amount, pending.status), (Decimal('6000'), 'pending'))
        self.assertFalse(pending.invoices.exists())

    def test_the_amount_is_checked_again_when_approved(self):
        change = self.ask(amount='30000')
        self.as_(self.admin)
        self.paid_id(self.enrollment, '1000')
        refused = self.decide(change, 'approve', 400)
        self.assertIn('NPR 29,000', str(refused['amount']))
        # The payment itself is as it was, so the request can still be approved later.
        self.assertEqual(self.status_of(change), 'pending')

    def test_a_failed_step_undoes_everything(self):
        change, receipt = self.ask(amount='7000'), self.receipts()
        self.as_(self.approver)
        with mock.patch.object(services, '_make_receipt', side_effect=services.ActionRefused('No receipt')):
            self.decide(change, 'approve', 400)
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.status_of(change)), (Decimal('5000'), 'pending'))
        self.assertEqual(self.receipts(), receipt)
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())

    def test_it_is_applied_once(self):
        change = self.ask(amount='7000')
        self.decide(change, 'approve')
        self.assertIn('already approved', str(self.decide(change, 'approve', 400)['detail']))
        self.assertIn('already approved', str(self.decide(change, 'reject', 400, reason='No')['detail']))
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)

    def test_a_rejection_needs_a_reason_and_changes_nothing(self):
        change = self.ask(amount='7000')
        self.assertIn('Say why', str(self.decide(change, 'reject', 400, reason=' ')['reason']))
        with self.captureOnCommitCallbacks(execute=True):
            self.decide(change, 'reject', reason='Bank shows 5000')
        self.assertEqual(self.figures(), (money(5000), money(25000)))
        # The person who asked sees why on the payment; nobody else does.
        url = self.url(self.enrollment, f'payments/{self.payment.id}/')
        self.assertIsNone(self.client.get(url).data['my_rejected_change'])
        self.as_(self.asker)
        self.assertEqual(self.client.get(url).data['my_rejected_change']['reject_reason'], 'Bank shows 5000')
        self.assertTrue(
            Notification.objects.filter(recipient=self.asker, title='Payment correction rejected').exists(),
        )


class OutdatedTests(CorrectionBase):
    def refused_as_outdated(self, change):
        self.assertIn('outdated', str(self.decide(change, 'approve', 400)['detail']))
        self.assertEqual(self.status_of(change), 'outdated')

    def test_voiding_outdates_the_request(self):
        change = self.ask(amount='7000')
        self.assertEqual(self.void(self.enrollment, self.payment.id).status_code, 200)
        self.assertEqual(self.status_of(change), 'outdated')
        self.refused_as_outdated(change)
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, self.payment.amount), ('voided', Decimal('5000')))

    def test_deleting_outdates_the_request_and_it_stays_in_the_inbox(self):
        change = self.ask(amount='7000')
        self.as_(self.admin)
        gone = self.client.delete(
            self.url(self.enrollment, f'payments/{self.payment.id}/'), {'reason': 'Never paid'}, format='json',
        )
        self.assertEqual(gone.status_code, 204)
        self.refused_as_outdated(change)
        row = self.client.get(INBOX, {'status': 'outdated'}).data['results'][0]
        self.assertEqual((row['id'], row['payment'], row['payment_amount']), (change['id'], None, None))
        self.assertEqual((row['lead'], row['course_name']), (self.enrollment.lead_id, 'Python'))

    def test_any_change_of_the_payment_outdates_it_even_of_another_field(self):
        change = self.ask(amount='7000')
        services.change_payment_account(self.payment, account=self.bank, reason='Moved', user=self.admin)
        self.refused_as_outdated(change)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_confirming_a_pending_payment_outdates_it(self):
        self.as_(self.admin)
        pending = Payment.objects.get(pk=self.paid_id(self.enrollment, '4000', status='pending'))
        self.as_(self.asker)
        change = self.ask(payment=pending, amount='6000')
        services.confirm_payment(pending, user=self.admin)
        self.refused_as_outdated(change)


class RightsTests(CorrectionBase):
    def test_nobody_decides_their_own_not_even_the_super_admin(self):
        both = self.person('Both', *SEE, ASK, APPROVE)
        for user in (both, self.admin):
            self.as_(user)
            change = self.ask(amount='7000')
            self.assertFalse(change['can_decide'])
            self.assertIn('someone else', str(self.decide(change, 'approve', 403, user=user)['detail']))
            self.assertIn('someone else', str(self.decide(change, 'reject', 403, user=user, reason='x')['detail']))
            self.assertEqual(self.status_of(change), 'pending')
            self.assertEqual(self.decide(change, 'cancel', user=user)['status'], 'cancelled')
        self.assertEqual(self.figures(), (money(5000), money(25000)))

    def test_only_the_person_who_asked_withdraws_it_and_only_while_it_waits(self):
        change = self.ask(amount='7000')
        self.decide(change, 'cancel', 403, user=self.approver)
        self.decide(change, 'approve')
        self.decide(change, 'cancel', 400, user=self.asker)

    def test_each_step_needs_its_right(self):
        reader = self.person('Reader', *SEE)
        change = self.ask(amount='7000')
        for user in (reader, self.approver):
            self.as_(user)
            self.ask(403, amount='8000')
        for user in (reader, self.asker):
            self.decide(change, 'approve', 403, user=user)
            self.decide(change, 'reject', 403, user=user, reason='x')
            self.assertEqual(self.client.get(INBOX).status_code, 403)
            self.assertEqual(self.client.get(f"{INBOX}{change['id']}/").status_code, 403)
        self.as_(self.approver)
        self.assertEqual(self.client.get(INBOX).status_code, 200)

    def test_people_who_ask_list_only_their_own(self):
        self.ask(amount='7000')
        other = self.person('Other', *SEE, ASK)
        self.assertEqual(self.client.get(INBOX, {'mine': 'true'}).data['count'], 1)
        self.as_(other)
        self.assertEqual(self.client.get(INBOX, {'mine': 'true'}).data['count'], 0)

    def test_the_right_is_on_the_roles_screen_with_the_money_rights(self):
        self.as_(self.admin)
        sections = self.client.get('/api/permissions/grouped/').data
        self.assertIn('approve_paymentchangerequest', str(sections))
        self.assertNotIn('add_paymentchange', str(sections))

    def test_another_workspace_gets_404(self):
        change = self.ask(amount='7000')
        elsewhere = Workspace.objects.get(slug=Workspace.MASTERCLASS)
        self.approver.workspaces.add(elsewhere)
        # The workspace comes with the sign-in, so this needs a real token.
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.approver)}')
        row = f"{INBOX}{change['id']}/"
        for slug, listed, found in ((Workspace.B2C, 1, 200), (Workspace.MASTERCLASS, 0, 404)):
            self.client.defaults['HTTP_X_WORKSPACE'] = slug
            self.assertEqual(self.client.get(INBOX).data['count'], listed)
            self.assertEqual(self.client.get(row).status_code, found)
        for action in ('approve', 'reject', 'cancel'):
            self.assertEqual(self.client.post(f'{row}{action}/', {'reason': 'x'}).status_code, 404)
        self.assertEqual(PaymentChange._base_manager.get(pk=change['id']).status, 'pending')


class QueryCountTests(CorrectionBase):
    def more(self, count):
        """Students with a successful, a pending and a corrected payment each, and a waiting request."""
        for _ in range(count):
            self.as_(self.admin)
            enrollment = self.confirmed(paid='5000')
            paid = enrollment.payments.get()
            self.paid_id(enrollment, '4000', status='pending')
            self.as_(self.asker)
            self.decide(self.ask(payment=paid, amount='6000'), 'approve')
            self.as_(self.asker)
            self.ask(payment=paid, notes='x')

    def queries(self, url, **params):
        with CaptureQueriesContext(connection) as seen:
            self.assertEqual(self.client.get(url, params).status_code, 200)
        return len(seen)

    def test_the_inbox_and_the_payment_lists_run_a_fixed_number_of_queries(self):
        self.more(1)
        self.as_(self.approver)
        self.client.get(INBOX)
        inbox, payments = self.queries(INBOX), self.queries('/api/payments/')
        self.more(4)
        self.as_(self.approver)
        with self.assertNumQueries(inbox):
            self.assertEqual(self.client.get(INBOX).data['count'], 9 + 1)
        with self.assertNumQueries(payments):
            self.client.get('/api/payments/')

    def test_one_enrollments_payments_run_a_fixed_number_of_queries(self):
        url = self.url(self.enrollment, 'payments/')
        self.ask(notes='x')
        few = self.queries(url)
        self.as_(self.admin)
        for _ in range(4):
            extra = Payment.objects.get(pk=self.paid_id(self.enrollment, '100'))
            self.ask(payment=extra, notes='x')
        self.as_(self.asker)
        with self.assertNumQueries(few):
            self.assertEqual(self.client.get(url).data['count'], 5)

    def test_pending_total_adds_no_query_per_enrollment(self):
        self.more(3)
        self.as_(self.admin)
        lead = self.enrollment.lead
        for _ in range(2):
            self.paid_id(self.enroll(lead=lead), '1000', status='pending')
        for url in ('/api/enrollments/', f'/api/leads/{lead.id}/enrollments/'):
            self.client.get(url)
            with mock.patch.object(Enrollment, 'pending_total', Decimal('0')):
                without = self.queries(url)
            with self.assertNumQueries(without):
                rows = self.client.get(url).data['results']
            self.assertGreater(len([r for r in rows if money(r['pending_total']) > 0]), 1)


class PendingTotalTests(MoneyFlowBase):
    def pending(self, enrollment):
        """The figure on both enrollment APIs, which must agree."""
        nested = self.client.get(self.url(enrollment)).data['pending_total']
        listed = self.client.get('/api/enrollments/', {'lead': enrollment.lead_id}).data['results'][0]['pending_total']
        self.assertEqual(nested, listed)
        return money(nested)

    def test_it_counts_pending_payments_only(self):
        enrollment = self.confirmed(paid='5000')
        self.assertEqual(self.pending(enrollment), money(0))
        first = self.paid_id(enrollment, '4000', status='pending')
        second = self.paid_id(enrollment, '1500', status='pending')
        self.assertEqual(self.pending(enrollment), money(5500))
        self.assertEqual(self.void(enrollment, first).status_code, 200)
        self.assertEqual(self.pending(enrollment), money(1500))
        confirm = self.client.post(self.url(enrollment, f'payments/{second}/confirm/'))
        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(self.pending(enrollment), money(0))

    def test_what_remains_less_pending_is_exactly_what_the_server_takes(self):
        enrollment = self.confirmed(paid='20000')
        self.paid_id(enrollment, '4000', status='pending')
        data = self.client.get(self.url(enrollment)).data
        can_take = money(data['remaining_amount']) - money(data['pending_total'])
        self.assertEqual(can_take, money(6000))
        self.assertIn('NPR 6,000', str(self.pay(enrollment, '10000').data['amount']))
        self.assertEqual(self.pay(enrollment, str(can_take + Decimal('0.01'))).status_code, 400)
        self.assertEqual(self.pay(enrollment, str(can_take)).status_code, 201)


class TwoApproversTests(TransactionTestCase):
    """Real transactions, so the row locks do their work. Django runs these after every TestCase."""

    def test_two_approvals_at_the_same_moment_apply_it_once(self):
        asker, one, two = (
            User.objects.create_user(email=f'{name}@race.test', name=name, password='x') for name in ('a', 'b', 'c')
        )
        give_rights(asker, ASK)
        approvers = [give_rights(user, APPROVE) for user in (one, two)]
        branch = Branch.objects.create(name='Kathmandu', code='KTM')
        course = Course.objects.create(name='Python', full_amount=30000)
        lead = Lead.objects.create(full_name='Race', phone='9811100001', branch=branch)
        enrollment = Enrollment.objects.create(
            lead=lead, course=course, listed_fee=30000, agreed_amount=30000,
            enrollment_date=timezone.localdate(), created_by=asker,
        )
        payment = Payment.objects.create(
            enrollment=enrollment, amount=5000, payment_date=timezone.now(), status='successful', received_by=asker,
        )
        change = payment_edits.ask(
            payment, data={'amount': Decimal('7000')}, reason='Typed wrong', actor=User.objects.get(pk=asker.pk),
        )
        start, results = threading.Barrier(2), []

        def press(user):
            try:
                start.wait()
                payment_edits.approve(change, actor=user)
                results.append('applied')
            except APIException as refused:
                results.append(str(refused.detail))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=press, args=(user,)) for user in approvers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ['This correction was already approved.', 'applied'])
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)
        self.assertEqual(Invoice.objects.filter(payment=payment, status='active').count(), 1)
