from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.lead.models import Enrollment
from apps.lead.test_flow_money import MoneyFlowBase


class PendingTotalTests(MoneyFlowBase):
    def test_counts_only_pending_payments(self):
        enrollment = self.confirmed(paid='5000')
        self.assertEqual(self.pay(enrollment, '4000', status='pending').status_code, 201)
        self.void(enrollment, self.paid_id(enrollment, '1000', status='pending'))
        self.void(enrollment, self.paid_id(enrollment, '2000'))

        data = self.client.get(self.url(enrollment)).data

        self.assertEqual(data['pending_total'], '4000.00')

    def test_reading_it_from_a_prefetched_row_runs_no_query(self):
        enrollment = self.confirmed(paid='5000')
        self.pay(enrollment, '4000', status='pending')
        row = Enrollment.objects.prefetch_related('payments').get(pk=enrollment.pk)

        with self.assertNumQueries(0):
            self.assertEqual(row.pending_total, 4000)



class PendingTotalListTests(MoneyFlowBase):
    def test_list_view_loads_pending_totals_without_extra_queries(self):
        enrollment = self.confirmed(paid='5000')
        self.pay(enrollment, '4000', status='pending')
        list_url = self.url(enrollment).rsplit('/', 2)[0] + '/'

        with CaptureQueriesContext(connection) as normal:
            self.client.get(list_url)
        with patch.object(Enrollment, 'pending_total', 0):
            with CaptureQueriesContext(connection) as without_sum:
                self.client.get(list_url)

        with self.assertNumQueries(len(without_sum)):
            response = self.client.get(list_url)
        self.assertEqual(len(normal), len(without_sum))
        rows = response.data['results'] if 'results' in response.data else response.data
        self.assertEqual(rows[0]['pending_total'], '4000.00')