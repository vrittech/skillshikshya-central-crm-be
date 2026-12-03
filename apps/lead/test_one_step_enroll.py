"""Enroll: add an enrollment and confirm it with the first payment in one step."""
from apps.global_config.models import EmailLog
from apps.lead.models import Enrollment, Lead, Payment
from apps.lead.test_flow_money import MoneyFlowBase, money


class OneStepEnrollTests(MoneyFlowBase):
    def enroll_now(self, lead=None, paid='5000', discount='0', due_dates=None, **extra):
        lead = lead or self.lead()
        body = {
            'course': self.course.id, 'batch': self.batch.id, 'enrollment_date': str(self.today),
            'standard_discount': discount, 'additional_discount': '0',
            'agreed_amount': str(money(30000) - money(discount)), **extra,
        }
        if paid:
            body['first_payment'] = {'amount': paid, 'payment_method': 'esewa', 'transaction_reference': 'ES-1'}
        if due_dates is not None:
            body['due_dates'] = due_dates
        return lead, self.client.post(f'/api/leads/{lead.id}/enrollments/enroll/', body, format='json')

    def test_the_lead_becomes_a_student_with_the_payment_and_the_balance_due_date(self):
        lead, response = self.enroll_now(
            discount='2000', due_dates=[{'due_on': self.day(30), 'amount': '23000'}],
        )
        self.assertEqual(response.status_code, 201, response.data)
        enrollment = Enrollment.objects.get(pk=response.data['id'])
        self.assertEqual(enrollment.status, Enrollment.Status.CONFIRMED)
        self.assertEqual((enrollment.listed_fee, enrollment.agreed_amount), (money(30000), money(28000)))
        self.assertIsNotNone(enrollment.student_id)
        self.assertTrue(Lead.objects.get(pk=lead.pk).is_converted)
        [payment] = Payment.objects.filter(enrollment=enrollment)
        self.assertEqual((payment.amount, payment.payment_method, payment.transaction_reference),
                         (money(5000), 'esewa', 'ES-1'))
        self.assertEqual(response.data['remaining_amount'], '23000.00')
        self.assertEqual(
            [(r['due_on'], r['amount']) for r in response.data['due_dates']],
            [(str(self.today), '5000.00'), (self.day(30), '23000.00')],
        )
        self.assertEqual(self.batch.placements.filter(enrollment=enrollment).count(), 1)

    def test_no_received_email_only_the_confirmed_one(self):
        with self.captureOnCommitCallbacks(execute=True):
            _, response = self.enroll_now()
        self.assertEqual(response.status_code, 201, response.data)
        kinds = set(EmailLog.objects.values_list('kind', flat=True))
        self.assertNotIn(EmailLog.Kind.ENROLLMENT_PENDING, kinds)

    def test_a_refused_payment_leaves_nothing_behind(self):
        lead, response = self.enroll_now(paid='40000')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Enrollment.objects.filter(lead=lead).exists())
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(Lead.objects.get(pk=lead.pk).is_converted)

    def test_nothing_paid_is_refused_and_nothing_kept(self):
        lead, response = self.enroll_now(paid=None)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Enrollment.objects.filter(lead=lead).exists())

    def test_a_full_discount_needs_no_payment(self):
        _, response = self.enroll_now(paid=None, discount='30000')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['status'], 'confirmed')

    def test_a_full_batch_leaves_nothing_behind(self):
        self.batch.capacity = 1
        self.batch.save()
        _, first = self.enroll_now()
        self.assertEqual(first.status_code, 201, first.data)
        lead, second = self.enroll_now()
        self.assertEqual(second.status_code, 400, second.data)
        self.assertFalse(Enrollment.objects.filter(lead=lead).exists())

    def test_a_counselor_cannot_take_money_through_it(self):
        self.client.force_authenticate(self.role_user('Counselor'))
        lead, response = self.enroll_now()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Enrollment.objects.filter(lead=lead).exists())

    def test_a_branch_manager_can_convert_an_accountant_cannot_add_enrollments(self):
        self.client.force_authenticate(self.role_user('Accountant'))
        self.assertEqual(self.enroll_now()[1].status_code, 403)
        self.client.force_authenticate(self.role_user('Branch Manager'))
        _, response = self.enroll_now()
        self.assertEqual(response.status_code, 201, response.data)
