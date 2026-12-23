"""JRP prices, repeat seats and Change course, through the API.

Uses the flow helpers of apps/course/test_flow_batches.py.
"""
from decimal import Decimal

from apps.course.test_flow_batches import FlowBase
from apps.invoices.models import Invoice
from apps.lead.models import Adjustment, Enrollment


def D(value):
    return Decimal(str(value))


class JrpPriceTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.python.jrp_amount = 90000
        self.python.save()

    def _post(self, lead, **body):
        body = {'course': self.python.id, 'enrollment_date': self.today.isoformat(), **body}
        return self.client.post(f'/api/leads/{lead.id}/enrollments/', body, format='json')

    def test_jrp_takes_the_jrp_price(self):
        data = self._ok(self._post(self._lead(), join_type='jrp'), 201)
        self.assertEqual(D(data['listed_fee']), D(90000))
        # Left out, the total is the listed fee less discounts.
        self.assertEqual(D(data['agreed_amount']), D(90000))
        self.assertEqual(data['join_type'], 'jrp')

    def test_normal_takes_the_full_amount(self):
        data = self._ok(self._post(self._lead(), standard_discount='2000'), 201)
        self.assertEqual(D(data['listed_fee']), D(30000))
        self.assertEqual(D(data['agreed_amount']), D(28000))
        self.assertEqual(data['join_type'], 'normal')

    def test_lead_join_type_is_the_default(self):
        lead = self._lead()
        lead.join_type = 'jrp'
        lead.save()
        data = self._ok(self._post(lead), 201)
        self.assertEqual(data['join_type'], 'jrp')
        self.assertEqual(D(data['listed_fee']), D(90000))

    def test_course_without_jrp_price_refuses_jrp(self):
        self._refused(self._post(self._lead(), course=self.java.id, join_type='jrp'), 'no JRP price')

    def test_jrp_total_cannot_go_above_jrp_price(self):
        self._refused(self._post(self._lead(), join_type='jrp', agreed_amount='95000'), "can't be more than")

    def test_join_type_fixed_after_confirm(self):
        enrollment = self._student(self._batch('B1'))
        response = self.client.patch(self._url(enrollment), {'join_type': 'jrp'}, format='json')
        self._refused(response, 'fixed')

    def test_course_api_takes_jrp_amount(self):
        data = self._ok(self.client.patch(f'/api/courses/{self.java.id}/', {'jrp_amount': '60000'}, format='json'))
        self.assertEqual(D(data['jrp_amount']), D(60000))
        self._refused(self.client.patch(f'/api/courses/{self.java.id}/', {'jrp_amount': '-1'}, format='json'), 'below 0')


class RepeatTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.b14 = self._batch('Batch 14', seats=5)
        self.b15 = self._batch('Batch 15', seats=5)
        self.first = self._student(self.b14, paid='10000')

    def test_repeat_seat_has_no_fee_and_money_stays_home(self):
        data = self._ok(self._act(self.first, 'repeat', batch=self.b15.id), 201)
        repeat = Enrollment.objects.get(pk=data['id'])
        self.assertEqual(repeat.repeat_of_id, self.first.id)
        self.assertEqual(repeat.status, 'confirmed')
        self.assertEqual(repeat.current_batch_id, self.b15.id)
        self.assertEqual(repeat.agreed_amount, 0)
        self.assertFalse(Invoice.objects.filter(enrollment=repeat).exists())
        # The first enrollment still sits in its batch and still owes.
        self.first.refresh_from_db()
        self.assertEqual(self.first.current_batch_id, self.b14.id)
        self.assertEqual(self.first.remaining_amount, D(20000))
        self.assertEqual([r['id'] for r in self._detail(self.first)['repeats']], [repeat.id])

        roster = self._roster(self.b15)
        row = roster['seated'][0]
        self.assertEqual(row['section'], 'repeat')
        self.assertEqual(row['home_enrollment'], self.first.id)
        self.assertEqual(row['home_batch_name'], 'Batch 14')
        self.assertEqual(D(row['money']['paid']), D(10000))
        self.assertEqual(D(row['money']['due']), D(20000))
        # Batch money: the repeat seat is not a paying student of Batch 15.
        self.assertEqual(self._money(self.b15)['figures']['students'], 0)
        self.assertEqual(self._roster(self.b14)['seated'][0]['section'], 'students')

    def test_no_payment_or_money_entry_on_a_repeat_seat(self):
        repeat = Enrollment.objects.get(pk=self._ok(self._act(self.first, 'repeat', batch=self.b15.id), 201)['id'])
        response = self.client.post(
            self._url(repeat, 'payments/'), {'amount': '1000', 'payment_method': 'cash', 'status': 'successful',
                                             'payment_date': '2026-12-01T10:00:00Z'}, format='json',
        )
        self._refused(response, 'repeat seat')
        response = self.client.post(
            self._url(repeat, 'adjustments/'), {'kind': 'discount', 'amount': '100', 'reason': 'x'}, format='json',
        )
        self._refused(response, 'repeat seat')

    def test_repeat_refusals(self):
        self._refused(self._act(self.first, 'repeat', batch=self.b14.id), 'already has an enrollment')
        java = self._batch('Java 1', course=self.java)
        self._refused(self._act(self.first, 'repeat', batch=java.id), 'another course')

    def test_course_check_suggests_repeat(self):
        lead_id = self.first.lead_id
        data = self._ok(self.client.get(f'/api/leads/{lead_id}/enrollments/course-check/?course={self.python.id}'))
        self.assertEqual(data['suggest'], 'repeat')
        self.assertEqual(data['enrollments'][0]['id'], self.first.id)
        data = self._ok(self.client.get(f'/api/leads/{lead_id}/enrollments/course-check/?course={self.java.id}'))
        self.assertEqual(data['suggest'], 'new')

    def test_cancelling_a_repeat_frees_its_seat_only(self):
        repeat = Enrollment.objects.get(pk=self._ok(self._act(self.first, 'repeat', batch=self.b15.id), 201)['id'])
        self._ok(self._act(repeat, 'cancel', reason='Not coming'))
        self.assertEqual(self._roster(self.b15)['seated'], [])
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, 'confirmed')


class ChangeCourseTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.py14 = self._batch('Python 14', seats=5)
        self.java1 = self._batch('Java 1', seats=5, course=self.java)
        self.mern = self._course('MERN', 30000, jrp=90000)
        self.mern10 = self._batch('MERN 10', seats=5, course=self.mern)

    def _course(self, name, price, jrp=None):
        from apps.course.models import Course

        return Course.objects.create(name=name, full_amount=price, jrp_amount=jrp)

    def _change(self, enrollment, course, batch=None, **body):
        body = {'course': course.id, 'reason': 'Wants another course', **body}
        if batch is not None:
            body['batch'] = batch.id
        return self._act(enrollment, 'change-course', **body)

    def test_paid_stays_and_counts_toward_new_course(self):
        old = self._student(self.py14, paid='10000')
        preview = self._ok(self.client.get(self._url(old, f'change-course-preview/?course={self.mern.id}')))
        self.assertEqual(D(preview['credit']), D(10000))
        self.assertEqual(D(preview['left_to_pay']), D(20000))
        self.assertEqual(D(preview['moved_out']), D(20000))

        data = self._ok(self._change(old, self.mern, self.mern10), 201)
        new = Enrollment.objects.get(pk=data['id'])
        self.assertEqual(new.changed_from_id, old.id)
        self.assertEqual(new.status, 'confirmed')
        self.assertEqual(new.current_batch_id, self.mern10.id)
        self.assertEqual(new.credits_total, D(10000))
        self.assertEqual(new.remaining_amount, D(20000))
        self.assertEqual(D(data['credits_total']), D(10000))
        self.assertEqual(data['changed_from_course_name'], 'Python')

        old.refresh_from_db()
        self.assertEqual(old.status, 'transferred')
        self.assertIsNone(old.current_batch_id)
        self.assertEqual(old.remaining_amount, 0)
        self.assertEqual(old.moved_out_total, D(20000))
        self.assertEqual(self._detail(old)['changed_to']['id'], new.id)

        # The 10000 stays counted on Python 14; MERN 10 expects the other 20000.
        self.assertEqual(D(self._money(self.py14)['figures']['collected']), D(10000))
        mern_money = self._money(self.mern10)['figures']
        self.assertEqual(D(mern_money['fees']), D(20000))
        self.assertEqual(D(mern_money['owed']), D(20000))
        changed = self._roster(self.py14)['changed_course']
        self.assertEqual(changed[0]['to_course'], 'MERN')
        row = self._roster(self.mern10)['seated'][0]
        self.assertEqual(D(row['money']['credit']), D(10000))
        self.assertEqual(row['credit_from_course'], 'Python')

        # Paying the rest works, and no more than the rest.
        pay = {'payment_method': 'cash', 'status': 'successful', 'payment_date': '2026-12-01T10:00:00Z'}
        self._refused(self.client.post(self._url(new, 'payments/'), {**pay, 'amount': '20001'}, format='json'),
                      'more than what is left')
        self._ok(self.client.post(self._url(new, 'payments/'), {**pay, 'amount': '20000'}, format='json'), 201)
        new.refresh_from_db()
        self.assertTrue(new.is_full_paid)

    def test_overpaid_extra_stays_on_old_course(self):
        old = self._student(self.py14, paid='25000')
        data = self._ok(self._change(old, self.java, self.java1), 201)
        new = Enrollment.objects.get(pk=data['id'])
        self.assertEqual(new.credits_total, D(20000))
        self.assertEqual(new.remaining_amount, 0)
        old.refresh_from_db()
        # We owe the student the 5000 beyond the new fee, on the old course.
        self.assertEqual(old.remaining_amount, D(-5000))

    def test_jrp_and_discounts_on_the_new_course(self):
        old = self._student(self.py14, paid='10000')
        data = self._ok(self._change(old, self.mern, self.mern10, join_type='jrp', standard_discount='5000'), 201)
        self.assertEqual(D(data['listed_fee']), D(90000))
        self.assertEqual(D(data['agreed_amount']), D(85000))
        self.assertEqual(D(data['remaining_amount']), D(75000))
        self.assertEqual(data['join_type'], 'jrp')
        self._refused(self._change(Enrollment.objects.get(pk=data['id']), self.java, join_type='jrp'), 'no JRP price')

    def test_nothing_paid_changes_without_payment(self):
        from apps.lead.models import Payment

        enrollment = self._student(self.py14, paid='1000')
        payment = Payment.objects.get(enrollment=enrollment)
        self._ok(self._act(enrollment, f'payments/{payment.id}/void', reason='Typed on the wrong student'))
        data = self._ok(self._change(enrollment, self.java), 201)
        self.assertEqual(D(data['credits_total']), D(0))
        self.assertEqual(D(data['remaining_amount']), D(20000))
        self.assertIsNone(data['current_batch'])
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.remaining_amount, 0)

    def test_refusals(self):
        old = self._student(self.py14, paid='5000')
        self._refused(self._change(old, self.python), 'already take this course')
        self._refused(self._act(old, 'change-course', course=self.java.id), 'reason')
        self._refused(self._change(old, self.java, self.mern10), 'another course')
        other = self._student(self._batch('Java 2', course=self.java), lead=old.lead, paid='1000')
        self._refused(self._change(old, self.java), 'already has an enrollment in Java')
        repeat = Enrollment.objects.get(
            pk=self._ok(self._act(old, 'repeat', batch=self._batch('Python 15').id), 201)['id'])
        self._refused(self._change(repeat, self.mern), 'repeat seat')
        self.assertTrue(other.pk)

    def test_repeat_seats_end_with_the_old_course(self):
        old = self._student(self.py14, paid='5000')
        py15 = self._batch('Python 15')
        repeat = Enrollment.objects.get(pk=self._ok(self._act(old, 'repeat', batch=py15.id), 201)['id'])
        self._ok(self._change(old, self.java), 201)
        repeat.refresh_from_db()
        self.assertEqual(repeat.status, 'cancelled')
        self.assertEqual(self._roster(py15)['seated'], [])

    def test_course_change_entries_are_not_made_by_hand(self):
        old = self._student(self.py14, paid='5000')
        response = self.client.post(
            self._url(old, 'adjustments/'), {'kind': 'credit', 'amount': '100', 'reason': 'x'}, format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Adjustment.objects.filter(kind='credit').exists())

    def test_agent_sales_count_the_first_course_only(self):
        old = self._student(self.py14, paid='10000')
        self._ok(self._change(old, self.java, self.java1), 201)
        data = self._ok(self.client.get('/api/reports/agents/'))
        self.assertEqual(sum(row['sales'] for row in data['results']), 1)
