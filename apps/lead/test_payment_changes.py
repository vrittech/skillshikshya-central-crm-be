"""Payment corrections (request -> another person approves or rejects).

The request applies only after approval, in one transaction, with a history row
and a new receipt when the amount or date changed. Also checks the pending
total of an enrollment (US-6) and that lists stay a fixed number of queries.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.invoices.models import Invoice
from apps.lead.models import (
    Enrollment, EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChangeRequest,
)
from apps.workspace.context import default_workspace_id
from apps.workspace.models import Workspace

SEE = ('lead.view_lead', 'lead.view_enrollment', 'lead.view_payment')


class PaymentChangeBase(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 5000 paid (successful, with a receipt) at confirm.
        self.enrollment = self._student(self._batch('Python B1'), paid='5000')
        self.payment = self.enrollment.payments.get()
        self.bank = PaymentAccount.objects.create(name='Nabil Bank')
        self.asker = self._person('Asker', *SEE, 'lead.change_payment')
        self.approver = self._person('Approver', *SEE, 'lead.approve_paymentchangerequest')
        self.serial = 0

    def _person(self, name, *rights):
        user = User.objects.create_user(
            email=f'{name.lower()}-{User.objects.count()}@pc.test', name=name, password='x',
        )
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def _sign_in(self, user, workspace='b2c'):
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = workspace

    def _url(self, enrollment, tail=''):
        return f'/api/leads/{enrollment.lead_id}/enrollments/{enrollment.id}/{tail}'

    def _fresh_paid(self, paid='5000'):
        self._as(self.admin)
        self.serial += 1
        enrollment = self._student(self._batch(f'Python B{self.serial}'), paid=paid)
        return enrollment, enrollment.payments.get()

    def _ask(self, payment=None, enrollment=None, expect=201, **body):
        payment = payment or self.payment
        enrollment = enrollment or self.enrollment
        body.setdefault('reason', 'Typed the wrong amount')
        response = self.client.post(
            self._url(enrollment, f'payments/{payment.id}/request-change/'), body, format='json',
        )
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response

    def _decide(self, change_id, action, expect=200, **body):
        response = self.client.post(f'/api/payment-changes/{change_id}/{action}/', body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response

    def receipts(self, payment=None, status='active'):
        payment = payment or self.payment
        return list(
            Invoice.objects.filter(payment=payment, status=status).values_list('invoice_number', flat=True)
        )


class PaymentCorrectionTests(PaymentChangeBase):
    def test_ask_then_approve_applies_once_with_history_and_new_receipt(self):
        self._as(self.asker)
        when = (timezone.now() - timedelta(days=2)).replace(microsecond=0)
        old_receipts = self.receipts()
        self.assertEqual(len(old_receipts), 1)
        with self.captureOnCommitCallbacks(execute=True):
            asked = self._ask(
                amount='6000', payment_date=when.isoformat(), account=self.bank.id,
                transaction_reference='TX-1', notes='Paid by father', reason='Entered 5000, paid 6000',
            )
        change = asked.data['change']
        self.assertEqual(change['status'], 'pending')
        self.assertTrue(change['can_withdraw'])
        self.assertFalse(change['can_decide'])
        summary = ' '.join(change['summary'])
        for text in ('NPR 5,000', 'NPR 6,000', 'Cash', 'Nabil Bank', 'TX-1', 'Paid by father'):
            self.assertIn(text, summary)
        payment_row = asked.data['payment']
        self.assertEqual(payment_row['pending_change'], change['id'])
        self.assertTrue(payment_row['pending_change_mine'])
        self.assertIsNone(payment_row['latest_correction'])
        self.assertIsNone(payment_row['my_rejected_change'])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))

        # One waiting request per payment.
        again = self._ask(amount='8000', expect=400)
        self.assertIn('already waiting', str(again.data))

        # Approvers hear of it; the asker cannot open the inbox.
        self.assertTrue(Notification._base_manager.filter(
            recipient=self.approver, title='Payment correction to approve',
        ).exists())
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)

        self._as(self.approver)
        # Someone else sees the waiting correction, but not as theirs to withdraw.
        other_row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertEqual(other_row['pending_change'], change['id'])
        self.assertFalse(other_row['pending_change_mine'])
        listed = self.client.get('/api/payment-changes/', {'status': 'pending', 'lead': self.enrollment.lead_id})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual([row['id'] for row in listed.data['results']], [change['id']])
        row = listed.data['results'][0]
        self.assertEqual(
            (row['lead_name'], row['course_name'], row['requested_by_name'], row['status']),
            (self.enrollment.lead.display_name, self.python.name, 'Asker', 'pending'),
        )
        self.assertTrue(row['can_decide'])
        self.assertIn('NPR 5,000', ' '.join(row['summary']))

        with self.captureOnCommitCallbacks(execute=True):
            approved = self._decide(change['id'], 'approve')
        self.assertEqual(
            (approved.data['status'], approved.data['decided_by_name'], approved.data['can_decide']),
            ('approved', 'Approver', False),
        )
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.payment.amount, self.payment.payment_date, self.payment.account,
             self.payment.transaction_reference, self.payment.notes),
            (Decimal('6000'), when, self.bank, 'TX-1', 'Paid by father'),
        )
        self.enrollment.refresh_from_db()
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('24000'))

        # The old receipt is cancelled and a new one issued.
        self.assertEqual(self.receipts(status='cancelled'), old_receipts)
        new_receipts = self.receipts()
        self.assertEqual(len(new_receipts), 1)
        self.assertNotEqual(new_receipts, old_receipts)
        self.assertEqual(
            Invoice.objects.get(invoice_number=old_receipts[0]).cancel_reason,
            'Payment corrected: Entered 5000, paid 6000',
        )

        # One history row with before and after and both names.
        row = EnrollmentHistory.objects.get(
            enrollment=self.enrollment, action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        )
        self.assertEqual(row.get_action_display(), 'Payment corrected')
        self.assertEqual(row.performed_by, self.approver)
        self.assertEqual(row.before['amount'], '5000.00')
        self.assertEqual(row.after['amount'], '6000.00')
        self.assertEqual(row.before['account'], 'Cash')
        self.assertEqual(row.after['account'], 'Nabil Bank')
        self.assertEqual(row.before['transaction_reference'], None)
        self.assertEqual(row.after['transaction_reference'], 'TX-1')
        self.assertIn('Entered 5000, paid 6000', row.reason)
        self.assertIn('Asked by Asker. Approved by Approver.', row.reason)

        # The requester is told; the payment row now shows the latest correction.
        self.assertTrue(Notification._base_manager.filter(
            recipient=self.asker, title='Payment correction approved',
        ).exists())
        payment_list = self.client.get(
            self._url(self.enrollment, 'payments/'),
        )
        self.assertEqual(payment_list.status_code, 200, payment_list.data)
        row = payment_list.data['results'][0]
        self.assertIsNone(row['pending_change'])
        self.assertEqual(row['latest_correction']['requested_by_name'], 'Asker')
        self.assertEqual(row['latest_correction']['decided_by_name'], 'Approver')
        self.assertEqual(row['latest_correction']['reason'], 'Entered 5000, paid 6000')

        # Approving it again applies nothing and writes no second history row.
        again = self._decide(change['id'], 'approve', expect=400)
        self.assertIn('already approved', str(again.data))
        self.assertEqual(
            EnrollmentHistory.objects.filter(
                enrollment=self.enrollment, action=EnrollmentHistory.Action.CORRECT_PAYMENT,
            ).count(),
            1,
        )
        self.assertEqual(self.receipts(), new_receipts)

    def test_ask_refusals_and_permissions(self):
        self._as(self.asker)
        # Nothing changed.
        refused = self._ask(amount='5000', expect=400)
        self.assertIn('Nothing changed', str(refused.data))
        # Required reason.
        self.assertEqual(self.client.post(
            self._url(self.enrollment, f'payments/{self.payment.id}/request-change/'),
            {'amount': '6000'}, format='json',
        ).status_code, 400)
        refused = self._ask(amount='6000', reason='   ', expect=400)
        self.assertIn('reason', refused.data)
        # Amount checked on the field like a new payment, counting this payment back: max 30000.
        refused = self._ask(amount='30001', expect=400)
        self.assertIn('more than what is left', str(refused.data['amount']))
        refused = self._ask(amount='0', expect=400)
        self.assertIn('more than 0', str(refused.data['amount']))
        self._ask(amount='30000', expect=201)
        # A successful correction at the limit is accepted (above), but a new ask is blocked by
        # the one waiting request; clear it to check the rest.
        PaymentChangeRequest._base_manager.filter(payment=self.payment).update(status='withdrawn')

        inactive = PaymentAccount.objects.create(name='Old wallet', is_active=False)
        refused = self._ask(account=inactive.id, expect=400)
        self.assertIn('in use', str(refused.data['account']))

        Payment._base_manager.filter(pk=self.payment.pk).update(payment_method='fonepay')
        refused = self._ask(amount='6000', expect=400)
        self.assertIn('online', str(refused.data))
        Payment._base_manager.filter(pk=self.payment.pk).update(payment_method='cash')

        for status in ('failed', 'refunded', 'voided'):
            Payment._base_manager.filter(pk=self.payment.pk).update(status=status)
            refused = self._ask(notes='A note', expect=400)
            self.assertIn("can't be corrected", str(refused.data))
        Payment._base_manager.filter(pk=self.payment.pk).update(status='successful')

        # A pending payment can be corrected too.
        pending = Payment.objects.create(
            enrollment=self.enrollment, amount=Decimal('4000'), payment_date=timezone.now(),
            payment_method='cash', status=Payment.Status.PENDING,
        )
        self._ask(payment=pending, amount='5000', expect=201)

        nobody = self._person('Nobody', *SEE)
        self._as(nobody)
        self.assertEqual(self._ask(notes='x', expect=403).status_code, 403)

    def test_approve_rechecks_amount_and_leaves_request_pending(self):
        enrollment, payment = self._fresh_paid()
        self._as(self.asker)
        change = self._ask(payment=payment, enrollment=enrollment, amount='7000').data['change']
        # Another successful payment uses up the rest of the fee (25000), so the
        # correction would make the paid total 32000 > 30000.
        self._as(self.admin)
        added = self.client.post(self._url(enrollment, 'payments/'), {
            'amount': '25000', 'payment_date': timezone.now().isoformat(),
            'payment_method': 'cash', 'status': 'successful',
        }, format='json')
        self.assertEqual(added.status_code, 201, added.data)
        self._as(self.approver)
        refused = self._decide(change['id'], 'approve', expect=400)
        self.assertIn('more than what is left', str(refused.data['amount']))
        change_row = PaymentChangeRequest._base_manager.get(pk=change['id'])
        self.assertEqual(change_row.status, PaymentChangeRequest.Status.PENDING)
        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal('5000'))

    def test_reject_needs_reason_and_requester_sees_it_on_the_payment(self):
        self._as(self.asker)
        change = self._ask(amount='7000').data['change']
        # The asker cannot decide their own request, even with the approve right.
        self.asker = give_rights(self.asker, 'lead.approve_paymentchangerequest')
        self._as(self.asker)
        refused = self._decide(change['id'], 'approve', expect=400)
        self.assertIn("can't decide your own", str(refused.data))
        refused = self._decide(change['id'], 'reject', expect=400, reason='No')
        self.assertIn("can't decide your own", str(refused.data))

        self._as(self.approver)
        refused = self._decide(change['id'], 'reject', expect=400, reason='   ')
        self.assertIn('Say why', str(refused.data))
        with self.captureOnCommitCallbacks(execute=True):
            rejected = self._decide(change['id'], 'reject', reason='Bank shows 5000')
        self.assertEqual(
            (rejected.data['status'], rejected.data['reject_reason'], rejected.data['decided_by_name']),
            ('rejected', 'Bank shows 5000', 'Approver'),
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        self.assertTrue(Notification._base_manager.filter(
            recipient=self.asker, title='Payment correction rejected',
        ).exists())
        self._decide(change['id'], 'approve', expect=400)

        # The requester sees their own rejected request and its reason on the payment row.
        self._as(self.asker)
        row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertEqual(row['pending_change'], None)
        self.assertEqual(row['my_rejected_change']['reject_reason'], 'Bank shows 5000')
        self.assertEqual(row['my_rejected_change']['requested_by_name'], 'Asker')
        self.assertEqual(row['my_rejected_change']['decided_by_name'], 'Approver')
        self.assertEqual(row['latest_correction'], None)
        # Someone else does not see another person's rejected request on it.
        self._as(self.approver)
        row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertIsNone(row['my_rejected_change'])

    def test_super_admin_cannot_decide_own_request(self):
        self._as(self.admin)
        change = self._ask(amount='7000').data['change']
        refused = self._decide(change['id'], 'approve', expect=400)
        self.assertIn("can't decide your own", str(refused.data))
        refused = self._decide(change['id'], 'reject', expect=400, reason='No')
        self.assertIn("can't decide your own", str(refused.data))
        self.assertEqual(PaymentChangeRequest._base_manager.get(pk=change['id']).status, 'pending')
        # Someone else can.
        self._as(self.approver)
        self._decide(change['id'], 'reject', reason='Proof missing')

    def test_requester_withdraws_while_waiting_and_others_cannot(self):
        self._as(self.asker)
        change = self._ask(amount='7000').data['change']
        self._as(self.approver)
        self.assertEqual(self._decide(change['id'], 'withdraw', expect=403).status_code, 403)
        self._as(self.admin)
        self.assertEqual(self._decide(change['id'], 'withdraw', expect=403).status_code, 403)
        self._as(self.asker)
        withdrawn = self._decide(change['id'], 'withdraw')
        self.assertEqual(withdrawn.data['status'], 'withdrawn')
        self._decide(change['id'], 'withdraw', expect=400)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('5000'))
        row = self.client.get(self._url(self.enrollment, 'payments/')).data['results'][0]
        self.assertIsNone(row['pending_change'])
        self._as(self.approver)
        self._decide(change['id'], 'approve', expect=400)

    def test_changed_or_voided_or_deleted_payment_makes_request_outdated(self):
        # Payment changed after asking.
        enrollment, payment = self._fresh_paid()
        self._as(self.asker)
        change = self._ask(payment=payment, enrollment=enrollment, amount='7000').data['change']
        Payment._base_manager.filter(pk=payment.pk).update(amount=Decimal('6000'))
        self._as(self.approver)
        refused = self._decide(change['id'], 'approve', expect=400)
        self.assertIn('changed since', str(refused.data))
        self.assertEqual(
            PaymentChangeRequest._base_manager.get(pk=change['id']).status,
            PaymentChangeRequest.Status.OUTDATED,
        )
        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal('6000'))

        # Void marks a waiting request Outdated.
        enrollment, payment = self._fresh_paid()
        self._as(self.asker)
        change = self._ask(payment=payment, enrollment=enrollment, notes='x').data['change']
        self._as(self.admin)
        void = self.client.post(
            self._url(enrollment, f'payments/{payment.id}/void/'), {'reason': 'Wrong entry'}, format='json',
        )
        self.assertEqual(void.status_code, 200, void.data)
        self.assertEqual(
            PaymentChangeRequest._base_manager.get(pk=change['id']).status,
            PaymentChangeRequest.Status.OUTDATED,
        )
        self._as(self.approver)
        self._decide(change['id'], 'approve', expect=400)

        # Delete marks a waiting request Outdated, keeps the record, and loses the payment link.
        enrollment, payment = self._fresh_paid()
        self._as(self.asker)
        change = self._ask(payment=payment, enrollment=enrollment, amount='7000').data['change']
        self._as(self.admin)
        deleted = self.client.delete(
            self._url(enrollment, f'payments/{payment.id}/'), {'reason': 'Entered by mistake'}, format='json',
        )
        self.assertEqual(deleted.status_code, 204, getattr(deleted, 'data', deleted.content))
        row = PaymentChangeRequest._base_manager.get(pk=change['id'])
        self.assertEqual((row.status, row.payment_id, row.enrollment_id), ('outdated', None, enrollment.id))
        self._as(self.approver)
        outdated = self.client.get('/api/payment-changes/', {'status': 'outdated'})
        self.assertEqual(outdated.status_code, 200, outdated.data)
        found = [r for r in outdated.data['results'] if r['id'] == change['id']]
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]['lead_name'], found[0]['course_name']), (enrollment.lead.display_name, 'Python'))
        self._decide(change['id'], 'approve', expect=400)

    def test_notes_or_reference_only_keeps_the_receipt_date_change_reissues(self):
        enrollment, payment = self._fresh_paid()
        receipt = self.receipts(payment=payment)
        self.assertEqual(len(receipt), 1)
        for body in ({'notes': 'Paid by the father'}, {'transaction_reference': 'REF-9'}):
            self._as(self.asker)
            change = self._ask(payment=payment, enrollment=enrollment, **body).data['change']
            self._as(self.approver)
            self._decide(change['id'], 'approve')
            self.assertEqual(self.receipts(payment=payment), receipt)
        payment.refresh_from_db()
        self.assertEqual((payment.notes, payment.transaction_reference), ('Paid by the father', 'REF-9'))

        # A date change reissues the receipt too.
        when = (timezone.now() - timedelta(days=3)).replace(microsecond=0)
        self._as(self.asker)
        change = self._ask(payment=payment, enrollment=enrollment, payment_date=when.isoformat()).data['change']
        self._as(self.approver)
        self._decide(change['id'], 'approve')
        self.assertEqual(self.receipts(payment=payment, status='cancelled'), receipt)
        self.assertEqual(len(self.receipts(payment=payment)), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.payment_date, when)

    def test_payment_requests_are_workspace_scoped(self):
        self._as(self.asker)
        change = self._ask(amount='7000').data['change']
        approver = self._person(
            'All workspace approver', *SEE, 'lead.approve_paymentchangerequest',
        )
        approver.workspaces.add(Workspace.objects.get(slug='masterclass').id)
        self._sign_in(approver, workspace='masterclass')
        listed = self.client.get('/api/payment-changes/')
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data['results'], [])
        self.assertEqual(self.client.get(f'/api/payment-changes/{change["id"]}/').status_code, 404)
        self.assertEqual(self.client.post(
            f'/api/payment-changes/{change["id"]}/approve/', format='json',
        ).status_code, 404)
        # In the right workspace it is found.
        self._sign_in(approver, workspace='b2c')
        self.assertEqual(self.client.get(f'/api/payment-changes/{change["id"]}/').status_code, 200)

    def test_query_counts_fixed_for_inbox_and_payments_lists(self):
        # Inbox list: two waiting requests, then add two more.
        for _ in range(2):
            PaymentChangeRequest.objects.create(
                payment=self.payment, enrollment=self.enrollment,
                snapshot={'amount': '5000.00'}, changes={'amount': '6000.00'},
                reason='Wrong amount', requested_by=self.asker,
            )
        self._sign_in(self.approver, workspace='b2c')
        with CaptureQueriesContext(connection) as context:
            response = self.client.get('/api/payment-changes/', {'status': 'pending'})
        self.assertEqual(response.status_code, 200, response.data)
        baseline = len(context)
        for _ in range(2):
            PaymentChangeRequest.objects.create(
                payment=self.payment, enrollment=self.enrollment,
                snapshot={'amount': '5000.00'}, changes={'amount': '7000.00'},
                reason='Wrong amount', requested_by=self.asker,
            )
        with self.assertNumQueries(baseline):
            response = self.client.get('/api/payment-changes/', {'status': 'pending'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['results']), 4)

        # Enrollment payments list, with corrections on the payments.
        PaymentChangeRequest.objects.create(
            payment=self.payment, enrollment=self.enrollment,
            snapshot={'amount': '5000.00'}, changes={'notes': 'Old'},
            reason='Old', status='approved', requested_by=self.asker, decided_by=self.approver,
        )
        PaymentChangeRequest.objects.create(
            payment=self.payment, enrollment=self.enrollment,
            snapshot={'amount': '5000.00'}, changes={'notes': 'No'},
            reason='No', status='rejected', reject_reason='No',
            requested_by=self.asker, decided_by=self.approver,
        )
        for index in range(2):
            Payment.objects.create(
                enrollment=self.enrollment, amount=Decimal('100'), payment_date=timezone.now(),
                payment_method='cash', account=self.bank, status='pending',
            )
        self._sign_in(self.admin, workspace='b2c')
        url = self._url(self.enrollment, 'payments/')
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        payments_baseline = len(context)
        for _ in range(2):
            extra = Payment.objects.create(
                enrollment=self.enrollment, amount=Decimal('100'), payment_date=timezone.now(),
                payment_method='cash', account=self.bank, status='pending',
            )
            PaymentChangeRequest.objects.create(
                payment=extra, enrollment=self.enrollment,
                snapshot={'amount': '100.00'}, changes={'notes': 'Old'},
                reason='Old', status='approved', requested_by=self.asker, decided_by=self.approver,
            )
        with self.assertNumQueries(payments_baseline):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['results']), 5)

        # The cross-lead payments list stays fixed too, and carries the
        # enrollment's money figures for the correction dialog.
        with CaptureQueriesContext(connection) as context:
            response = self.client.get('/api/payments/')
        self.assertEqual(response.status_code, 200, response.data)
        listed = next(r for r in response.data['results'] if r['id'] == self.payment.id)
        self.assertEqual(Decimal(listed['enrollment_remaining']), self.enrollment.remaining_amount)
        self.assertEqual(Decimal(listed['enrollment_pending_total']), self.enrollment.pending_total)
        self.assertEqual(Decimal(listed['enrollment_total_paid']), self.enrollment.total_paid)
        self.assertEqual(Decimal(listed['enrollment_refunds_total']), self.enrollment.refunds_total)
        self.assertIn('notes', listed)
        global_baseline = len(context)
        for _ in range(2):
            Payment.objects.create(
                enrollment=self.enrollment, amount=Decimal('100'), payment_date=timezone.now(),
                payment_method='cash', account=self.bank, status='pending',
            )
        with self.assertNumQueries(global_baseline):
            response = self.client.get('/api/payments/')
        self.assertEqual(response.status_code, 200)


class PendingTotalTests(FlowBase):
    """US-6: pending_total is the sum of pending payments only."""

    def setUp(self):
        super().setUp()
        self.enrollment = self._student(self._batch('Pending B1'), paid='5000')
        self.serial = 0

    def _pending(self, enrollment, amount):
        response = self.client.post(self._url(enrollment, 'payments/'), {
            'amount': amount, 'payment_date': timezone.now().isoformat(),
            'payment_method': 'cash', 'status': 'pending',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_pending_total_counts_only_pending_payments(self):
        self.assertEqual(self._detail(self.enrollment)['pending_total'], '0.00')
        pending = self._pending(self.enrollment, '4000')
        self.assertEqual(self._detail(self.enrollment)['pending_total'], '4000.00')
        listed = self.client.get('/api/enrollments/', {'page_size': 50})
        self.assertEqual(listed.status_code, 200, listed.data)
        row = [r for r in listed.data['results'] if r['id'] == self.enrollment.id][0]
        self.assertEqual(
            (row['total_paid'], row['pending_total'], row['remaining_amount']),
            ('5000.00', '4000.00', '25000.00'),
        )
        # Successful, failed, refunded and voided payments are left out.
        self._pending(self.enrollment, '1000')  # pending again, total 5000
        for status, amount in (('failed', '700'), ('refunded', '800')):
            Payment.objects.create(
                enrollment=self.enrollment, amount=Decimal(amount), payment_date=timezone.now(),
                payment_method='cash', status=status,
            )
        self.assertEqual(self._detail(self.enrollment)['pending_total'], '5000.00')
        successful = self.client.post(self._url(self.enrollment, 'payments/'), {
            'amount': '2000', 'payment_date': timezone.now().isoformat(),
            'payment_method': 'cash', 'status': 'successful',
        }, format='json')
        self.assertEqual(successful.status_code, 201, successful.data)
        self.assertEqual(self._detail(self.enrollment)['pending_total'], '5000.00')
        void = self.client.post(
            self._url(self.enrollment, f'payments/{pending["id"]}/void/'), {'reason': 'Typed wrong'}, format='json',
        )
        self.assertEqual(void.status_code, 200, void.data)
        self.assertEqual(self._detail(self.enrollment)['pending_total'], '1000.00')

    def test_enrollment_list_query_count_does_not_grow_with_rows(self):
        self._pending(self.enrollment, '4000')
        self._sign_in(self.admin)
        url = '/api/enrollments/'
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url, {'page_size': 50})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(any(r['id'] == self.enrollment.id for r in response.data['results']))
        baseline = len(context)
        for _ in range(3):
            self.serial += 1
            enrollment = self._student(self._batch(f'Pending B{self.serial + 1}'), paid='3000')
            self._pending(enrollment, '1000')
        with self.assertNumQueries(baseline):
            response = self.client.get(url, {'page_size': 50})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['results']), 4)

    def _sign_in(self, user):
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = 'b2c'
