"""Mentor payments for course batches (requirement 11): external mentors paid in
parts at a rate per session, internal mentors' sessions counted, and both in
batch profit."""
from datetime import timedelta
from decimal import Decimal

from apps.account.models import User
from apps.course.delete_batch import batch_delete_counts, delete_batch
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.lead.models import Mentor, MentorPayment
from apps.workspace.models import Workspace

URL = '/api/mentor-payments/'


def D(value):
    return Decimal(str(value))


class MentorPaymentBase(FlowBase):
    def setUp(self):
        super().setUp()
        self.batch = self._batch('Python B1', started=10)
        self.prakash = Mentor.objects.create(name='External One', rate_per_session=D('1000'))
        self.anjush = Mentor.objects.create(name='External Two', rate_per_session=D('1600'))
        self.dhiraj = Mentor.objects.create(name='Internal One', in_house=True)

    def _pay(self, expect=201, **body):
        body.setdefault('course_batch', self.batch.id)
        response = self.client.post(URL, body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def _money(self, batch=None):
        response = self.client.get(f'/api/course-batches/{(batch or self.batch).id}/money/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data


class ExternalMentorTests(MentorPaymentBase):
    def test_a_part_is_sessions_times_the_mentors_rate_and_falls_due_after_20_days_each(self):
        first = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        self.assertEqual((first['rate'], first['amount']), ('1000.00', '20000.00'))
        self.assertEqual(first['status'], 'to_pay')
        self.assertFalse(first['internal'])
        self.assertEqual(first['part_display'], '1st payment')
        self.assertEqual(first['due_on'], (self.batch.start_date + timedelta(days=20)).isoformat())

        second = self._pay(mentor=self.prakash.id, part=2, sessions=D('6.5'), rate=1200)
        self.assertEqual(second['amount'], '7800.00')
        self.assertEqual(second['due_on'], (self.batch.start_date + timedelta(days=40)).isoformat())

        # A typed amount wins (the sheet has 10437 for a part).
        typed = self._pay(mentor=self.anjush.id, part=1, sessions=7, amount='10437')
        self.assertEqual(typed['amount'], '10437.00')

    def test_one_part_each_and_an_amount_or_sessions_are_needed(self):
        self._pay(mentor=self.prakash.id, part=1, sessions=20)
        again = self._pay(400, mentor=self.prakash.id, part=1, sessions=10)
        self.assertIn('already has a 1st payment', str(again['part']))
        no_rate = Mentor.objects.create(name='No rate')
        missing = self._pay(400, mentor=no_rate.id, sessions=10)
        self.assertIn('Give the amount', str(missing['amount']))
        self.assertEqual(self._pay(400, mentor=self.prakash.id, sessions=-1)['sessions'], ["Sessions can't be below 0."])

    def test_paid_and_back_to_pay(self):
        row = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        paid = self.client.patch(f"{URL}{row['id']}/", {'status': 'paid'}, format='json').data
        self.assertEqual((paid['status'], paid['paid_on']), ('paid', self.today.isoformat()))
        refused = self.client.delete(f"{URL}{row['id']}/")
        self.assertEqual(refused.status_code, 400)
        back = self.client.patch(f"{URL}{row['id']}/", {'status': 'to_pay'}, format='json').data
        self.assertEqual((back['status'], back['paid_on']), ('to_pay', None))
        counted = self.client.patch(f"{URL}{row['id']}/", {'status': 'counted'}, format='json')
        self.assertEqual(counted.status_code, 400)
        self.assertEqual(self.client.delete(f"{URL}{row['id']}/").status_code, 204)

    def test_editing_sessions_works_the_amount_out_again_and_batch_and_mentor_stay(self):
        row = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        edited = self.client.patch(f"{URL}{row['id']}/", {'sessions': 15}, format='json').data
        self.assertEqual(edited['amount'], '15000.00')
        other = self._batch('Python B2')
        moved = self.client.patch(f"{URL}{row['id']}/", {'course_batch': other.id}, format='json')
        self.assertEqual(moved.status_code, 400)

    def test_mark_paid_marks_to_pay_rows_and_says_what_it_skipped(self):
        one = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        two = self._pay(mentor=self.anjush.id, part=1, sessions=10)
        counted = self._pay(mentor=self.dhiraj.id, sessions=10, rate=1450)
        day = self.today - timedelta(days=2)
        reply = self.client.post(
            f'{URL}mark-paid/', {'ids': [one['id'], two['id'], counted['id'], 999999], 'paid_on': day.isoformat()},
            format='json',
        ).data
        self.assertEqual(reply['marked'], 2)
        self.assertEqual({s['id'] for s in reply['skipped']}, {counted['id'], 999999})
        self.assertEqual(
            set(MentorPayment.objects.filter(status='paid').values_list('paid_on', flat=True)), {day},
        )
        again = self.client.post(f'{URL}mark-paid/', {'ids': [one['id']]}, format='json').data
        self.assertEqual((again['marked'], again['skipped'][0]['reason']), (0, 'Already paid.'))


class InternalMentorTests(MentorPaymentBase):
    def test_sessions_are_counted_at_the_external_average_when_they_have_no_rate(self):
        row = self._pay(mentor=self.dhiraj.id, sessions=15)
        # (1000 + 1600) / 2
        self.assertEqual((row['rate'], row['amount']), ('1300.00', '19500.00'))
        self.assertEqual((row['status'], row['internal']), ('counted', True))
        own = Mentor.objects.create(name='Internal Two', in_house=True, rate_per_session=1450)
        self.assertEqual(self._pay(mentor=own.id, sessions=10)['amount'], '14500.00')

    def test_they_are_never_to_pay_or_paid(self):
        refused = self._pay(400, mentor=self.dhiraj.id, sessions=10, status='to_pay')
        self.assertIn('only counted', str(refused['status']))
        row = self._pay(mentor=self.dhiraj.id, sessions=10)
        paid = self.client.patch(f"{URL}{row['id']}/", {'status': 'paid'}, format='json')
        self.assertEqual(paid.status_code, 400)


class BatchProfitTests(MentorPaymentBase):
    def test_every_mentor_payment_is_a_cost_of_the_batch(self):
        before = self._money()['figures']
        self.assertEqual(D(before['costs']), D(0))
        self.client.post(
            f'/api/course-batches/{self.batch.id}/costs/',
            {'kind': 'venue', 'amount': '5000', 'spent_on': self.today.isoformat()}, format='json',
        )
        paid = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        self.client.patch(f"{URL}{paid['id']}/", {'status': 'paid'}, format='json')
        self._pay(mentor=self.prakash.id, part=2, sessions=10)
        self._pay(mentor=self.dhiraj.id, sessions=10, rate=1450)

        data = self._money()
        self.assertEqual(D(data['figures']['costs']), D('5000') + D('20000') + D('10000') + D('14500'))
        self.assertEqual(D(data['figures']['profit']), D(data['figures']['collected']) - D('49500'))
        self.assertEqual(data['cost_split'], {'batch_costs': '5000.00', 'mentor_payments': '44500.00'})
        self.assertEqual(
            data['mentor_totals'],
            {'paid': '20000.00', 'to_pay': '10000.00', 'counted': '14500.00', 'total': '44500.00'},
        )
        self.assertEqual(len(data['mentor_payments']), 3)

        report = self.client.get('/api/reports/batch-profit/').data
        row = next(r for r in report['results'] if r['batch'] == self.batch.id)
        self.assertEqual((D(row['costs']), D(row['mentor_costs'])), (D('49500'), D('44500')))
        self.assertEqual(D(report['summary']['mentor_costs']), D('44500'))

    def test_deleting_the_batch_takes_its_mentor_payments(self):
        self._pay(mentor=self.prakash.id, part=1, sessions=20)
        self.assertEqual(batch_delete_counts(self.batch)['mentor_payments'], 1)
        delete_batch(self.batch)
        self.assertFalse(MentorPayment._base_manager.exists())


class SummaryAndMentorTests(MentorPaymentBase):
    def test_the_month_summary_adds_up_per_mentor(self):
        one = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        self.client.post(f'{URL}mark-paid/', {'ids': [one['id']], 'paid_on': '2026-12-22'}, format='json')
        self._pay(mentor=self.prakash.id, part=2, sessions=10, due_on='2026-12-28')
        self._pay(mentor=self.dhiraj.id, sessions=10, due_on='2026-12-01')
        self._pay(mentor=self.anjush.id, part=1, sessions=10, due_on='2026-11-20')

        data = self.client.get(f'{URL}summary/', {'month': '2026-12'}).data
        self.assertEqual(data['average_rate'], '1300.00')
        self.assertEqual(data['totals']['payments'], 3)
        self.assertEqual(
            (data['totals']['paid'], data['totals']['to_pay'], data['totals']['counted']),
            ('20000.00', '10000.00', '13000.00'),
        )
        external, internal = data['by_mentor']
        self.assertEqual((external['mentor'], external['amount'], external['sessions']), (self.prakash.id, '30000.00', '30'))
        self.assertEqual((internal['mentor'], internal['internal']), (self.dhiraj.id, True))
        listed = self.client.get(URL, {'month': '2026-12'}).data
        self.assertEqual(listed['count'], 3)

    def test_mentors_show_their_batch_totals_and_cant_be_deleted_once_used(self):
        self._pay(mentor=self.prakash.id, part=1, sessions=20)
        row = next(m for m in self.client.get('/api/mentors/').data['results'] if m['id'] == self.prakash.id)
        self.assertEqual(
            (row['kind'], row['rate_per_session'], row['batch_payments_count'], row['batch_to_pay_total']),
            ('external', '1000.00', 1, '20000.00'),
        )
        self.assertEqual(self.client.delete(f'/api/mentors/{self.prakash.id}/').status_code, 400)

    def test_a_mentor_of_another_workspace_is_refused(self):
        other = Workspace.objects.create(name='Technical', slug='technical')
        stranger = Mentor._base_manager.create(name='Elsewhere', rate_per_session=1000, workspace=other)
        refused = self.client.post(URL, {'course_batch': self.batch.id, 'mentor': stranger.id, 'sessions': 5}, format='json')
        self.assertEqual(refused.status_code, 400)


class RightsTests(MentorPaymentBase):
    def test_reading_and_writing_need_their_rights(self):
        row = self._pay(mentor=self.prakash.id, part=1, sessions=20)
        user = User.objects.create_user(email='mentor-viewer@test.com', name='Viewer', password='x')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(URL).status_code, 403)
        user = give_rights(user, 'lead.view_mentorpayment')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(URL).status_code, 200)
        self.assertEqual(self.client.get(f'{URL}summary/').status_code, 200)
        self._pay(403, mentor=self.prakash.id, part=2, sessions=5)
        self.assertEqual(self.client.post(f'{URL}mark-paid/', {'ids': [row['id']]}, format='json').status_code, 403)
        user = give_rights(user, 'lead.change_mentorpayment')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.post(f'{URL}mark-paid/', {'ids': [row['id']]}, format='json').data['marked'], 1)
