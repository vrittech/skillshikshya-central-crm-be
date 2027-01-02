"""Payment corrections: approving, rejecting, withdrawing and Outdated requests."""
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Payment, PaymentAccount, PaymentChangeRequest
from apps.lead.test_flow_money import MoneyFlowBase
from apps.workspace.models import Workspace


class PaymentDecisionBase(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        self.b2c = Workspace.objects.get(slug='b2c')
        self.masterclass = Workspace.objects.get(slug='masterclass')
        self.cash = PaymentAccount.objects.get(workspace=self.b2c, name='Cash')

    def add_user(self, *codenames, name='Approver'):
        count = User.objects.count()
        user = User.objects.create_user(
            email=f'{name.lower()}{count}@test.com', name=name, password='pass',
        )
        user.workspaces.set([self.b2c])
        if codenames:
            user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        return User.objects.get(pk=user.pk)

    def approver(self):
        return self.add_user(
            'approve_paymentchangerequest', 'view_payment', 'view_enrollment', 'view_lead',
            name='Approver',
        )

    def as_user(self, user):
        self.client.defaults.pop('HTTP_X_WORKSPACE', None)
        self.client.credentials()
        self.client.force_authenticate(user)

    def sign_in(self, user, workspace=None):
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.client.defaults.pop('HTTP_X_WORKSPACE', None)
        if workspace:
            self.client.defaults['HTTP_X_WORKSPACE'] = workspace

    def ask(self, enrollment, payment_id, **body):
        body.setdefault('reason', 'Typed the wrong value')
        return self.client.post(
            self.url(enrollment, f'payments/{payment_id}/request-change/'), body, format='json',
        )

    def change_url(self, change_id, action=''):
        return f'/api/payment-changes/{change_id}/{action}'

    def approve(self, change_id):
        return self.client.post(self.change_url(change_id, 'approve/'))

    def reject(self, change_id, reason='Not right'):
        return self.client.post(
            self.change_url(change_id, 'reject/'), {'reason': reason}, format='json',
        )

    def waiting_request(self, enrollment, payment, **body):
        response = self.ask(enrollment, getattr(payment, 'pk', payment), **body)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def active_receipt(self, payment):
        return Invoice.objects.filter(payment=payment, status='active').first()

    def receipt_history(self, enrollment):
        return self.history(enrollment)


class ApproveTests(PaymentDecisionBase):
    def test_approve_applies_payment_updates_history_and_reissues_receipt(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        old_receipt = self.active_receipt(payment)
        self.assertIsNotNone(old_receipt)
        change_id = self.waiting_request(
            enrollment, payment, amount='12000', notes='Entered 10000 instead of 12000',
        )
        approver = self.approver()
        self.as_user(approver)
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'approved')
        self.assertEqual(response.data['decided_by'], approver.id)
        self.assertEqual(response.data['decided_by_name'], 'Approver')
        self.assertIsNotNone(response.data['decided_at'])

        payment.refresh_from_db()
        self.assertEqual(payment.amount, 12000)
        self.assertEqual(payment.notes, 'Entered 10000 instead of 12000')
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual((change.status, change.decided_by_id), ('approved', approver.id))

        card = self.card(enrollment)
        self.assertEqual(
            (card['total_paid'], card['pending_total'], card['remaining_amount']),
            ('12000.00', '0.00', '18000.00'),
        )
        rows = self.history(enrollment)
        row = next(r for r in rows if r['action'] == 'correct_payment')
        self.assertEqual(row['action_display'], 'Payment corrected')
        self.assertEqual(row['action'], EnrollmentHistory.Action.CORRECT_PAYMENT)
        self.assertEqual(row['reason'], 'Typed the wrong value')
        self.assertEqual(row['performed_by'], approver.id)
        self.assertEqual(row['before']['payment'], payment.id)
        self.assertEqual(row['before']['amount'], '10000.00')
        self.assertEqual(row['before']['notes'], '')
        self.assertEqual(row['before']['requested_by'], 'Admin')
        self.assertEqual(row['after']['payment'], payment.id)
        self.assertEqual(row['after']['amount'], '12000.00')
        self.assertEqual(row['after']['notes'], 'Entered 10000 instead of 12000')
        self.assertEqual(row['after']['approved_by'], 'Approver')

        old_receipt.refresh_from_db()
        self.assertEqual(old_receipt.status, 'cancelled')
        active = Invoice.objects.filter(payment=payment, status='active')
        self.assertEqual(active.count(), 1)
        new_receipt = active.get()
        self.assertNotEqual(new_receipt.id, old_receipt.id)
        self.assertNotEqual(new_receipt.invoice_number, old_receipt.invoice_number)
        self.assertEqual(new_receipt.amount, 12000)
        self.assertEqual(new_receipt.total_paid_so_far, 12000)
        self.assertEqual(new_receipt.remaining_balance, 18000)
        self.assertIn('cancel_invoice', [r['action'] for r in rows])

        row = next(
            p for p in self.client.get(self.url(enrollment, 'payments/')).data['results']
            if p['id'] == payment.id
        )
        self.assertIsNone(row['pending_change'])

        # Pressing Approve again (or a second approver) does nothing more.
        again = self.approve(change_id)
        self.assertEqual(again.status_code, 400, again.data)
        self.assertIn('already', again.data['detail'].lower())
        self.assertEqual(len(self.history(enrollment)), len(rows))
        self.assertEqual(Invoice.objects.filter(payment=payment, status='active').count(), 1)

    def test_reference_only_correction_keeps_the_receipt(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        receipt = self.active_receipt(payment)
        change_id = self.waiting_request(enrollment, payment, transaction_reference='REF-42')
        self.as_user(self.approver())
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        payment.refresh_from_db()
        self.assertEqual(payment.transaction_reference, 'REF-42')
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'active')
        self.assertEqual(Invoice.objects.filter(payment=payment).count(), 1)
        self.assertEqual(
            [r['action'] for r in self.history(enrollment)].count('cancel_invoice'), 0,
        )
        row = next(r for r in self.history(enrollment) if r['action'] == 'correct_payment')
        self.assertEqual(row['before']['transaction_reference'], '')
        self.assertEqual(row['after']['transaction_reference'], 'REF-42')

    def test_date_only_correction_also_reissues_the_receipt(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        old_receipt = self.active_receipt(payment)
        new_date = payment.payment_date - timedelta(days=2)
        change_id = self.waiting_request(
            enrollment, payment, payment_date=new_date.isoformat(),
        )
        self.as_user(self.approver())
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        payment.refresh_from_db()
        self.assertEqual(payment.payment_date, new_date)
        old_receipt.refresh_from_db()
        self.assertEqual(old_receipt.status, 'cancelled')
        self.assertEqual(Invoice.objects.filter(payment=payment, status='active').count(), 1)
        self.assertNotEqual(self.active_receipt(payment).id, old_receipt.id)

    def test_account_and_reference_change_keeps_the_receipt(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        receipt = self.active_receipt(payment)
        change_id = self.waiting_request(
            enrollment, payment, account=self.cash.id, transaction_reference='REF-9',
        )
        self.as_user(self.approver())
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 200, response.data)
        payment.refresh_from_db()
        self.assertEqual((payment.account_id, payment.transaction_reference), (self.cash.id, 'REF-9'))
        self.assertEqual(Invoice.objects.filter(payment=payment).count(), 1)
        receipt.refresh_from_db()
        self.assertEqual(receipt.status, 'active')
        row = next(r for r in self.history(enrollment) if r['action'] == 'correct_payment')
        self.assertEqual(row['after']['account'], 'Cash')

    def test_amount_is_checked_again_at_approval_time(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, amount='25000')
        # Another payment arrives after the request: only NPR 24,000 is allowed now
        # (14,000 left + this payment's own 10,000).
        self.paid_id(enrollment, '6000')
        approver = self.approver()
        self.as_user(approver)
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(
            response.data['detail'],
            'This is more than what is left to pay (NPR 24,000). Check the amount.',
        )
        payment.refresh_from_db()
        self.assertEqual(payment.amount, 10000)
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual(change.status, 'pending')
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())

    def test_approval_is_one_transaction(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        old_receipt = self.active_receipt(payment)
        change_id = self.waiting_request(enrollment, payment, amount='12000')
        self.as_user(self.approver())
        with mock.patch.object(EnrollmentHistory, 'record', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.approve(change_id)
        payment.refresh_from_db()
        self.assertEqual(payment.amount, 10000)
        old_receipt.refresh_from_db()
        self.assertEqual(old_receipt.status, 'active')
        self.assertEqual(Invoice.objects.filter(payment=payment).count(), 1)
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual((change.status, change.decided_by_id), ('pending', None))
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())


class RejectWithdrawTests(PaymentDecisionBase):
    def test_reject_needs_a_reason_and_changes_nothing_on_the_payment(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, amount='12000')
        approver = self.approver()
        self.as_user(approver)
        blank = self.reject(change_id, '   ')
        self.assertEqual(blank.status_code, 400, blank.data)
        self.assertIn('reason', blank.data)
        self.assertEqual(PaymentChangeRequest.objects.get(pk=change_id).status, 'pending')
        response = self.reject(change_id, 'Fee agreement says 10000')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['status'], 'rejected')
        self.assertEqual(response.data['reject_reason'], 'Fee agreement says 10000')
        self.assertEqual(response.data['decided_by_name'], 'Approver')
        payment.refresh_from_db()
        self.assertEqual(payment.amount, 10000)
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())
        # Filtering by status works.
        self.assertEqual(
            self.client.get('/api/payment-changes/', {'status': 'pending'}).data['count'], 0,
        )
        rejected = self.client.get('/api/payment-changes/', {'status': 'rejected'}).data['results']
        self.assertEqual([r['id'] for r in rejected], [change_id])

    def test_nobody_approves_or_rejects_their_own_request_not_even_super_admin(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, amount='12000')
        other_payment_id = self.paid_id(enrollment, '1000')
        self.as_user(self.admin)  # super admin, also the requester
        self.assertEqual(self.approve(change_id).status_code, 403)
        self.assertEqual(self.reject(change_id).status_code, 403)
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual((change.status, change.decided_by_id), ('pending', None))
        payment.refresh_from_db()
        self.assertEqual(payment.amount, 10000)

        # Same for a staff user who holds both rights.
        staff = self.add_user('change_payment', 'approve_paymentchangerequest', name='Staff')
        self.as_user(staff)
        asked = self.ask(enrollment, other_payment_id, amount='1500')
        self.assertEqual(asked.status_code, 201, asked.data)
        staff_change = asked.data['id']
        self.assertEqual(self.approve(staff_change).status_code, 403)
        self.assertEqual(self.reject(staff_change).status_code, 403)
        self.assertEqual(PaymentChangeRequest.objects.get(pk=staff_change).status, 'pending')

    def test_requester_can_withdraw_while_waiting(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        staff = self.add_user('change_payment', 'approve_paymentchangerequest', name='Staff')
        self.as_user(staff)
        asked = self.ask(enrollment, payment.id, notes='Should be this')
        self.assertEqual(asked.status_code, 201, asked.data)
        change_id = asked.data['id']

        other = self.approver()
        self.as_user(other)
        denied = self.client.post(self.change_url(change_id, 'withdraw/'))
        self.assertEqual(denied.status_code, 403, denied.data)

        self.as_user(staff)
        withdrawn = self.client.post(self.change_url(change_id, 'withdraw/'))
        self.assertEqual(withdrawn.status_code, 200, withdrawn.data)
        self.assertEqual(withdrawn.data['status'], 'rejected')
        self.assertEqual(withdrawn.data['reject_reason'], 'Withdrawn by the requester.')
        payment.refresh_from_db()
        self.assertEqual(payment.notes, None)
        self.assertEqual(self.approve(change_id).status_code, 400)
        # It can be asked again now that nothing is waiting.
        asked_again = self.ask(enrollment, payment.id, notes='Should be this')
        self.assertEqual(asked_again.status_code, 201, asked_again.data)


class OutdatedTests(PaymentDecisionBase):
    def test_payment_changed_since_request_marks_it_outdated_and_refuses(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, amount='12000')
        Payment.objects.filter(pk=payment.id).update(notes='Edited outside')
        self.as_user(self.approver())
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('outdated', response.data['detail'].lower())
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual(change.status, 'outdated')
        payment.refresh_from_db()
        self.assertEqual((payment.amount, payment.notes), (10000, 'Edited outside'))
        self.assertFalse(EnrollmentHistory.objects.filter(action='correct_payment').exists())
        row = next(
            p for p in self.client.get(self.url(enrollment, 'payments/')).data['results']
            if p['id'] == payment.id
        )
        self.assertIsNone(row['pending_change'])

    def test_voiding_a_payment_marks_its_waiting_request_outdated(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, amount='12000')
        self.as_user(self.admin)
        self.assertEqual(self.void(enrollment, payment.id, reason='Duplicate').status_code, 200)
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual(change.status, 'outdated')
        self.as_user(self.approver())
        response = self.approve(change_id)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('outdated', response.data['detail'].lower())

    def test_deleting_a_payment_marks_its_waiting_request_outdated(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, amount='12000')
        self.as_user(self.admin)
        deleted = self.client.delete(
            self.url(enrollment, f'payments/{payment.id}/'), {'reason': 'Entered twice'}, format='json',
        )
        self.assertEqual(deleted.status_code, 204, deleted.data)
        change = PaymentChangeRequest.objects.get(pk=change_id)
        self.assertEqual((change.status, change.payment_id), ('outdated', None))
        self.as_user(self.approver())
        self.assertEqual(self.approve(change_id).status_code, 400)


class InboxTests(PaymentDecisionBase):
    def make_requests(self, count):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        ids = []
        for index in range(count):
            payment_id = self.paid_id(enrollment, '100')
            response = self.ask(
                enrollment, payment_id, transaction_reference=f'REF-{index}',
                reason=f'Fix reference {index}',
            )
            self.assertEqual(response.status_code, 201, response.data)
            ids.append(response.data['id'])
        return enrollment, ids

    def test_inbox_permissions_and_workspace_scoping(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, transaction_reference='REF-1')

        # Asking needs change_payment; inbox and decisions need approve_paymentchangerequest.
        approver_only = self.approver()
        self.as_user(approver_only)
        self.assertEqual(self.ask(enrollment, payment.id, notes='x').status_code, 403)
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 200)

        payer_only = self.add_user('change_payment', name='Payer')
        self.as_user(payer_only)
        self.assertEqual(self.client.get('/api/payment-changes/').status_code, 403)
        self.assertEqual(self.approve(change_id).status_code, 403)
        self.assertEqual(self.reject(change_id).status_code, 403)

        # Another workspace sees none of it and gets 404, not 403, on the request.
        approver_only.workspaces.set([self.b2c, self.masterclass])
        self.sign_in(approver_only, 'masterclass')
        listed = self.client.get('/api/payment-changes/')
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data['count'], 0)
        self.assertEqual(self.client.get(self.change_url(change_id)).status_code, 404)
        self.assertEqual(self.approve(change_id).status_code, 404)
        self.assertEqual(self.reject(change_id).status_code, 404)
        self.assertEqual(PaymentChangeRequest.objects.get(pk=change_id).status, 'pending')

    def test_inbox_is_newest_first_and_shows_student_course_and_who_asked(self):
        enrollment, ids = self.make_requests(2)
        first, second = ids
        now = timezone.now()
        PaymentChangeRequest.objects.filter(pk=first).update(created_at=now - timedelta(hours=2))
        PaymentChangeRequest.objects.filter(pk=second).update(created_at=now - timedelta(hours=1))
        approver = self.approver()
        self.as_user(approver)
        response = self.client.get('/api/payment-changes/', {'status': 'pending', 'page_size': 50})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([r['id'] for r in response.data['results']], [second, first])
        row = response.data['results'][0]
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['lead'], enrollment.lead_id)
        self.assertEqual(row['lead_name'], enrollment.lead.display_name)
        self.assertEqual(row['course_name'], self.course.name)
        self.assertEqual(row['requested_by_name'], 'Admin')
        self.assertEqual(row['reason'], 'Fix reference 1')
        self.assertIn('transaction_reference', row['changes'])
        self.assertIn('transaction_reference', row['snapshot'])
        self.assertEqual(row['payment_status'], 'successful')
        self.assertIn('student_name', row)

    def test_inbox_list_query_count_does_not_grow_with_rows(self):
        self.make_requests(2)
        approver = self.approver()
        self.as_user(approver)
        url = '/api/payment-changes/?status=pending&page_size=50'
        self.assertEqual(self.client.get(url).status_code, 200)  # warm permission cache
        with CaptureQueriesContext(connection) as small:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        count = len(small)
        self.as_user(self.admin)
        self.make_requests(4)
        self.as_user(approver)
        with self.assertNumQueries(count):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 6)


class PaymentRowCorrectionTests(PaymentDecisionBase):
    def row_for(self, enrollment, payment_id):
        response = self.client.get(self.url(enrollment, 'payments/'))
        self.assertEqual(response.status_code, 200, response.data)
        return next(r for r in response.data['results'] if r['id'] == payment_id)

    def test_payment_row_shows_who_asked_latest_correction_and_own_reject_reason(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        payment = self.first_payment(enrollment)
        change_id = self.waiting_request(enrollment, payment, notes='Fixed note')
        row = self.row_for(enrollment, payment.id)
        self.assertEqual(row['pending_change'], change_id)
        self.assertEqual(row['pending_change_by'], self.admin.id)
        self.assertIsNone(row['latest_correction'])
        self.assertIsNone(row['my_rejected_change'])

        approver = self.approver()
        self.as_user(approver)
        self.assertEqual(self.approve(change_id).status_code, 200)
        row = self.row_for(enrollment, payment.id)
        self.assertIsNone(row['pending_change'])
        self.assertIsNotNone(row['latest_correction'])
        self.assertEqual(row['latest_correction']['id'], change_id)
        self.assertEqual(row['latest_correction']['changes'], {'notes': 'Fixed note'})
        self.assertEqual(row['latest_correction']['requested_by_name'], 'Admin')
        self.assertEqual(row['latest_correction']['decided_by_name'], 'Approver')

        # The requester asks again; the approver rejects it.
        self.as_user(self.admin)
        asked = self.ask(enrollment, payment.id, notes='Bad note', reason='Try again')
        self.assertEqual(asked.status_code, 201, asked.data)
        second_id = asked.data['id']
        self.as_user(approver)
        self.assertEqual(self.reject(second_id, 'No proof').status_code, 200)

        # The approver does not see the requester's private reject reason.
        row = self.row_for(enrollment, payment.id)
        self.assertIsNone(row['my_rejected_change'])

        self.as_user(self.admin)
        row = self.row_for(enrollment, payment.id)
        self.assertEqual(row['my_rejected_change']['id'], second_id)
        self.assertEqual(row['my_rejected_change']['reject_reason'], 'No proof')
        self.assertEqual(row['pending_change_by'], None)

    def test_payment_lists_keep_their_query_count_with_corrections(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        first = self.first_payment(enrollment)
        second_id = self.paid_id(enrollment, '1000')
        change_id = self.waiting_request(enrollment, first.id, notes='Fixed note')
        approver = self.approver()
        self.as_user(approver)
        self.assertEqual(self.approve(change_id).status_code, 200)
        self.as_user(self.admin)
        second_change = self.waiting_request(enrollment, second_id, notes='Waiting note')

        self.as_user(approver)
        nested = self.url(enrollment, 'payments/')
        global_url = '/api/payments/'
        self.assertEqual(self.client.get(nested).status_code, 200)
        self.assertEqual(self.client.get(global_url).status_code, 200)
        with CaptureQueriesContext(connection) as nested_small:
            response = self.client.get(nested)
        self.assertEqual(response.status_code, 200, response.data)
        nested_count = len(nested_small)
        with CaptureQueriesContext(connection) as global_small:
            response = self.client.get(global_url)
        self.assertEqual(response.status_code, 200, response.data)
        global_count = len(global_small)

        # More payments, each with a decided correction.
        for index in range(3):
            self.as_user(self.admin)
            payment_id = self.paid_id(enrollment, '100')
            cid = self.waiting_request(enrollment, payment_id, notes=f'Note {index}')
            self.as_user(approver)
            self.assertEqual(self.approve(cid).status_code, 200)

        self.as_user(approver)
        with self.assertNumQueries(nested_count):
            response = self.client.get(nested)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['count'], 5)
        with self.assertNumQueries(global_count):
            response = self.client.get(global_url)
        self.assertEqual(response.status_code, 200, response.data)
        rows = {row['id']: row for row in response.data['results']}
        self.assertEqual(rows[first.id]['latest_correction']['id'], change_id)
        self.assertEqual(rows[first.id]['latest_correction']['changes'], {'notes': 'Fixed note'})
        self.assertEqual(rows[second_id]['pending_change'], second_change)
        self.assertEqual(rows[second_id]['pending_change_by'], self.admin.id)

        # The requester's own reject reason shows in the global payments list too.
        self.assertEqual(self.reject(second_change, 'Not needed').status_code, 200)
        self.as_user(self.admin)
        row = next(
            r for r in self.client.get(global_url).data['results'] if r['id'] == second_id
        )
        self.assertEqual(row['my_rejected_change']['id'], second_change)
        self.assertEqual(row['my_rejected_change']['reject_reason'], 'Not needed')
