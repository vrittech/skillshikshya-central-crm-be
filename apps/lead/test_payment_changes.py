"""Payment corrections (apps.lead.payment_changes) and pending_total, through the API."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.account.models import User
from apps.course.models import Course
from apps.global_config.models import EmailLog
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.invoices.services import cancel_invoice
from apps.lead import payment_changes
from apps.lead.models import (
    Enrollment, EnrollmentHistory, Lead, Payment, PaymentAccount, PaymentChangeRequest,
)
from apps.lead.test_flow_money import MoneyFlowBase
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace

ASK = ('lead.view_payment', 'lead.change_payment')
DECIDE = 'lead.approve_paymentchangerequest'


class CorrectionBase(MoneyFlowBase):
    """Sita may ask, Ram may decide, the admin (super admin) records the payments."""

    def setUp(self):
        super().setUp()
        self.sita = self.person('Sita', *ASK)
        self.ram = self.person('Ram', *ASK, DECIDE)
        self.esewa = PaymentAccount.objects.get(name='eSewa', workspace__slug='b2c')

    def person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@test.com', name=name, password='p')
        return give_rights(user, *rights)

    def as_(self, user):
        self.client.force_authenticate(user)

    def ask(self, payment, *, by=None, reason='Typed wrong', **changes):
        """Ask as Sita (or `by`), then act as the admin again."""
        self.as_(by or self.sita)
        response = self.client.post(
            self.url(payment.enrollment, f'payments/{payment.pk}/request-change/'),
            {**changes, 'reason': reason}, format='json',
        )
        self.as_(self.admin)
        return response

    def asked(self, payment, **kwargs):
        response = self.ask(payment, **kwargs)
        self.assertEqual(response.status_code, 201, response.data)
        return PaymentChangeRequest.objects.get(pk=response.data['id'])

    def decide(self, change, what, *, by=None, **body):
        self.as_(by or self.ram)
        response = self.client.post(f'/api/payment-changes/{change.pk}/{what}/', body, format='json')
        self.as_(self.admin)
        return response

    def refused(self, response, text, status=400):
        self.assertEqual(response.status_code, status, response.data)
        self.assertIn(text, str(response.data))

    def status_of(self, change):
        return PaymentChangeRequest.objects.get(pk=change.pk).status

    def receipts(self, payment):
        return list(Invoice.objects.filter(payment=payment).order_by('id').values_list('amount', 'status'))

    def row(self, payment):
        return self.client.get(self.url(payment.enrollment, f'payments/{payment.pk}/')).data


class AskTests(CorrectionBase):
    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')  # 25000 left
        self.payment = self.first_payment(self.enrollment)

    def test_ask_keeps_only_what_changes_and_leaves_the_payment_alone(self):
        response = self.ask(self.payment, amount='3000', notes='', transaction_reference='TXN_1')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['changed'], [
            {'field': 'amount', 'before': '5000.00', 'after': '3000.00'},
            {'field': 'reference', 'before': '', 'after': 'TXN_1'},
        ])
        change = PaymentChangeRequest.objects.get()
        self.assertEqual(change.changes, {'amount': '3000.00', 'transaction_reference': 'TXN_1'})
        self.assertEqual((change.status, change.requested_by, change.reason), ('pending', self.sita, 'Typed wrong'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, 5000)
        self.assertEqual(self.row(self.payment)['pending_change'], change.pk)

    def test_nothing_changed_is_refused(self):
        same = {'amount': '5000', 'payment_date': self.payment.payment_date.isoformat(), 'notes': ' '}
        self.refused(self.ask(self.payment, **same), 'Nothing was changed')
        self.refused(self.ask(self.payment), 'Nothing was changed')
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_reason_and_sane_values_are_needed(self):
        self.assertIn('reason', self.ask(self.payment, amount='3000', reason='  ').data)
        self.assertIn('amount', self.ask(self.payment, amount='0').data)
        self.assertIn('payment_date', self.ask(self.payment, payment_date=(timezone.now() + timedelta(days=9)).isoformat()).data)
        self.esewa.is_active = False
        self.esewa.save()
        self.assertIn('account', self.ask(self.payment, account=self.esewa.pk).data)

    def test_amount_counts_this_payment_as_paid_back(self):
        """25000 left + its own 5000 = 30000 at most."""
        response = self.ask(self.payment, amount='30000.01')
        self.refused(response, 'more than what is left to pay (NPR 30,000)')
        self.assertIn('amount', response.data)
        self.asked(self.payment, amount='30000')

    def test_amount_counts_other_pending_payments_but_not_its_own(self):
        waiting = Payment.objects.get(pk=self.paid_id(self.enrollment, '4000', status='pending'))
        self.refused(self.ask(self.payment, amount='26000.01'), 'NPR 26,000')
        self.refused(self.ask(waiting, amount='25000.01'), 'NPR 25,000')
        self.asked(self.payment, amount='26000')
        self.asked(waiting, amount='25000')

    def test_amount_cannot_go_below_what_was_refunded(self):
        self.added(self.enrollment, 'refund', '2000')
        self.refused(self.ask(self.payment, amount='1999'), 'refunds')
        self.asked(self.payment, amount='2000')

    def test_reference_can_be_fixed_when_nothing_is_left_to_pay(self):
        self.paid_id(self.enrollment, '25000')
        self.added(self.enrollment, 'discount', '1000')  # we owe the student now
        self.asked(self.payment, transaction_reference='TXN_1')

    def test_one_waiting_request_per_payment(self):
        first = self.asked(self.payment, amount='3000')
        self.refused(self.ask(self.payment, by=self.ram, notes='x'), 'already waiting')
        with self.assertRaises(IntegrityError), transaction.atomic():
            PaymentChangeRequest.objects.create(
                enrollment=self.enrollment, payment=self.payment, changes={}, snapshot={}, reason='x')
        self.assertEqual(self.decide(first, 'reject', reason='No').status_code, 200)
        self.asked(self.payment, amount='3000')

    def test_only_pending_and_successful_payments(self):
        for status in ('voided', 'failed', 'refunded'):
            Payment.objects.filter(pk=self.payment.pk).update(status=status)
            self.refused(self.ask(self.payment, amount='3000'), 'can’t be corrected')

    def test_asking_needs_change_payment(self):
        seer = self.person('Seer', 'lead.view_payment', DECIDE)
        self.assertEqual(self.ask(self.payment, by=seer, amount='3000').status_code, 403)


class ApproveTests(CorrectionBase):
    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.first_payment(self.enrollment)

    def test_amount_change_moves_the_money_the_receipt_and_the_history(self):
        change = self.asked(self.payment, amount='3000')
        response = self.decide(change, 'approve')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['status'], response.data['decided_by_name']), ('approved', 'Ram'))

        card = self.card(self.enrollment)
        self.assertEqual((card['total_paid'], card['remaining_amount']), ('3000.00', '27000.00'))
        self.assertEqual(self.receipts(self.payment), [(5000, 'cancelled'), (3000, 'active')])
        new = Invoice.objects.get(payment=self.payment, status='active')
        self.assertEqual((new.total_paid_so_far, new.remaining_balance), (3000, 27000))

        history = next(h for h in self.history(self.enrollment) if h['action'] == 'correct_payment')
        self.assertEqual(history['action_display'], 'Payment corrected')
        self.assertEqual((history['before']['amount'], history['after']['amount']), ('5000.00', '3000.00'))
        for text in ('Typed wrong', 'Asked by Sita', 'approved by Ram'):
            self.assertIn(text, history['reason'])

        row = self.row(self.payment)
        self.assertIsNone(row['pending_change'])
        self.assertEqual(row['last_correction']['changed'][0]['after'], '3000.00')
        # Every money screen follows.
        self.assertEqual(self.client.get('/api/payments/summary/').data['successful_total'], '3000.00')
        # Today the new receipt is emailed, by the same code as Create receipt.
        self.assertEqual(EmailLog.objects.filter(invoice=new).count(), 1)

    def test_date_change_makes_a_new_receipt(self):
        when = (self.payment.payment_date - timedelta(days=3)).replace(microsecond=0)
        change = self.asked(self.payment, payment_date=when.isoformat())
        self.assertEqual(self.decide(change, 'approve').status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.payment_date, when)
        self.assertEqual(self.receipts(self.payment), [(5000, 'cancelled'), (5000, 'active')])

    def test_reference_notes_and_account_keep_the_receipt(self):
        change = self.asked(self.payment, transaction_reference='TXN_1', notes='By hand', account=self.esewa.pk)
        self.assertEqual(self.decide(change, 'approve').status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.transaction_reference, self.payment.notes, self.payment.account),
            ('TXN_1', 'By hand', self.esewa),
        )
        self.assertEqual(self.receipts(self.payment), [(5000, 'active')])
        history = next(h for h in self.history(self.enrollment) if h['action'] == 'correct_payment')
        self.assertEqual(history['after']['account'], 'eSewa')

    def test_a_pending_payment_stays_pending_with_no_receipt(self):
        waiting = Payment.objects.get(pk=self.paid_id(self.enrollment, '4000', status='pending'))
        self.assertEqual(self.decide(self.asked(waiting, amount='6000'), 'approve').status_code, 200)
        waiting.refresh_from_db()
        self.assertEqual((waiting.amount, waiting.status), (6000, 'pending'))
        self.assertEqual(self.receipts(waiting), [])
        self.assertEqual(self.card(self.enrollment)['pending_total'], '6000.00')

    def test_amount_is_checked_again_when_approving(self):
        change = self.asked(self.payment, amount='30000')
        self.paid_id(self.enrollment, '1000')
        self.refused(self.decide(change, 'approve'), 'NPR 29,000')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, 5000)
        self.assertEqual(self.status_of(change), 'pending')  # can still be rejected, or approved later

    def test_a_failing_step_changes_nothing(self):
        change = self.asked(self.payment, amount='3000')
        self.client.raise_request_exception = False
        with mock.patch('apps.lead.services.reissue_receipt', side_effect=RuntimeError('no number')):
            self.assertEqual(self.decide(change, 'approve').status_code, 500)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, 5000)
        self.assertEqual(self.status_of(change), 'pending')
        self.assertEqual(self.receipts(self.payment), [(5000, 'active')])
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())

    def test_approving_twice_applies_it_once(self):
        """Two approvers who both loaded it as waiting: the second finds it decided, under the lock."""
        change = self.asked(self.payment, amount='3000')
        stale = PaymentChangeRequest.objects.get(pk=change.pk)
        payment_changes.approve(change, actor=self.ram)
        with self.assertRaisesMessage(payment_changes.ActionRefused, 'already approved'):
            payment_changes.approve(stale, actor=self.admin)
        self.assertEqual(EnrollmentHistory.objects.filter(action='correct_payment').count(), 1)
        self.assertEqual(Invoice.objects.filter(payment=self.payment, status='active').count(), 1)

    def test_approving_locks_payment_enrollment_and_request(self):
        """What makes the second of two approvers wait. A test in one connection can't show the waiting itself."""
        change = self.asked(self.payment, amount='3000')
        with CaptureQueriesContext(connection) as queries:
            payment_changes.approve(change, actor=self.ram)
        locked = [q['sql'].split(' FROM ')[1].split()[0].strip('"') for q in queries if 'FOR UPDATE' in q['sql']]
        self.assertEqual(
            locked[:3], [m._meta.db_table for m in (Payment, Enrollment, PaymentChangeRequest)], locked,
        )

    def test_an_account_switched_off_since_is_refused(self):
        change = self.asked(self.payment, account=self.esewa.pk)
        PaymentAccount.objects.filter(pk=self.esewa.pk).update(is_active=False)
        self.refused(self.decide(change, 'approve'), 'switched off')
        self.payment.refresh_from_db()
        self.assertNotEqual(self.payment.account, self.esewa)
        self.assertEqual(self.status_of(change), 'pending')

    def test_a_receipt_cancelled_by_hand_stays_cancelled(self):
        cancel_invoice(Invoice.objects.get(payment=self.payment), reason='By hand', user=self.admin)
        self.assertEqual(self.decide(self.asked(self.payment, amount='3000'), 'approve').status_code, 200)
        self.assertEqual(self.receipts(self.payment), [(5000, 'cancelled')])


class OutdatedTests(CorrectionBase):
    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.first_payment(self.enrollment)

    def test_void_makes_it_outdated(self):
        change = self.asked(self.payment, amount='3000')
        self.assertEqual(self.void(self.enrollment, self.payment.pk).status_code, 200)
        self.assertEqual(self.status_of(change), 'outdated')
        self.refused(self.decide(change, 'approve'), 'already outdated')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.status), (5000, 'voided'))

    def test_delete_makes_it_outdated_and_keeps_it_in_the_inbox(self):
        change = self.asked(self.payment, amount='3000')
        response = self.client.delete(self.url(self.enrollment, f'payments/{self.payment.pk}/') + '?reason=Twice')
        self.assertEqual(response.status_code, 204)
        self.as_(self.ram)
        row = self.client.get('/api/payment-changes/', {'status': 'outdated'}).data['results'][0]
        self.assertEqual((row['id'], row['payment'], row['amount']), (change.pk, None, '5000.00'))

    def test_a_payment_changed_since_is_refused_and_saved_as_outdated(self):
        change = self.asked(self.payment, amount='3000')
        moved = self.client.post(
            self.url(self.enrollment, f'payments/{self.payment.pk}/account/'),
            {'account': self.esewa.pk, 'reason': 'Went to eSewa'}, format='json',
        )
        self.assertEqual(moved.status_code, 200, moved.data)
        self.refused(self.decide(change, 'approve'), 'changed after this correction was asked for')
        self.assertEqual(self.status_of(change), 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, 5000)

    def test_a_pending_payment_confirmed_since_is_outdated(self):
        waiting = Payment.objects.get(pk=self.paid_id(self.enrollment, '4000', status='pending'))
        change = self.asked(waiting, amount='3000')
        self.assertEqual(self.client.post(self.url(self.enrollment, f'payments/{waiting.pk}/confirm/')).status_code, 200)
        self.refused(self.decide(change, 'approve'), 'Outdated')
        self.assertEqual(self.status_of(change), 'outdated')

    def test_deleting_the_student_takes_the_requests_too(self):
        self.asked(self.payment, amount='3000')
        self.assertEqual(self.client.delete(f'/api/students/{self.enrollment.student_id}/').status_code, 204)
        self.assertFalse(PaymentChangeRequest._base_manager.exists())


class TwoPeopleTests(CorrectionBase):
    def setUp(self):
        super().setUp()
        self.enrollment = self.confirmed(paid='5000')
        self.payment = self.first_payment(self.enrollment)

    def test_nobody_decides_their_own_not_even_the_super_admin(self):
        for person in (self.ram, self.admin):
            change = self.asked(self.payment, by=person, amount='3000')
            self.assertEqual(change.status, 'pending')  # the approve right doesn't apply it at once
            self.refused(self.decide(change, 'approve', by=person), 'someone else', 403)
            self.refused(self.decide(change, 'reject', by=person, reason='x'), 'someone else', 403)
            self.assertEqual(self.decide(change, 'withdraw', by=person).status_code, 200)
            self.assertEqual(self.status_of(change), 'withdrawn')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, 5000)

    def test_reject_needs_a_reason_and_the_person_who_asked_sees_it(self):
        change = self.asked(self.payment, amount='3000')
        self.assertIn('reason', self.decide(change, 'reject', reason=' ').data)
        self.assertEqual(self.decide(change, 'reject', reason='The bank says 5000').status_code, 200)
        self.refused(self.decide(change, 'approve'), 'already rejected')
        self.assertIsNone(self.row(self.payment)['my_rejected_change'])  # the admin didn't ask
        self.as_(self.sita)
        self.assertEqual(self.row(self.payment)['my_rejected_change']['reject_reason'], 'The bank says 5000')

    def test_only_the_person_who_asked_withdraws(self):
        change = self.asked(self.payment, amount='3000')
        self.assertTrue(self._row_as(self.sita)['can_withdraw_change'])
        self.assertFalse(self._row_as(self.ram)['can_withdraw_change'])
        self.assertEqual(self.decide(change, 'withdraw', by=self.ram).status_code, 404)
        self.assertEqual(self.decide(change, 'withdraw', by=self.sita).status_code, 200)
        self.assertIsNone(self.row(self.payment)['pending_change'])

    def _row_as(self, user):
        self.as_(user)
        return self.row(self.payment)

    def test_the_inbox_needs_the_approve_right(self):
        change = self.asked(self.payment, amount='3000')
        self.as_(self.sita)
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)
        self.assertEqual(self.decide(change, 'approve', by=self.sita).status_code, 403)
        other = self.person('Hari', *ASK)
        self.assertEqual(self.decide(change, 'reject', by=other, reason='x').status_code, 403)
        self.assertEqual(self.status_of(change), 'pending')

    def test_the_right_is_on_the_roles_screen_under_money(self):
        from apps.account.rights import grouped

        money = next(s for s in grouped() if s['section'] == 'Money')
        group = next(g for g in money['groups'] if g['key'] == 'lead.paymentchangerequest')
        self.assertEqual([r['perm'] for r in group['rights']], [DECIDE])

    def test_another_workspace_is_not_found(self):
        other = Workspace.objects.exclude(slug='b2c').exclude(slug='b2b').first()
        with use_workspace(other.pk):
            lead = Lead.objects.create(full_name='Elsewhere', phone='9800000077')
            course = Course.objects.create(name='Elsewhere', full_amount=9000)
            enrollment = Enrollment.objects.create(
                lead=lead, course=course, enrollment_date=self.today, listed_fee=9000, agreed_amount=9000)
            payment = Payment.objects.create(
                enrollment=enrollment, amount=1000, payment_date=timezone.now(), status='successful')
            change = payment_changes.ask(payment, values={'amount': Decimal('500')}, reason='x', actor=self.sita)
        here = self.asked(self.payment, amount='3000')
        self.as_(self.ram)
        rows = self.client.get('/api/payment-changes/').data['results']
        self.assertEqual([r['id'] for r in rows], [here.pk])
        self.assertEqual(self.client.get(f'/api/payment-changes/{change.pk}/').status_code, 404)
        self.assertEqual(self.decide(change, 'approve').status_code, 404)
        self.assertEqual(self.decide(change, 'reject', reason='x').status_code, 404)
        self.assertEqual(self.decide(change, 'withdraw', by=self.sita).status_code, 404)
        self.assertEqual(self.ask(payment, amount='400').status_code, 404)


class QueryCountTests(CorrectionBase):
    def _count(self, url):
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(queries)

    def test_inbox_and_payment_lists_run_a_fixed_number_of_queries(self):
        enrollment = self.confirmed(paid='1000')
        self.asked(self.first_payment(enrollment), amount='900')
        urls = ['/api/payment-changes/', '/api/payments/', self.url(enrollment, 'payments/')]
        before = {url: self._count(url) for url in urls}
        for _ in range(4):
            self.asked(Payment.objects.get(pk=self.paid_id(enrollment, '1000')), amount='900')
            self.asked(self.first_payment(self.confirmed(paid='1000')), amount='900')
        for url in urls:
            with self.assertNumQueries(before[url]):
                self.assertGreaterEqual(self.client.get(url).data['count'], 5)


class PendingTotalTests(CorrectionBase):
    def test_counts_only_pending_payments(self):
        enrollment = self.confirmed(paid='5000')
        self.assertEqual(self.card(enrollment)['pending_total'], '0.00')
        self.paid_id(enrollment, '4000', status='pending')
        gone = self.paid_id(enrollment, '2000', status='pending')
        self.assertEqual(self.card(enrollment)['pending_total'], '6000.00')
        self.void(enrollment, gone)
        self.assertEqual(self.card(enrollment)['pending_total'], '4000.00')

    def test_remaining_less_pending_is_exactly_what_the_server_takes(self):
        enrollment = self.confirmed(paid='20000')
        self.paid_id(enrollment, '4000', status='pending')
        card = self.card(enrollment)
        now = Decimal(card['remaining_amount']) - Decimal(card['pending_total'])
        self.assertEqual(now, 6000)
        self.refused(self.pay(enrollment, str(now + Decimal('0.01'))), 'NPR 6,000')
        self.paid_id(enrollment, str(now))
        self.refused(self.pay(enrollment, '1'), 'Nothing is left')

    def test_adds_no_query_to_the_enrollments_list(self):
        lead = self.lead()
        for name in ('Java', 'Go', 'Rust'):
            course = Course.objects.create(name=name, full_amount=20000)
            enrollment = self.confirmed(lead=lead, course=course, agreed='20000', paid='1000')
            self.paid_id(enrollment, '500', status='pending')
        url = f'/api/leads/{lead.id}/enrollments/'
        self.client.get(url)
        with mock.patch.object(Enrollment, 'pending_total', Decimal('0')), CaptureQueriesContext(connection) as without:
            self.client.get(url)
        with self.assertNumQueries(len(without)):
            rows = self.client.get(url).data['results']
        self.assertEqual([r['pending_total'] for r in rows], ['500.00'] * 3)
