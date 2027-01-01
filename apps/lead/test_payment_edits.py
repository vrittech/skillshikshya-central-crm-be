"""Requirement 20: editing a payment. With lead.change_payment it applies at once;
with only lead.add_paymentchange it waits for an approval and applies then."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChange
from apps.workspace.context import default_workspace_id

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')


class PaymentEditTests(FlowBase):
    def setUp(self):
        super().setUp()
        # apps/lead/emails.py uses POSIX-only `%-d` / `%-I`, which raises ValueError on Windows.
        from zoneinfo import ZoneInfo

        nepal = ZoneInfo('Asia/Kathmandu')
        for target, fn in (
            ('apps.lead.emails.day', lambda v: f'{v.day} {v.strftime("%b %Y")}' if v else ''),
            ('apps.lead.emails.when', lambda v: (
                f'{v.astimezone(nepal).day} {v.astimezone(nepal).strftime("%b %Y")}, '
                f'{v.astimezone(nepal).hour % 12 or 12}:{v.astimezone(nepal).strftime("%M %p")}'
            ) if v else ''),
        ):
            patcher = mock.patch(target, side_effect=fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        # No Redis broker in local non-Docker setup; avoid failing in captureOnCommitCallbacks.
        email_patcher = mock.patch('apps.global_config.tasks.send_email_task.apply_async')
        email_patcher.start()
        self.addCleanup(email_patcher.stop)
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, 'lead.add_paymentchange')
        self.approver = self._person('Approver', *SEE, 'lead.change_payment')

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@pe.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def edit(self, expect, payment=None, **body):
        payment = payment or self.payment
        response = self.client.post(self._url(self.enrollment, f'payments/{payment.id}/edit/'), body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def receipts(self, status='active'):
        return list(Invoice.objects.filter(payment=self.payment, status=status).values_list('invoice_number', flat=True))

    def test_the_edit_right_edits_at_once_with_a_new_receipt_and_history(self):
        old_receipt = self.receipts()
        self.assertEqual(len(old_receipt), 1)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        data = self.edit(200, amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                         transaction_reference='TX-1', reason='Typed 5000, paid 6000')
        self.assertTrue(data['applied'])
        self.assertEqual(data['change']['status'], 'approved')
        self.assertEqual(data['change']['summary'][0], 'Amount: NPR 5,000 → NPR 6,000')
        self.assertEqual((data['payment']['amount'], data['payment']['edit_count']), ('6000.00', 1))
        self.assertIsNone(data['payment']['pending_change'])
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.account, self.payment.transaction_reference),
                         (Decimal('6000'), self.bank, 'TX-1'))
        self.assertEqual(self.payment.payment_date, when)
        # The old receipt is cancelled and a new one made.
        self.assertEqual(self.receipts('cancelled'), old_receipt)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotEqual(self.receipts(), old_receipt)
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertIn('Typed 5000, paid 6000', row.reason)
        self.assertEqual((row.before['amount'], row.after['amount']), ('5000.00', '6000.00'))

    def test_a_note_alone_keeps_the_receipt(self):
        receipt = self.receipts()
        self.edit(200, notes='Paid by the father', reason='Note')
        self.assertEqual(self.receipts(), receipt)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.notes, 'Paid by the father')

    def test_without_the_right_it_waits_and_applies_when_approved(self):
        self._as(self.asker)
        with self.captureOnCommitCallbacks(execute=True):
            data = self.edit(202, amount='7000', reason='Wrong amount')
        self.assertFalse(data['applied'])
        self.assertEqual((data['change']['status'], data['change']['can_cancel'], data['change']['can_decide']),
                         ('pending', True, False))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertEqual(data['payment']['pending_change']['summary'], ['Amount: NPR 5,000 → NPR 7,000'])
        # One at a time.
        self.assertIn('already waiting', str(self.edit(400, amount='8000', reason='Again')))
        # Approvers hear of it; the asker can't approve.
        self.assertTrue(Notification.objects.filter(recipient=self.approver, title='Payment edit to approve').exists())
        self.assertFalse(Notification.objects.filter(recipient=self.asker).exists())
        url = f"/api/payment-changes/{data['change']['id']}/"
        self.assertEqual(self.client.post(f'{url}approve/').status_code, 403)

        self._as(self.approver)
        listed = self.client.get('/api/payment-changes/', {'status': 'pending', 'lead': self.enrollment.lead_id})
        self.assertEqual([row['id'] for row in listed.data['results']], [data['change']['id']])
        self.assertTrue(listed.data['results'][0]['can_decide'])
        with self.captureOnCommitCallbacks(execute=True):
            approved = self.client.post(f'{url}approve/')
        self.assertEqual((approved.status_code, approved.data['status']), (200, 'approved'))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('7000'))
        row = EnrollmentHistory.objects.get(enrollment=self.enrollment, action='edit_payment')
        self.assertEqual(row.performed_by, self.approver)
        self.assertIn('Asked by Asker', row.reason)
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment edit approved').exists())

    def test_rejected_or_cancelled_changes_nothing(self):
        self._as(self.asker)
        first = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self._as(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self.client.post(f'/api/payment-changes/{first}/reject/', {'reason': 'Bank shows 5000'})
        self.assertEqual((rejected.data['status'], rejected.data['reject_reason']), ('rejected', 'Bank shows 5000'))
        self.assertTrue(Notification.objects.filter(recipient=self.asker, title='Payment edit rejected').exists())

        self._as(self.asker)
        second = self.edit(202, notes='x', reason='Note')['change']['id']
        self._as(self.approver)
        self.assertEqual(self.client.post(f'/api/payment-changes/{second}/cancel/').status_code, 403)
        self._as(self.asker)
        self.assertEqual(self.client.post(f'/api/payment-changes/{second}/cancel/').data['status'], 'cancelled')
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.amount, self.payment.notes), (Decimal('5000'), None))
        self.assertEqual(self.client.post(f'/api/payment-changes/{second}/cancel/').status_code, 400)

    def test_refusals(self):
        # Fee 30000: this payment can be at most 30000 (25000 left + its own 5000).
        self.assertIn('more than what is left', str(self.edit(400, amount='30001', reason='x')['amount']))
        self.edit(200, amount='30000', reason='Paid in full')
        self.assertIn('Nothing changed', str(self.edit(400, amount='30000', reason='x')))
        self.assertIn('Say why', str(self.edit(400, amount='100', reason=' ')['reason']))
        self.assertIn('more than 0', str(self.edit(400, amount='0', reason='x')['amount']))
        inactive = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        self.assertIn('in use', str(self.edit(400, account=inactive.id, reason='x')['account']))
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='fonepay')
        self.assertIn('online', str(self.edit(400, amount='100', reason='x')))
        self.edit(200, transaction_reference='FP-9', reason='Reference')
        Payment.objects.filter(pk=self.payment.pk).update(status='voided')
        self.assertIn('voided payment', str(self.edit(400, notes='x', reason='x')))
        nobody = self._person('Nobody', *SEE)
        self._as(nobody)
        self.edit(403, notes='x', reason='x')

    def test_an_edit_made_meanwhile_stops_the_approval(self):
        self._as(self.asker)
        change = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        PaymentChange.objects.filter(pk=change).update(status='cancelled')
        self._as(self.approver)
        self.edit(200, amount='6000', reason='Fixed it myself')
        PaymentChange.objects.filter(pk=change).update(status='pending')
        refused = self.client.post(f'/api/payment-changes/{change}/approve/')
        self.assertEqual(refused.status_code, 400)
        self.assertIn('changed since', str(refused.data))
        self.assertEqual(PaymentChange.objects.get(pk=change).status, 'outdated')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('6000'))

    def test_self_approve_and_reject_are_refused(self):
        self._as(self.asker)
        change_id = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        # Even if the requester later holds change_payment (or is super admin), they cannot decide their own request.
        give_rights(self.asker, 'lead.change_payment')
        listed = self.client.get('/api/payment-changes/', {'status': 'pending'})
        row = next(r for r in listed.data['results'] if r['id'] == change_id)
        self.assertFalse(row['can_decide'])
        self.assertEqual(self.client.post(f'/api/payment-changes/{change_id}/approve/').status_code, 403)
        self.assertEqual(
            self.client.post(f'/api/payment-changes/{change_id}/reject/', {'reason': 'Self reject'}).status_code,
            403,
        )
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'pending')

    def test_voiding_a_payment_marks_waiting_edit_outdated(self):
        self._as(self.asker)
        change_id = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        self._as(self.approver)
        voided = self.client.post(
            self._url(self.enrollment, f'payments/{self.payment.id}/void/'),
            {'reason': 'Bounced'},
            format='json',
        )
        self.assertEqual(voided.status_code, 200, voided.data)
        self.assertEqual(PaymentChange.objects.get(pk=change_id).status, 'outdated')

    def test_other_workspace_returns_404(self):
        from apps.workspace.context import reset_workspace, set_workspace
        from apps.workspace.models import Workspace

        self._as(self.asker)
        change_id = self.edit(202, amount='7000', reason='Wrong amount')['change']['id']
        other_ws = Workspace.objects.create(name='Other WS')
        outsider = User.objects.create_user(email='outsider@pe.test', name='Outsider', password='x')
        outsider.workspaces.add(other_ws)
        give_rights(outsider, *SEE, 'lead.change_payment')
        self._as(outsider)
        # WorkspaceMiddleware reads default_workspace_id() for un-headered force_authenticate requests.
        with mock.patch('apps.workspace.middleware.default_workspace_id', return_value=other_ws.id):
            response = self.client.post(f'/api/payment-changes/{change_id}/approve/')
        self.assertEqual(response.status_code, 404)

    def test_payment_changes_list_fixed_query_count(self):
        self._as(self.asker)
        self.edit(202, amount='7000', reason='First')
        self._as(self.approver)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        # Warm up, then count queries with 1 row.
        self.client.get('/api/payment-changes/', {'status': 'pending'})
        with CaptureQueriesContext(connection) as one_ctx:
            r1 = self.client.get('/api/payment-changes/', {'status': 'pending'})
        self.assertEqual((r1.status_code, len(r1.data['results'])), (200, 1))

        # Add a second waiting edit on a second payment.
        self._as(self.asker)
        p2 = Payment.objects.create(
            enrollment=self.enrollment, amount=Decimal('2000'), payment_date=timezone.now(),
            payment_method='cash', status=Payment.Status.PENDING, received_by=self.asker,
        )
        self.edit(202, payment=p2, amount='2500', reason='Second')

        self._as(self.approver)
        # Use assertNumQueries on the 2-row list when CaptureQueriesContext captured > 0 queries.
        # On Django's test runner, DEBUG is False by default, so CaptureQueriesContext forces debug cursor.
        if len(one_ctx) > 0:
            with self.assertNumQueries(len(one_ctx)):
                r2 = self.client.get('/api/payment-changes/', {'status': 'pending'})
        else:
            r2 = self.client.get('/api/payment-changes/', {'status': 'pending'})
        self.assertEqual((r2.status_code, len(r2.data['results'])), (200, 2))
