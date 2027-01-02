from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.course.models import Course
from apps.lead.models import Enrollment, Payment
from apps.lead.test_flow_money import MoneyFlowBase


class PendingTotalTests(MoneyFlowBase):
    def listed(self, enrollment):
        rows = self.client.get('/api/enrollments/', {'lead': enrollment.lead_id}).data['results']
        return next(row for row in rows if row['id'] == enrollment.id)

    def assertPending(self, enrollment, amount):
        """The card, the lead's list and the list of all enrollments agree."""
        nested = self.client.get(f'/api/leads/{enrollment.lead_id}/enrollments/').data['results'][0]
        self.assertEqual(
            [self.card(enrollment)['pending_total'], nested['pending_total'], self.listed(enrollment)['pending_total']],
            [amount] * 3,
        )

    def test_it_is_zero_without_pending_payments(self):
        self.assertPending(self.confirmed(paid='5000'), '0.00')

    def test_it_adds_up_only_the_pending_payments(self):
        enrollment = self.confirmed(paid='5000')
        self.paid_id(enrollment, '2000', status='pending')
        self.paid_id(enrollment, '1500.50', status='pending')
        self.paid_id(enrollment, '3000')
        for status in ('failed', 'refunded', 'voided'):
            Payment.objects.create(
                enrollment=enrollment, amount=700, status=status, payment_method='cash',
                payment_date=enrollment.confirmed_at,
            )
        self.assertPending(enrollment, '3500.50')
        # Pending money is not paid yet: the other figures don't move.
        row = self.listed(enrollment)
        self.assertEqual((row['total_paid'], row['remaining_amount']), ('8000.00', '22000.00'))

    def test_it_follows_a_void_and_a_confirm(self):
        enrollment = self.confirmed(paid='5000')
        first = self.paid_id(enrollment, '2000', status='pending')
        second = self.paid_id(enrollment, '1000', status='pending')
        self.assertEqual(self.void(enrollment, first).status_code, 200)
        self.assertPending(enrollment, '1000.00')
        self.assertEqual(self.client.post(self.url(enrollment, f'payments/{second}/confirm/')).status_code, 200)
        self.assertPending(enrollment, '0.00')
        self.assertEqual(self.card(enrollment)['total_paid'], '6000.00')

    def test_another_enrollment_s_pending_money_stays_out(self):
        one, other = self.confirmed(paid='5000'), self.confirmed(paid='5000')
        self.paid_id(other, '4000', status='pending')
        self.assertPending(one, '0.00')
        self.assertPending(other, '4000.00')

    def test_a_new_payment_is_limited_to_what_the_figures_show(self):
        """The most a payment can be is remaining_amount - pending_total, to the paisa."""
        enrollment = self.confirmed(paid='5000')
        self.paid_id(enrollment, '4000', status='pending')
        card = self.card(enrollment)
        free = Decimal(card['remaining_amount']) - Decimal(card['pending_total'])
        self.assertEqual(free, Decimal('21000'))
        refused = self.pay(enrollment, str(free + Decimal('0.01')))
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(
            refused.data['amount'], ['This is more than what is left to pay (NPR 21,000). Check the amount.'],
        )
        self.assertEqual(self.pay(enrollment, str(free)).status_code, 201)
        self.assertEqual(self.pay(enrollment, '1').data['amount'], ['Nothing is left to pay on this enrollment.'])


class EnrollmentListQueryTests(MoneyFlowBase):
    """The lists cost the same number of queries however many enrollments they show."""

    def count(self, url):
        with CaptureQueriesContext(connection) as seen:
            response = self.client.get(url, {'page_size': 100})
        self.assertEqual(response.status_code, 200)
        return len(seen), len(response.data['results'])

    def busy(self, lead=None, course=None):
        enrollment = self.confirmed(lead=lead, course=course, paid='5000')
        self.paid_id(enrollment, '1000', status='pending')
        self.added(enrollment, 'discount', '500')
        return enrollment

    def test_the_list_of_all_enrollments(self):
        self.busy()
        self.count('/api/enrollments/')  # warms up what is looked up once
        queries, rows = self.count('/api/enrollments/')
        self.assertEqual(rows, 1)
        for _ in range(4):
            self.busy()
        with self.assertNumQueries(queries):
            response = self.client.get('/api/enrollments/', {'page_size': 100})
        self.assertEqual([row['pending_total'] for row in response.data['results']], ['1000.00'] * 5)

    def test_a_lead_s_enrollments(self):
        lead = self.lead()
        self.busy(lead=lead)
        url = f'/api/leads/{lead.id}/enrollments/'
        self.count(url)
        queries, rows = self.count(url)
        self.assertEqual(rows, 1)
        for n in range(4):
            self.busy(lead=lead, course=Course.objects.create(name=f'Course {n}', full_amount=30000))
        self.assertEqual(Enrollment.objects.filter(lead=lead).count(), 5)
        with self.assertNumQueries(queries):
            self.client.get(url, {'page_size': 100})
