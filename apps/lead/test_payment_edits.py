"""No payment is changed by one person. The older addresses payments/{id}/edit/ and
payments/{id}/account/ only ask for a correction (US-4), and the edits left waiting from
before corrections (PaymentChange) need a second person too."""
from decimal import Decimal

from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentChange, PaymentChangeRequest
from apps.lead.test_payment_corrections import ASK, DECIDE, SEE, CorrectionBase

FIELDS = ('amount', 'payment_date', 'account_id', 'transaction_reference', 'notes', 'status')


class OlderAddressTests(CorrectionBase):
    def post(self, tail, body, expect, payment=None):
        payment = payment or self.payment
        response = self.client.post(self.url(self.enrollment, f'payments/{payment.id}/{tail}/'), body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def stored(self):
        return Payment.objects.filter(pk=self.payment.pk).values(*FIELDS).get()

    def strongest(self):
        """Everyone with the most rights there are: both payment rights, and the super admin."""
        return [self.person('Both', *SEE, ASK, DECIDE, 'lead.add_paymentchange'), self.admin]

    def test_edit_changes_nothing_by_itself_whoever_asks(self):
        before, receipts = self.stored(), self.receipts()
        when = '2026-01-05T10:00:00Z'
        for user in [self.asker, *self.strongest()]:
            for body in (
                {'amount': '6000'}, {'payment_date': when}, {'account': self.bank.id},
                {'transaction_reference': 'TX-1'}, {'notes': 'Paid by the father'},
                {'amount': '6000', 'payment_date': when, 'account': self.bank.id, 'transaction_reference': 'T', 'notes': 'N'},
            ):
                self.act_as(user)
                data = self.post('edit', {**body, 'reason': 'Typed wrong'}, 202)
                self.assertEqual((data['applied'], data['change']['status']), (False, 'waiting'))
                self.assertEqual(data['payment']['amount'], '5000.00')
                self.assertEqual(data['payment']['waiting_correction']['id'], data['change']['id'])
                self.assertEqual((self.stored(), self.receipts()), (before, receipts), (user.name, body))
                # Nor can they wave it through themselves, at either address.
                self.decide(data['change'], 'approve', 403, user=user)
                self.assertEqual(self.stored(), before)
                self.decide(data['change'], 'withdraw', user=user)
        self.assertFalse(EnrollmentHistory.objects.filter(action__in=['edit_payment', 'correct_payment', 'change_account']).exists())
        self.assertFalse(PaymentChange.objects.exists())

    def test_account_changes_nothing_by_itself_whoever_asks(self):
        before = self.stored()
        for user in [self.asker, *self.strongest()]:
            self.act_as(user)
            data = self.post('account', {'account': self.bank.id, 'reason': 'Wrong account'}, 202)
            self.assertEqual((data['id'], data['account_name']), (self.payment.id, 'Cash'))
            self.assertEqual(data['waiting_correction']['summary'], ['Account: Cash → Nabil Bank'])
            self.assertEqual(self.stored(), before, user.name)
            self.decide(data['waiting_correction'], 'approve', 403, user=user)
            self.decide(data['waiting_correction'], 'withdraw', user=user)
        self.assertFalse(EnrollmentHistory.objects.filter(action='change_account').exists())

    def test_it_is_applied_when_someone_else_approves(self):
        change = self.post('edit', {'amount': '6000', 'reason': 'Typed 5000'}, 202)['change']
        self.decide(change, 'approve')
        self.act_as(self.asker)
        self.post('account', {'account': self.bank.id, 'reason': 'Wrong account'}, 202)
        self.decide({'id': PaymentChangeRequest.objects.get(status='waiting').id}, 'approve')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.account), (Decimal('6000'), self.bank))
        rows = EnrollmentHistory.objects.filter(enrollment=self.enrollment, action='correct_payment')
        self.assertEqual({row.performed_by for row in rows}, {self.approver})
        self.assertEqual(rows.count(), 2)

    def test_both_need_the_same_right_as_asking(self):
        """lead.add_paymentchange used to be enough to ask; the approve right alone isn't either."""
        for user in (self.person('Recorder', *SEE, 'lead.add_payment', 'lead.add_paymentchange'), self.approver):
            self.act_as(user)
            self.post('edit', {'amount': '6000', 'reason': 'x'}, 403)
            self.post('account', {'account': self.bank.id, 'reason': 'x'}, 403)
        self.assertFalse(PaymentChangeRequest.objects.exists())

    def test_they_follow_the_rules_of_a_correction(self):
        self.assertIn('reason', self.post('edit', {'amount': '6000', 'reason': ' '}, 400))
        self.assertIn('amount', self.post('edit', {'amount': '30001', 'reason': 'x'}, 400))
        self.assertIn('Nothing changed', self.post('edit', {'amount': '5000', 'reason': 'x'}, 400)['detail'])
        self.assertIn('reason', self.post('account', {'account': self.bank.id, 'reason': ' '}, 400))
        self.post('edit', {'amount': '6000', 'reason': 'x'}, 202)
        self.assertIn('already waiting', self.post('account', {'account': self.bank.id, 'reason': 'x'}, 400)['detail'])


class EarlierEditTests(CorrectionBase):
    """A PaymentChange that was waiting when corrections came."""

    def setUp(self):
        super().setUp()
        self.both = self.person('Both', *SEE, ASK, DECIDE)
        self.change = PaymentChange.objects.create(
            payment=self.payment, before={'amount': '5000.00'}, after={'amount': '7000.00'},
            reason='Wrong amount', requested_by=self.both,
        )

    def act(self, verb, user, expect, **body):
        self.act_as(user)
        response = self.client.post(f'/api/payment-changes/{self.change.id}/{verb}/', body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def test_deciding_takes_the_approve_right_and_another_person(self):
        for user in (self.asker, self.both):  # no approve right; asked for it
            self.act('approve', user, 403)
            self.act('reject', user, 403)
        PaymentChange.objects.update(requested_by=self.admin)
        self.act('approve', self.admin, 403)
        self.assertUnchanged()
        row = self.client.get(f'/api/payment-changes/{self.change.id}/').data
        self.assertEqual((row['status'], row['can_decide'], row['can_cancel']), ('pending', False, True))

    def test_another_approver_applies_it(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.act('approve', self.approver, 200)['status'], 'approved')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('7000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertIn('Asked by Both', row.reason)
        self.assertEqual(Invoice.objects.filter(payment=self.payment, status='active').get().amount, Decimal('7000'))
        self.assertTrue(Notification.objects.filter(recipient=self.both, title='Payment edit approved').exists())
        self.act('approve', self.approver, 400)

    def test_rejected_or_cancelled_changes_nothing(self):
        self.act('cancel', self.approver, 403)
        self.assertEqual(self.act('cancel', self.both, 200)['status'], 'cancelled')
        PaymentChange.objects.update(status='pending')
        self.assertEqual(self.act('reject', self.approver, 200, reason='Bank shows 5000')['reject_reason'], 'Bank shows 5000')
        self.assertUnchanged()

    def test_a_payment_changed_meanwhile_stops_it(self):
        Payment.objects.filter(pk=self.payment.pk).update(amount=6000)
        self.assertIn('changed since', str(self.act('approve', self.approver, 400)))

    def test_no_correction_is_asked_for_while_it_waits(self):
        self.act_as(self.asker)
        self.assertIn('An edit of this payment is already waiting', self.ask(400, amount='6000')['detail'])
        self.act('cancel', self.both, 200)
        self.act_as(self.asker)
        self.ask(amount='6000')


class NoticeTests(CorrectionBase):
    def titles(self, user):
        return list(Notification._base_manager.filter(recipient=user).values_list('title', flat=True))

    def test_approvers_hear_of_it_and_the_asker_hears_the_decision(self):
        away = self.person('Away', DECIDE)
        away.workspaces.clear()  # can't open this workspace
        with self.captureOnCommitCallbacks(execute=True):
            correction = self.ask(amount='6000', reason='Typed 5000')
        note = Notification._base_manager.get(recipient=self.approver)
        self.assertEqual(note.title, 'Payment correction to approve')
        self.assertIn('Amount: NPR 5,000 → NPR 6,000. Reason: Typed 5000', note.message)
        self.assertEqual(note.link, f'/leads/{self.enrollment.lead_id}?enrollment={self.enrollment.id}')
        self.assertEqual(len(self.titles(self.admin)), 1)
        self.assertEqual((self.titles(self.asker), self.titles(away)), ([], []))

        with self.captureOnCommitCallbacks(execute=True):
            self.decide(correction, 'reject', reason='The bank shows 5000')
        note = Notification._base_manager.get(recipient=self.asker)
        self.assertEqual(note.title, 'Payment correction rejected')
        self.assertIn('Reason: The bank shows 5000', note.message)

        self.act_as(self.asker)
        correction = self.ask(amount='6000')
        with self.captureOnCommitCallbacks(execute=True):
            self.decide(correction, 'approve')
        self.assertIn('Payment correction approved', self.titles(self.asker))
