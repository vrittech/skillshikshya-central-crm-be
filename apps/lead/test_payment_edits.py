"""Payment corrections: one person asks, a different person with the approve right decides."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.account.models import User
from apps.course.models import Course
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead import services
from apps.lead.hard_delete import delete_payment
from apps.lead.models import Enrollment, EnrollmentHistory, Lead, Notification, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id, use_workspace
from apps.workspace.models import Workspace

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')


class PaymentCorrectionTests(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, 'lead.change_payment')
        self.approver = self._person('Approver', *SEE, 'lead.approve_paymentchangerequest')
        self.viewer = self._person('Viewer', *SEE)

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pe.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def request_correction(self, expect=202, payment=None, **body):
        payment = payment or self.payment
        response = self.client.post(
            self._url(self.enrollment, f'payments/{payment.id}/request-change/'), body, format='json',
        )
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def decide(self, change_id, action='approve', body=None):
        return self.client.post(f'/api/payment-changes/{change_id}/{action}/', body or {}, format='json')

    def receipts(self, status='active', payment=None):
        payment = payment or self.payment
        return list(Invoice.objects.filter(payment=payment, status=status).values_list('invoice_number', flat=True))

    def test_request_waits_for_a_different_approver_and_then_applies(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        self._as(self.asker)
        with self.captureOnCommitCallbacks(execute=True):
            data = self.request_correction(
                amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                transaction_reference='TX-1', reason='Typed 5000, paid 6000',
            )
        self.assertFalse(data['applied'])
        self.assertEqual(data['change']['status'], 'pending')
        self.assertEqual((data['change']['can_decide'], data['change']['can_cancel']), (False, True))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        summary = data['payment']['pending_change']['summary']
        self.assertEqual(summary[0], 'Amount: NPR 5,000 → NPR 6,000')
        self.assertIn('Account: Cash → Nabil Bank', summary)
        self.assertIn('Reference: – → TX-1', summary)
        self.assertEqual(len(summary), 4)
        # One request at a time.
        self.assertIn('already waiting', str(self.request_correction(400, amount='7000', reason='Again')))
        self.assertTrue(Notification.objects.filter(recipient=self.approver, title='Payment correction to approve').exists())
        self.assertFalse(Notification.objects.filter(recipient=self.asker).exists())

        # Only the approver sees the inbox, and the requester cannot deciding their own request.
        self._as(self.approver)
        listed = self.client.get('/api/payment-changes/', {'status': 'pending', 'lead': self.enrollment.lead_id})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual([row['id'] for row in listed.data['results']], [data['change']['id']])
        self.assertTrue(listed.data['results'][0]['can_decide'])
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.client.post(f"/api/payment-changes/{data['change']['id']}/approve/")
        self.assertEqual((approved.status_code, approved.data['status']), (200, 'approved'))

        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.account, self.payment.transaction_reference),
            (Decimal('6000'), self.bank, 'TX-1'),
        )
        self.assertEqual(self.payment.payment_date, when)
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='correct_payment')
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))
        self.assertIn('Asked by Asker', row.reason)
        self.assertIn('Approved by Approver', row.reason)
        self.assertEqual(row.performed_by, self.approver)
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment correction approved').exists())

    def test_nothing_changed_and_a_missing_reason_are_refused(self):
        self._as(self.asker)
        nothing = self.request_correction(400, amount='5000', reason='No change')
        self.assertIn('Nothing changed', str(nothing))
        missing = self.request_correction(400, amount='6000', reason=' ')
        self.assertIn('reason', missing)

    def test_global_payment_list_includes_notes_for_correction_prefill(self):
        Payment.objects.filter(pk=self.payment.pk).update(notes='Paid by the father')
        self._as(self.viewer)
        listed = self.client.get('/api/payments/', {'page_size': 100}).data['results']
        row = next(item for item in listed if item['id'] == self.payment.id)
        self.assertEqual(row['notes'], 'Paid by the father')

    def test_the_correction_can_use_the_payments_own_amount_and_refuses_more(self):
        self._as(self.asker)
        # Fee 30000, 5000 paid by this payment: it can be corrected to 30000.
        accepted = self.request_correction(amount='30000', reason='Paid in full')
        self.assertEqual(accepted['change']['status'], 'pending')
        self.assertEqual(accepted['change']['after']['amount'], '30000.00')
        # A second request can wait only after the first is dealt with; try the
        # upper bound on a fresh payment instead.
        PaymentChange._base_manager.filter(pk=accepted['change']['id']).update(status='outdated')
        too_much = self.request_correction(400, amount='30001', reason='Too much')
        self.assertIn('more than what is left', str(too_much['amount']))

    def test_reject_requires_a_reason_and_the_payment_stays(self):
        self._as(self.asker)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        self._as(self.approver)
        missing = self.decide(data['change']['id'], 'reject', {})
        self.assertEqual(missing.status_code, 400)
        self.assertIn('reason', missing.data)
        rejected = self.decide(data['change']['id'], 'reject', {'reason': 'Bank shows 5000'})
        self.assertEqual((rejected.status_code, rejected.data['status']), (200, 'rejected'))
        self.assertEqual(rejected.data['reject_reason'], 'Bank shows 5000')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertFalse(EnrollmentHistory.objects.filter(enrollment=self.enrollment, action='correct_payment').exists())
        self._as(self.asker)
        payment_data = self.client.get(self._url(self.enrollment, f'payments/{self.payment.id}/')).data
        self.assertEqual(payment_data['latest_rejection']['reject_reason'], 'Bank shows 5000')

    def test_only_the_requester_can_withdraw_and_can_ask_again(self):
        self._as(self.asker)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        self._as(self.approver)
        self.assertEqual(self.decide(data['change']['id'], 'cancel').status_code, 403)
        self._as(self.asker)
        withdrawn = self.decide(data['change']['id'], 'withdraw')
        self.assertEqual(withdrawn.status_code, 200)
        self.assertEqual(withdrawn.data['status'], 'cancelled')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        again = self.request_correction(amount='7000', reason='Again')
        self.assertEqual(again['change']['status'], 'pending')

    def test_self_approval_and_rejection_are_refused_for_a_rights_holder(self):
        both = self._person('Both', *SEE, 'lead.change_payment', 'lead.approve_paymentchangerequest')
        self._as(both)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        self.assertEqual(self.decide(data['change']['id'], 'approve').status_code, 403)
        self.assertEqual(
            self.decide(data['change']['id'], 'reject', {'reason': 'Mine'}).status_code, 403,
        )
        self.assertEqual(PaymentChange._base_manager.get(pk=data['change']['id']).status, 'pending')

    def test_a_super_admin_cannot_approve_their_own_request(self):
        self._as(self.admin)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        self.assertEqual(self.decide(data['change']['id'], 'approve').status_code, 403)
        self.assertEqual(PaymentChange._base_manager.get(pk=data['change']['id']).status, 'pending')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_requesting_needs_change_payment_and_the_inbox_needs_approve(self):
        self._as(self.viewer)
        self.request_correction(403, notes='x', reason='x')
        self._as(self.asker)
        self.request_correction(amount='6000', reason='Wrong amount')
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)
        self._as(self.approver)
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 200)

    def test_a_payment_changed_after_the_request_makes_it_outdated(self):
        self._as(self.asker)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        Payment.objects.filter(pk=self.payment.pk).update(notes='Changed by someone else')
        self._as(self.approver)
        response = self.decide(data['change']['id'], 'approve')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['status'], 'outdated')
        self.assertEqual(response.data['detail'], 'The payment changed after this request was made.')
        self.assertEqual(response.data['change']['reject_reason'], 'The payment changed after this request was made.')
        self.assertEqual(PaymentChange._base_manager.get(pk=data['change']['id']).status, 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_voiding_a_payment_marks_its_waiting_request_outdated(self):
        self._as(self.asker)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        services.void_payment(self.payment, reason='Wrong entry', user=self.approver)
        change = PaymentChange._base_manager.get(pk=data['change']['id'])
        self.assertEqual(change.status, 'outdated')
        self.assertIn('voided', change.reject_reason)

    def test_deleting_a_payment_keeps_the_request_as_outdated(self):
        self._as(self.asker)
        data = self.request_correction(amount='6000', reason='Wrong amount')
        delete_payment(self.payment, reason='Wrong entry', user=self.approver)
        change = PaymentChange._base_manager.get(pk=data['change']['id'])
        self.assertEqual(change.status, 'outdated')
        self.assertIsNone(change.payment_id)
        self.assertFalse(Payment._base_manager.filter(pk=self.payment.pk).exists())

    def test_the_amount_left_is_checked_again_at_approval(self):
        self._as(self.asker)
        data = self.request_correction(amount='30000', reason='Paid in full')
        Payment.objects.create(
            enrollment=self.enrollment, amount='25000', payment_date=timezone.now(), status='pending',
            payment_method='cash', received_by=self.admin,
        )
        self._as(self.approver)
        response = self.decide(data['change']['id'], 'approve')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['status'], 'outdated')
        self.assertIn('more than what is left to pay', response.data['detail'])
        self.assertEqual(PaymentChange._base_manager.get(pk=data['change']['id']).status, 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

    def test_reference_and_note_changes_keep_the_receipt(self):
        receipt = self.receipts()
        self._as(self.asker)
        first = self.request_correction(transaction_reference='TX-9', reason='Reference')
        self._as(self.approver)
        self.assertEqual(self.decide(first['change']['id'], 'approve').status_code, 200)
        self.assertEqual(self.receipts(), receipt)
        self._as(self.asker)
        second = self.request_correction(notes='Paid by the father', reason='Note')
        self._as(self.approver)
        self.assertEqual(self.decide(second['change']['id'], 'approve').status_code, 200)
        self.assertEqual(self.receipts(), receipt)
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.transaction_reference, self.payment.notes),
            ('TX-9', 'Paid by the father'),
        )

    def test_a_voided_payment_cannot_be_corrected(self):
        services.void_payment(self.payment, reason='Wrong entry', user=self.approver)
        self._as(self.asker)
        refused = self.request_correction(400, notes='x', reason='x')
        self.assertIn('voided payment', str(refused))

    def test_the_inbox_does_not_show_or_decide_another_workspaces_request(self):
        other = Workspace.objects.create(slug='other', name='Other')
        with use_workspace(other.id):
            course = Course.objects.create(name='Other course', full_amount='20000')
            lead = Lead.objects.create(full_name='Other Student', phone='9800001111')
            enrollment = Enrollment.objects.create(
                lead=lead, course=course, enrollment_date=self.today,
                listed_fee='20000', agreed_amount='20000',
            )
            payment = Payment.objects.create(
                enrollment=enrollment, amount='5000', payment_date=timezone.now(),
                payment_method='cash', status='successful', received_by=self.admin,
            )
        # A request made for a payment in the other workspace.
        change = PaymentChange._base_manager.create(
            payment=payment, before={'amount': '5000.00'}, after={'amount': '6000.00'},
            reason='Wrong amount', requested_by=self.asker, workspace=other,
        )

        # The approver is in their own workspace: the request is not theirs to
        # see or decide, and it is a 404 rather than a 403.
        self._as(self.approver)
        listed = self.client.get('/api/payment-changes/', {'lead': lead.id})
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data['count'], 0)
        self.assertEqual(self.client.get(f'/api/payment-changes/{change.id}/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/payment-changes/{change.id}/approve/').status_code, 404)
        self.assertEqual(PaymentChange._base_manager.get(pk=change.id).status, 'pending')

    def test_the_inbox_query_count_does_not_grow_with_requests(self):
        self._as(self.asker)
        self.request_correction(amount='6000', reason='One')
        self._as(self.approver)
        self.client.get('/api/payment-changes/')  # warm the permission cache
        with self.assertNumQueries(2):
            first = self.client.get('/api/payment-changes/', {'page_size': 50})
        self.assertEqual(first.status_code, 200, first.data)

        for number in range(4):
            payment = Payment.objects.create(
                enrollment=self.enrollment, amount='1000', payment_date=timezone.now(),
                payment_method='cash', status='pending',
            )
            PaymentChange._base_manager.create(
                payment=payment, before={'amount': '1000.00'}, after={'amount': '1200.00'},
                reason=f'More {number}', requested_by=self.asker, workspace_id=default_workspace_id(),
            )
        with self.assertNumQueries(2):
            more = self.client.get('/api/payment-changes/', {'page_size': 50})
        self.assertEqual(more.status_code, 200, more.data)
        self.assertEqual(more.data['count'], 5)
