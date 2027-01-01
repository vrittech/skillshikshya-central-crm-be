"""Enrollment pending_total: pending payments count against what can be taken."""
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.lead.models import Payment
from apps.lead.test_flow_money import MoneyFlowBase


class PendingTotalTests(MoneyFlowBase):
    def test_pending_total_sums_only_pending_payments(self):
        enrollment = self.confirmed(paid='10000', agreed='30000')
        self.paid_id(enrollment, '4000', status='pending')
        self.paid_id(enrollment, '2000', status='pending')
        self.paid_id(enrollment, '3000')
        voided = self.paid_id(enrollment, '1000', status='pending')
        self.assertEqual(self.void(enrollment, voided).status_code, 200)
        for status in (Payment.Status.FAILED, Payment.Status.REFUNDED):
            Payment.objects.create(
                enrollment=enrollment, amount='5000', payment_date=timezone.now(),
                status=status, account_id=None,
            )
        response = self.client.get(self.url(enrollment, ''))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['pending_total'], '6000.00')
        self.assertEqual(response.data['total_paid'], '13000.00')
        self.assertEqual(response.data['remaining_amount'], '17000.00')
        listed = self.client.get('/api/leads/{}/enrollments/'.format(enrollment.lead_id)).data['results']
        row = next(e for e in listed if e['id'] == enrollment.id)
        self.assertEqual(row['pending_total'], '6000.00')

    def test_enrollment_list_query_count_does_not_grow_with_rows(self):
        lead = self.lead()
        first = self.confirmed(paid='5000', agreed='30000', lead=lead)
        self.paid_id(first, '4000', status='pending')
        url = '/api/leads/{}/enrollments/'.format(lead.id)
        with CaptureQueriesContext(connection) as small:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        count = len(small)
        for _ in range(3):
            enrollment = self.confirmed(paid='5000', agreed='30000', lead=lead)
            self.paid_id(enrollment, '4000', status='pending')
        with self.assertNumQueries(count):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 4)
        for row in response.data['results']:
            self.assertEqual(row['pending_total'], '4000.00')
