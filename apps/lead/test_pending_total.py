"""US-6: the enrollment API gives the pending total, so Record payment can check like the server."""
from decimal import Decimal

from django.utils import timezone

from apps.course.test_flow_batches import FlowBase
from apps.lead.models import Payment
from apps.lead.views import EnrollmentViewSet


class PendingTotalTests(FlowBase):
    def setUp(self):
        super().setUp()
        # Fee 30000, 20000 paid (successful) at confirm: 10000 left to pay.
        self.enrollment = self._student(self._batch('Python B1'), paid='20000')

    def add(self, amount, status):
        return Payment.objects.create(
            enrollment=self.enrollment, amount=Decimal(amount), status=status, payment_date=timezone.now(),
        )

    def figures(self):
        response = self.client.get(self._url(self.enrollment))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['remaining_amount'], response.data['pending_total']

    def pay(self, amount, expect):
        body = {'amount': amount, 'payment_method': 'cash', 'payment_date': self.today.isoformat()}
        response = self.client.post(self._url(self.enrollment, 'payments/'), body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def test_us6_only_pending_payments_count(self):
        self.assertEqual(self.figures(), ('10000.00', '0.00'))
        self.add('3000', Payment.Status.PENDING)
        self.add('1000', Payment.Status.PENDING)
        self.add('500', Payment.Status.VOIDED)
        self.add('600', Payment.Status.FAILED)
        self.assertEqual(self.figures(), ('10000.00', '4000.00'))

    def test_us6_server_takes_exactly_what_is_left_after_pending(self):
        self.add('4000', Payment.Status.PENDING)
        self.assertIn('NPR 6,000', str(self.pay('6001', 400)['amount']))
        self.pay('6000', 201)

    def test_us6_the_list_loads_it_without_a_query_per_enrollment(self):
        self.add('4000', Payment.Status.PENDING)
        view = EnrollmentViewSet()
        view.kwargs = {'lead_pk': self.enrollment.lead_id}
        enrollments = list(view.get_queryset())
        with self.assertNumQueries(0):
            self.assertEqual([e.pending_total for e in enrollments], [Decimal('4000')])
