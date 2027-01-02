"""Requirement 20 and US-1, US-3, US-4: a payment edit always waits for a different person,
and is applied safely or not at all.
lead.change_payment or lead.add_paymentchange asks; lead.approve_paymentchangerequest decides."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead import payment_edits
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id
from apps.workspace.models import Workspace

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')
APPROVE = 'lead.approve_paymentchangerequest'
LIST = '/api/payment-changes/'


class PaymentEditTests(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, 'lead.add_paymentchange')
        self.editor = self._person('Editor', *SEE, 'lead.change_payment')
        self.approver = self._person('Approver', *SEE, APPROVE)
        # Holds every payment right, so only being the asker can stop them.
        self.manager = self._person('Manager', *SEE, 'lead.change_payment', APPROVE)

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pe.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def edit(self, expect, payment=None, **body):
        payment = payment or self.payment
        response = self.client.post(
            self._url(payment.enrollment, f'payments/{payment.id}/edit/'), body, format='json',
        )
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def ask(self, user, payment=None, **body):
        """Ask as `user`; the id of the waiting edit."""
        self._as(user)
        return self.edit(202, payment, **{'reason': 'Wrong', **body})['change']['id']

    def decide(self, user, change, action='approve', **body):
        self._as(user)
        return self.client.post(f'{LIST}{change}/{action}/', body, format='json')

    def apply(self, **body):
        """Asked by one person and approved by another."""
        return self._ok(self.decide(self.approver, self.ask(self.editor, **body)))

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def amount(self):
        self.payment.refresh_from_db()
        return self.payment.amount

    # ------------------------------------------------------------ asking

    def test_asking_always_waits_whoever_asks(self):
        for user in (self.asker, self.editor, self.manager, self.admin):
            with self.subTest(user.name):
                self._as(user)
                data = self.edit(202, amount='6000', reason='Typed 5000, paid 6000')
                self.assertEqual(data['change']['status'], 'pending')
                self.assertEqual(data['payment']['pending_change']['summary'], ['Amount: NPR 5,000 → NPR 6,000'])
                self.assertEqual(self.amount(), Decimal('5000'))
                self._ok(self.decide(user, data['change']['id'], 'cancel'))

    def test_asking_needs_a_right_to_ask(self):
        for name, rights in (('Nobody', ()), ('Decider', (APPROVE,))):
            self._as(self._person(name, *SEE, *rights))
            self.edit(403, notes='x', reason='x')

    def test_one_waiting_edit_per_payment(self):
        self.ask(self.asker, amount='7000')
        self._as(self.editor)
        self.assertIn('already waiting', str(self.edit(400, amount='8000', reason='Again')))

    def test_refusals(self):
        self.assertIn('Nothing changed', str(self.edit(400, amount='5000', reason='x')))
        self.assertIn('Say why', str(self.edit(400, amount='100', reason=' ')['reason']))
        self.assertIn('more than 0', str(self.edit(400, amount='0', reason='x')['amount']))
        inactive = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('in use', str(self.edit(400, account=inactive.id, reason='x')['account']))
        for status in ('voided', 'failed', 'refunded'):
            Payment.objects.filter(pk=self.payment.pk).update(status=status)
            self.assertIn(f'{status} payment', str(self.edit(400, notes='x', reason='x')))

    def test_an_online_payment_keeps_its_amount_and_account(self):
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', str(self.edit(400, amount='100', reason='x')))
        self.assertIn('online', str(self.edit(400, account=self.bank.id, reason='x')))
        self.edit(202, transaction_reference='FP-9', reason='Reference')

    # ------------------------------------------------------------ the amount

    def test_a_successful_payment_counts_its_own_amount_as_paid_back(self):
        # 25000 left + its own 5000.
        self.assertIn('NPR 30,000', str(self.edit(400, amount='30001', reason='x')['amount']))
        self.edit(202, amount='30000', reason='Paid in full')

    def test_a_payment_that_covers_the_whole_fee_can_be_lowered(self):
        self.apply(amount='30000')
        self.apply(amount='20000')
        self.assertEqual(self.amount(), Decimal('20000'))

    def test_other_pending_payments_count_but_not_its_own(self):
        pending = [
            Payment.objects.create(
                enrollment=self.enrollment, amount=amount, payment_method='cash', status='pending',
                payment_date=timezone.now(),
            )
            for amount in (4000, 1000)
        ]
        # 25000 left - the other pending 1000.
        self.assertIn('NPR 24,000', str(self.edit(400, pending[0], amount='24001', reason='x')['amount']))
        self.edit(202, pending[0], amount='24000', reason='x')
        # 25000 left + its own 5000 - both pending.
        self.assertIn('NPR 25,000', str(self.edit(400, amount='25001', reason='x')['amount']))
        self.edit(202, amount='25000', reason='x')

    def test_a_payment_cannot_drop_below_what_was_refunded(self):
        self.enrollment.adjustments.create(kind='refund', amount=3000, reason='x', created_by=self.admin)
        self.assertIn('refunds', str(self.edit(400, amount='2999', reason='x')['amount']))
        self.edit(202, amount='3000', reason='x')

    # ------------------------------------------------------------ deciding

    def test_approving_applies_it_with_a_new_receipt_and_history(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        with self.captureOnCommitCallbacks(execute=True):
            change = self.ask(
                self.asker, amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                transaction_reference='TX-1', reason='Typed 5000, paid 6000',
            )
        # Those who can decide hear of it, and nobody else.
        told = Notification.objects.filter(title='Payment correction to approve').values_list('recipient', flat=True)
        self.assertEqual(set(told), {self.approver.pk, self.manager.pk, self.admin.pk})
        self._as(self.approver)
        listed = self.client.get(LIST, {'status': 'pending', 'lead': self.enrollment.lead_id})
        self.assertEqual([(row['id'], row['can_decide']) for row in listed.data['results']], [(change, True)])

        with self.captureOnCommitCallbacks(execute=True):
            approved = self._ok(self.decide(self.approver, change))
        self.assertEqual((approved['status'], approved['decided_by']), ('approved', self.approver.pk))
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.account, self.payment.transaction_reference, self.payment.payment_date),
            (Decimal('6000'), self.bank, 'TX-1', when),
        )
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertEqual(row.performed_by, self.approver)
        self.assertIn('Typed 5000, paid 6000', row.reason)
        self.assertIn('Asked by Asker, approved by Approver.', row.reason)
        self.assertEqual(row.get_action_display(), 'Payment corrected')
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))
        # The note didn't change, so the row doesn't name it.
        self.assertEqual(set(row.before), set(row.after))
        self.assertNotIn('notes', row.before)
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment correction approved').exists())

    def test_a_reference_or_note_alone_keeps_the_receipt(self):
        receipt = self.receipts()
        self.apply(notes='Paid by the father')
        self.apply(transaction_reference='TX-2')
        self.assertEqual(self.receipts(), receipt)
        self.assertEqual(self.receipts('cancelled'), [])
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.notes, self.payment.transaction_reference), ('Paid by the father', 'TX-2'))

    def test_the_amount_date_or_account_alone_makes_a_new_receipt(self):
        for body in (
            {'amount': '6000'},
            {'payment_date': (timezone.now() - timedelta(days=2)).isoformat()},
            {'account': self.bank.id},
        ):
            with self.subTest(body):
                old = self.receipts()
                self.apply(**body)
                new = self.receipts()
                self.assertEqual(len(new), 1)
                self.assertNotEqual(new, old)
                self.assertIn(old[0], self.receipts('cancelled'))
        self.assertEqual(Invoice.objects.get(payment=self.payment, status='active').amount, Decimal('6000'))

    def test_rejecting_changes_nothing(self):
        change = self.ask(self.asker, amount='7000')
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self._ok(self.decide(self.approver, change, 'reject', reason='Bank shows 5000'))
        self.assertEqual((rejected['status'], rejected['reject_reason']), ('rejected', 'Bank shows 5000'))
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment correction rejected').exists())
        self.assertEqual(self.amount(), Decimal('5000'))
        self.assertEqual(self.decide(self.approver, change).status_code, 400)

    def test_rejecting_needs_a_reason(self):
        change = self.ask(self.asker, amount='7000')
        for body in ({}, {'reason': ''}, {'reason': '   '}):
            with self.subTest(body):
                refused = self.decide(self.approver, change, 'reject', **body)
                self.assertEqual(refused.status_code, 400, refused.data)
                self.assertIn('reason', refused.data)
                self.assertEqual(PaymentChange.objects.get(pk=change).status, 'pending')

    def test_nobody_decides_their_own_edit_not_even_the_super_admin(self):
        for user in (self.manager, self.admin):
            change = self.ask(user, amount='7000')
            row = self._ok(self.client.get(f'{LIST}{change}/'))
            self.assertEqual((row['can_decide'], row['can_cancel']), (False, True))
            for action in ('approve', 'reject'):
                with self.subTest(user=user.name, action=action):
                    refused = self.decide(user, change, action, reason='x')
                    self.assertEqual(refused.status_code, 403, refused.data)
                    self.assertIn('your own', str(refused.data))
            self.assertEqual(PaymentChange.objects.get(pk=change).status, 'pending')
            self.assertEqual(self.amount(), Decimal('5000'))
            self.assertEqual(self._ok(self.decide(user, change, 'cancel'))['status'], 'cancelled')

    def test_deciding_needs_the_approve_right(self):
        change = self.ask(self.asker, amount='7000')
        for user in (self.asker, self.editor):
            for action in ('approve', 'reject'):
                with self.subTest(user=user.name, action=action):
                    self.assertEqual(self.decide(user, change, action).status_code, 403)
        self.assertEqual(self.amount(), Decimal('5000'))

    def test_only_the_asker_withdraws_and_only_while_it_waits(self):
        change = self.ask(self.asker, notes='x')
        self.assertEqual(self.decide(self.approver, change, 'cancel').status_code, 403)
        self.assertEqual(self._ok(self.decide(self.asker, change, 'cancel'))['status'], 'cancelled')
        self.assertEqual(self.decide(self.asker, change, 'cancel').status_code, 400)
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.notes)

    # ------------------------------------------------------------ outdated

    def status(self, change):
        return PaymentChange._base_manager.get(pk=change).status

    def test_a_payment_changed_meanwhile_makes_the_edit_outdated(self):
        # The second case changes a field the edit doesn't touch.
        for changed in ({'amount': 6000}, {'notes': 'Changed'}):
            with self.subTest(changed):
                change = self.ask(self.asker, amount='7000')
                Payment.objects.filter(pk=self.payment.pk).update(**changed)
                self._refused(self.decide(self.approver, change), 'changed since')
                self.assertEqual(self.status(change), 'outdated')
                self.assertEqual(self.amount(), Decimal('6000'))
                self._refused(self.decide(self.approver, change), 'already outdated')
        # It no longer waits, so a new one can be asked.
        self.ask(self.asker, amount='7000')

    def test_a_payment_that_failed_meanwhile_makes_the_edit_outdated(self):
        change = self.ask(self.asker, notes='x')
        Payment.objects.filter(pk=self.payment.pk).update(status='failed')
        self._refused(self.decide(self.approver, change), 'changed since')
        self.assertEqual(self.status(change), 'outdated')

    def test_voiding_the_payment_makes_its_waiting_edit_outdated(self):
        rejected = self.ask(self.asker, amount='7000')
        self._ok(self.decide(self.approver, rejected, 'reject', reason='No'))
        waiting = self.ask(self.asker, amount='7000')
        self._as(self.admin)
        self._ok(self.client.post(
            self._url(self.enrollment, f'payments/{self.payment.id}/void/'), {'reason': 'Typed twice'}, format='json',
        ))
        self.assertEqual((self.status(waiting), self.status(rejected)), ('outdated', 'rejected'))
        self._refused(self.decide(self.approver, waiting), 'already outdated')

    def test_deleting_the_payment_keeps_its_edits_and_makes_the_waiting_one_outdated(self):
        approved = self.ask(self.editor, notes='Kept')
        self._ok(self.decide(self.approver, approved))
        waiting = self.ask(self.asker, amount='7000')
        self._as(self.admin)
        deleted = self.client.delete(
            self._url(self.enrollment, f'payments/{self.payment.id}/'), {'reason': 'Typed twice'}, format='json',
        )
        self.assertEqual(deleted.status_code, 204)
        self._as(self.approver)
        rows = self._ok(self.client.get(LIST, {'lead': self.enrollment.lead_id, 'enrollment': self.enrollment.id}))
        self.assertEqual(
            [(row['id'], row['status'], row['payment'], row['payment_amount']) for row in rows['results']],
            [(waiting, 'outdated', None, None), (approved, 'approved', None, None)],
        )
        self.assertEqual(rows['results'][0]['summary'], ['Amount: NPR 5,000 → NPR 7,000'])
        self._refused(self.decide(self.approver, waiting), 'already outdated')

    # ------------------------------------------------------------ all or nothing

    def test_the_amount_is_checked_again_when_approving(self):
        change = self.ask(self.asker, amount='30000')
        Payment.objects.create(
            enrollment=self.enrollment, amount=4000, payment_method='cash', status='pending',
            payment_date=timezone.now(),
        )
        self._refused(self.decide(self.approver, change), 'NPR 26,000')
        # The payment itself is as it was, so the edit still waits.
        self.assertEqual((self.amount(), self.status(change)), (Decimal('5000'), 'pending'))

    def test_two_approvers_apply_it_once(self):
        change = self.ask(self.asker, amount='7000')
        # Both loaded it while it was waiting.
        first, second = (PaymentChange.objects.get(pk=change) for _ in range(2))
        payment_edits.approve(first, actor=self.approver)
        with self.assertRaisesMessage(ValidationError, 'already approved'):
            payment_edits.approve(second, actor=self.manager)
        self.assertEqual(EnrollmentHistory.objects.filter(action='edit_payment').count(), 1)
        self.assertEqual((len(self.receipts()), len(self.receipts('cancelled'))), (1, 1))

    def test_a_failure_while_applying_changes_nothing(self):
        receipt = self.receipts()
        change = self.ask(self.asker, amount='7000')
        with patch('apps.lead.services._make_receipt', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.decide(self.approver, change)
        self.assertEqual((self.amount(), self.status(change)), (Decimal('5000'), 'pending'))
        self.assertEqual((self.receipts(), self.receipts('cancelled')), (receipt, []))
        self.assertFalse(EnrollmentHistory.objects.filter(action='edit_payment').exists())

    # ------------------------------------------------------------ who sees what

    def test_without_the_approve_right_others_waiting_edits_are_hidden(self):
        waiting = self.ask(self.asker, amount='7000')
        self._as(self.editor)
        self.assertEqual(self.client.get(LIST).data['results'], [])
        self.assertEqual(self.client.get(f'{LIST}{waiting}/').status_code, 404)
        self._as(self.asker)
        self.assertEqual([row['id'] for row in self.client.get(LIST).data['results']], [waiting])
        # Once approved it is part of the payment's record, for everyone who sees payments.
        self._ok(self.decide(self.approver, waiting))
        self._as(self.editor)
        self.assertEqual([row['id'] for row in self.client.get(LIST).data['results']], [waiting])

    def test_the_approve_right_alone_opens_the_inbox(self):
        change = self.ask(self.asker, amount='7000')
        self._as(self._person('Only', APPROVE))
        self.assertEqual([row['id'] for row in self._ok(self.client.get(LIST))['results']], [change])

    def test_an_edit_from_another_workspace_is_not_found(self):
        change = self.ask(self.asker, amount='7000')
        other = Workspace.objects.exclude(pk=default_workspace_id()).first()
        self.approver.workspaces.add(other)
        # Signed in for real: the request picks its workspace (X-Workspace).
        self.client.force_authenticate(None)
        self.client.credentials(
            HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.approver)}', HTTP_X_WORKSPACE=other.slug,
        )
        self.assertEqual(self.client.get(LIST).data['results'], [])
        self.assertEqual(self.client.get(f'{LIST}{change}/').status_code, 404)
        for action in ('approve', 'reject'):
            self.assertEqual(self.client.post(f'{LIST}{change}/{action}/').status_code, 404)
        self.assertEqual(PaymentChange._base_manager.get(pk=change).status, 'pending')

    def test_the_payments_list_carries_the_note_for_the_dialog(self):
        Payment.objects.filter(pk=self.payment.pk).update(notes='Paid by his father')
        row = self._ok(self.client.get('/api/payments/'))['results'][0]
        self.assertEqual(row['notes'], 'Paid by his father')

    # ------------------------------------------------------------ on the payment row (US-5)

    def on_the_row(self, user):
        """The payment as `user` gets it: the same from the lead page and the Payments page."""
        self._as(user)
        rows = [
            self._ok(self.client.get(url))['results'][0]
            for url in (self._url(self.enrollment, 'payments/'), '/api/payments/')
        ]
        for field in ('latest_correction', 'my_rejected_change'):
            self.assertEqual(rows[0][field], rows[1][field])
        return rows[0]

    def test_us5_a_payment_carries_its_latest_approved_correction(self):
        self.assertIsNone(self.on_the_row(self.editor)['latest_correction'])
        self.apply(amount='6000', reason='First')
        self.apply(amount='7000', reason='Second')
        self._ok(self.decide(self.approver, self.ask(self.asker, amount='8000'), 'reject', reason='No'))
        self.ask(self.asker, amount='9000')
        latest = self.on_the_row(self.editor)['latest_correction']
        self.assertEqual(latest['summary'], ['Amount: NPR 6,000 → NPR 7,000'])
        self.assertEqual(
            (latest['reason'], latest['requested_by_name'], latest['decided_by_name']),
            ('Second', 'Editor', 'Approver'),
        )

    def test_us5_only_the_asker_gets_their_rejected_request_on_the_payment(self):
        self.assertIsNone(self.on_the_row(self.asker)['my_rejected_change'])
        change = self.ask(self.asker, amount='7000')
        self._ok(self.decide(self.approver, change, 'reject', reason='Bank shows 5000'))
        mine = self.on_the_row(self.asker)['my_rejected_change']
        self.assertEqual(
            (mine['id'], mine['reject_reason'], mine['decided_by_name']), (change, 'Bank shows 5000', 'Approver'),
        )
        for user in (self.editor, self.approver, self.admin):
            with self.subTest(user.name):
                self.assertIsNone(self.on_the_row(user)['my_rejected_change'])
        # Someone else's correction doesn't hide it; asking again does.
        self.apply(notes='x')
        self.assertEqual(self.on_the_row(self.asker)['my_rejected_change']['id'], change)
        self.ask(self.asker, amount='7000')
        self.assertIsNone(self.on_the_row(self.asker)['my_rejected_change'])

    def test_the_inbox_and_the_payments_list_run_a_fixed_number_of_queries(self):
        def waiting_edit():
            payment = Payment.objects.create(
                enrollment=self.enrollment, amount=100, payment_method='cash', status='pending',
                payment_date=timezone.now(),
            )
            self._ok(self.decide(self.approver, self.ask(self.asker, payment, notes='w')))
            self._ok(self.decide(self.approver, self.ask(self.asker, payment, notes='y'), 'reject', reason='No'))
            self.ask(self.asker, payment, notes='x')

        urls = (LIST, '/api/payments/', self._url(self.enrollment, 'payments/'))
        waiting_edit()
        queries = {}
        self._as(self.approver)
        for url in urls:
            self._ok(self.client.get(url))  # warms the caches
            with CaptureQueriesContext(connection) as seen:
                self._ok(self.client.get(url))
            queries[url] = len(seen)
        for _ in range(4):
            waiting_edit()
        self._as(self.approver)
        for url in urls:
            with self.subTest(url), self.assertNumQueries(queries[url]):
                self.assertGreaterEqual(len(self._ok(self.client.get(url))['results']), 5)
