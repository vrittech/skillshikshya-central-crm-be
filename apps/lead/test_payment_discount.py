"""Record payment with more discount at the same time (a later payment, not only the first)."""
from decimal import Decimal

from apps.account.models import User
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.lead.models import Adjustment, Payment


class PaymentDiscountTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.batch = self._batch('Python B1')
        # Fee 30000, 5000 paid at confirm: 25000 left.
        self.enrollment = self._student(self.batch, paid='5000')

    def pay(self, expect=201, **body):
        body = {'amount': '10000', 'payment_method': 'cash', 'payment_date': self.today.isoformat(), **body}
        response = self.client.post(self._url(self.enrollment, 'payments/'), body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def test_a_later_payment_can_add_a_discount_with_a_reason(self):
        paid = self.pay(amount='20000', discount='5000', discount_reason='Loyal student')
        self.assertEqual(paid['amount'], '20000.00')
        self.enrollment.refresh_from_db()
        discount = Adjustment.objects.get(enrollment=self.enrollment, kind=Adjustment.Kind.DISCOUNT)
        self.assertEqual((discount.amount, discount.reason), (Decimal('5000'), 'Loyal student'))
        # 30000 - 5000 discount - 5000 verified; the new 20000 counts once verified.
        self.assertEqual(Decimal(self.enrollment.remaining_amount), Decimal('20000'))
        # Nothing more can be paid now: 20000 is already waiting to be verified.
        self.pay(400, amount='1')

    def test_the_payment_is_checked_after_the_discount_and_nothing_is_kept_when_refused(self):
        too_much = self.pay(400, amount='25000', discount='5000', discount_reason='Promo')
        self.assertIn('more than what is left', str(too_much['amount']))
        self.assertFalse(Adjustment.objects.filter(kind=Adjustment.Kind.DISCOUNT).exists())
        no_reason = self.pay(400, discount='1000')
        self.assertIn('Say why', str(no_reason['discount_reason']))
        huge = self.pay(400, discount='99999', discount_reason='Oops')
        self.assertIn("can't be more than the fee", str(huge['discount']))
        self.assertEqual(Payment.objects.filter(enrollment=self.enrollment).count(), 1)

    def test_a_discount_needs_the_money_entry_right(self):
        clerk = User.objects.create_user(email='clerk@pd.test', name='Clerk', password='x')
        clerk = give_rights(clerk, 'lead.add_payment', 'lead.view_payment', 'lead.view_lead')
        self.client.force_authenticate(clerk)
        self.pay(403, discount='1000', discount_reason='Promo')
        self.pay(201)
