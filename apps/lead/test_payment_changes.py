from decimal import Decimal

from django.contrib.auth.models import Permission
from django.utils import timezone

from apps.account.models import User
from apps.lead.models import EnrollmentHistory, Payment, PaymentChangeRequest
from apps.lead.test_flow_money import MoneyFlowBase


class PaymentChangeTests(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        self.requester = User.objects.create_user(
            email='requester@test.local',
            name='Requester',
            password='password123',
        )
        self.approver = User.objects.create_user(
            email='approver@test.local',
            name='Approver',
            password='password123',
        )
        change_perm = Permission.objects.get(codename='change_payment')
        view_perm = Permission.objects.get(codename='view_payment')
        view_enr = Permission.objects.get(codename='view_enrollment')
        approve_perm = Permission.objects.get(codename='approve_paymentchangerequest')

        self.requester.user_permissions.add(change_perm, view_perm, view_enr)
        self.approver.user_permissions.add(approve_perm, view_perm, view_enr)

        self.enrollment = self.confirmed(paid='5000')
        self.lead = self.enrollment.lead
        self.payment = self.enrollment.payments.first()

    def _ask_url(self, payment_id):
        return f'/api/leads/{self.lead.id}/enrollments/{self.enrollment.id}/payments/{payment_id}/request-change/'

    def test_ask_and_refusals(self):
        self.client.force_authenticate(user=self.requester)

        # Nothing changed -> 400
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'amount': '5000.00'}, 'reason': 'No change'},
            format='json',
        )
        self.assertEqual(res.status_code, 400)

        # Amount too high (enrollment fee is 30000, paid 5000, so max is 30000) -> 400
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'amount': '35000.00'}, 'reason': 'Too high'},
            format='json',
        )
        self.assertEqual(res.status_code, 400)

        # Valid request -> 201
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'amount': '6000.00', 'notes': 'Fixed amount'}, 'reason': 'Typo'},
            format='json',
        )
        self.assertEqual(res.status_code, 201)

        # Second waiting request on same payment -> 400
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'notes': 'Another'}, 'reason': 'Again'},
            format='json',
        )
        self.assertEqual(res.status_code, 400)

    def test_approve_reissues_receipt_and_records_history(self):
        self.client.force_authenticate(user=self.requester)
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'amount': '7000.00'}, 'reason': 'Wrong amount entered'},
            format='json',
        )
        req_id = res.data['id']

        # Self-approval refused even for requester
        res = self.client.post(f'/api/payment-changes/{req_id}/approve/')
        self.assertIn(res.status_code, (400, 403))

        # Approver approves
        self.client.force_authenticate(user=self.approver)
        res = self.client.post(f'/api/payment-changes/{req_id}/approve/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], PaymentChangeRequest.Status.APPROVED)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount, Decimal('7000.00'))

        self.assertTrue(
            EnrollmentHistory.objects.filter(
                enrollment=self.enrollment,
                action=EnrollmentHistory.Action.CORRECT_PAYMENT,
            ).exists()
        )

    def test_reject_and_outdated_after_void(self):
        self.client.force_authenticate(user=self.requester)
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'notes': 'Updated note'}, 'reason': 'Add note'},
            format='json',
        )
        req_id = res.data['id']

        # Reject
        self.client.force_authenticate(user=self.approver)
        res = self.client.post(
            f'/api/payment-changes/{req_id}/reject/',
            {'reason': 'Not needed'},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], PaymentChangeRequest.Status.REJECTED)

        # New request, then void payment -> outdated
        self.client.force_authenticate(user=self.requester)
        res = self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'notes': 'Another note'}, 'reason': 'Add note'},
            format='json',
        )
        req_id2 = res.data['id']

        from apps.lead import services
        services.void_payment(self.payment, reason='Voided', user=self.approver)

        req2 = PaymentChangeRequest.objects.get(pk=req_id2)
        self.assertEqual(req2.status, PaymentChangeRequest.Status.OUTDATED)

    def test_pending_total_on_enrollment(self):
        self.pay(self.enrollment, amount='2000.00', status=Payment.Status.PENDING)
        self.pay(self.enrollment, amount='1000.00', status=Payment.Status.VOIDED)

        self.client.force_authenticate(user=self.requester)
        res = self.client.get(f'/api/leads/{self.lead.id}/enrollments/')
        self.assertEqual(res.status_code, 200)
        results = res.data['results'] if 'results' in res.data else res.data
        self.assertEqual(Decimal(results[0]['pending_total']), Decimal('2000.00'))

    def test_inbox_fixed_query_count(self):
        self.client.force_authenticate(user=self.requester)
        self.client.post(
            self._ask_url(self.payment.id),
            {'changes': {'notes': 'Note 1'}, 'reason': 'Reason 1'},
            format='json',
        )
        self.client.force_authenticate(user=self.approver)
        with self.assertNumQueries(4):
            res = self.client.get('/api/payment-changes/?status=pending')
            self.assertEqual(res.status_code, 200)
