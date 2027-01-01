"""pending_total on the enrollment, and the amount a new payment can take because of it."""
from django.utils import timezone

from apps.lead.models import Payment
from apps.lead.test_flow_money import MoneyFlowBase, money
from apps.lead.views import EnrollmentViewSet


class PendingTotalTests(MoneyFlowBase):
    def test_counts_only_pending_payments(self):
        enrollment = self.confirmed(paid='5000')
        self.assertEqual(self.card(enrollment)['pending_total'], '0.00')

        self.paid_id(enrollment, '4000', status='pending')
        confirmed = self.paid_id(enrollment, '3000', status='pending')
        voided = self.paid_id(enrollment, '2000', status='pending')
        self.assertEqual(self.card(enrollment)['pending_total'], '9000.00')

        self.client.post(self.url(enrollment, f'payments/{confirmed}/confirm/'))
        self.void(enrollment, voided)
        card = self.card(enrollment)
        self.assertEqual((card['pending_total'], card['remaining_amount']), ('4000.00', '22000.00'))

    def test_a_new_payment_can_take_what_is_left_less_pending(self):
        enrollment = self.confirmed(paid='20000')
        self.paid_id(enrollment, '4000', status='pending')
        card = self.card(enrollment)
        can_take = money(card['remaining_amount']) - money(card['pending_total'])
        self.assertEqual(can_take, 6000)

        refused = self.pay(enrollment, str(can_take + money('0.01')))
        self.assertEqual(refused.status_code, 400)
        self.assertIn('NPR 6,000', str(refused.data['amount']))
        self.assertEqual(self.pay(enrollment, str(can_take)).status_code, 201)

    def test_nothing_can_be_taken_when_pending_covers_the_rest(self):
        enrollment = self.confirmed(paid='20000')
        self.paid_id(enrollment, '10000', status='pending')
        card = self.card(enrollment)
        self.assertEqual((card['remaining_amount'], card['pending_total']), ('10000.00', '10000.00'))
        self.assertEqual(self.pay(enrollment, '1').status_code, 400)

    def test_the_list_reads_it_without_a_query_per_enrollment(self):
        lead = self.lead()
        for _ in range(3):
            enrollment = self.confirmed(lead=lead)
            Payment.objects.create(
                enrollment=enrollment, amount=1000, payment_date=timezone.now(),
                status=Payment.Status.PENDING, received_by=self.admin,
            )
        view = EnrollmentViewSet(kwargs={'lead_pk': lead.pk})
        enrollments = list(view.get_queryset())
        self.assertEqual(len(enrollments), 3)
        with self.assertNumQueries(0):
            self.assertEqual([e.pending_total for e in enrollments], [1000, 1000, 1000])
