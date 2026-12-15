"""The batch sheet (apps/course/sheet.py): the batch laid out like the team's
spreadsheet, with fees, what is paid and left, a paid status, how each student
studies, and the newest call note."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.course.sheet import paid_status, study_mode
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.lead.models import Lead, LeadCall


class PaidStatusTests(FlowBase):
    def test_paid_status_from_what_is_paid_and_left(self):
        d = Decimal
        self.assertEqual(paid_status(d('25000'), d('0')), 'full')
        self.assertEqual(paid_status(d('15000'), d('10000')), 'above_half')
        self.assertEqual(paid_status(d('12500'), d('12500')), 'half')
        self.assertEqual(paid_status(d('10000'), d('14000')), 'below_half')
        self.assertEqual(paid_status(d('0'), d('25000')), 'unpaid')

    def test_study_mode_however_the_form_wrote_it(self):
        def mode(text):
            return study_mode(Lead(custom_data={'preferred_learning_mode': text}))

        self.assertEqual(mode('On Office. (Sankhamul Kathmandu)'), 'Office')
        self.assertEqual(mode('Online Live. (Same Live training via Meet, Zoom )'), 'Online')
        self.assertEqual(mode('Hybrid (Online and Offline Both)'), 'Hybrid')
        self.assertEqual(mode('physical'), 'Office')
        self.assertEqual(study_mode(Lead(custom_data={})), '')


class BatchSheetTests(FlowBase):
    def _sheet(self, batch):
        return self._ok(self.client.get(self._batch_url(batch, 'sheet/')))

    def test_one_row_per_student_with_money_mode_and_the_newest_note(self):
        nov = self._batch('Python Nov', seats=5)
        ram = self._student(nov, paid='30000')
        sita = self._student(nov, paid='10000')
        Lead.objects.filter(pk=sita.lead_id).update(
            custom_data={'preferred_learning_mode': 'Hybrid (Online and Offline Both)'}, address='Imadol',
        )
        now = timezone.now()
        LeadCall.objects.create(lead_id=sita.lead_id, call_timestamp=now - timedelta(days=3), caller='Mina',
                                notes='call not received')
        LeadCall.objects.create(lead_id=sita.lead_id, call_timestamp=now - timedelta(days=1), caller='Mina',
                                notes='classes going well')
        LeadCall.objects.create(lead_id=sita.lead_id, call_timestamp=now, caller='Mina', notes='')

        sheet = self._sheet(nov)
        self.assertTrue(sheet['sees_money'])
        rows = {r['enrollment']: r for r in sheet['students']}
        self.assertEqual((rows[ram.id]['paid_status'], rows[ram.id]['left']), ('full', '0.00'))
        s = rows[sita.id]
        self.assertEqual((s['paid'], s['left'], s['paid_status'], s['paid_status_display']),
                         ('10000.00', '20000.00', 'below_half', 'Below Half'))
        self.assertEqual((s['mode'], s['address'], s['note'], s['note_by']),
                         ('Hybrid', 'Imadol', 'classes going well', 'Mina'))
        self.assertEqual(s['email'], sita.lead.email)
        totals = sheet['totals']
        self.assertEqual((totals['count'], totals['paid'], totals['left']), (2, '40000.00', '20000.00'))
        self.assertEqual(totals['by_status']['full'], 1)
        self.assertEqual(sheet['repeat'], [])

    def test_a_student_from_another_batch_is_listed_apart_and_left_out_of_the_totals(self):
        nov, dec = self._batch('Python Nov', seats=5), self._batch('Python Dec', seats=5)
        mover = self._student(nov, paid='30000')
        stayer = self._student(dec, paid='5000')
        self._ok(self._act(mover, 'move', batch=dec.id, reason='Evening suits him'))

        sheet = self._sheet(dec)
        self.assertEqual([r['enrollment'] for r in sheet['students']], [stayer.id])
        self.assertEqual([(r['enrollment'], r['from_batch_name']) for r in sheet['repeat']],
                         [(mover.id, 'Python Nov')])
        self.assertEqual((sheet['totals']['count'], sheet['totals']['paid']), (1, '5000.00'))

    def test_money_shows_only_with_the_right_to_see_payments(self):
        nov = self._batch('Python Nov', seats=5)
        self._student(nov, paid='10000')
        from django.contrib.auth import get_user_model

        clerk = give_rights(
            get_user_model().objects.create_user(email='sheet-clerk@test.com', name='Clerk', password='x'),
            'course.view_coursebatch',
        )
        self._as(clerk)
        sheet = self._sheet(nov)
        self.assertFalse(sheet['sees_money'])
        self.assertNotIn('paid', sheet['students'][0])
        self.assertNotIn('paid', sheet['totals'])


class ByCourseTests(FlowBase):
    def test_each_course_with_its_batches_and_students_and_courses_with_batches_first(self):
        nov = self._batch('Python Nov', seats=5)
        self._batch('Python Jan', seats=5, status='upcoming', started=-20)
        self._student(nov)
        self._student(nov)
        rows = self._ok(self.client.get('/api/course-batches/by-course/'))
        self.assertEqual([r['name'] for r in rows], ['Python', 'Java'])
        python = rows[0]
        self.assertEqual((python['batches'], python['running'], python['upcoming'], python['students']), (2, 1, 1, 2))
        self.assertEqual(python['next_start'], self.today + timedelta(days=20))
        self.assertEqual((rows[1]['batches'], rows[1]['students']), (0, 0))
