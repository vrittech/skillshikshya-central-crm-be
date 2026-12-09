"""A batch runs in one or more shifts (time slots); each student sits in one."""
from datetime import time

from apps.course.models import Batch, BatchShift
from apps.course.test_flow_batches import FlowBase


class BatchShiftTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.morning = Batch.objects.create(name='Morning', start_time=time(7), end_time=time(9))
        self.evening = Batch.objects.create(name='Evening', start_time=time(17), end_time=time(19))
        self.batch = self._batch('Python 14', seats=5)
        self._ok(self.client.patch(
            self._batch_url(self.batch), {'shift_ids': [self.morning.id, self.evening.id]}, format='json',
        ))
        self.batch.refresh_from_db()
        self.m, self.e = (BatchShift.objects.get(course_batch=self.batch, shift=s) for s in (self.morning, self.evening))

    def _student_in(self, shift):
        enrollment = self._enroll(self.batch)
        self._ok(self.client.patch(self._url(enrollment), {'shift': shift.id}, format='json'))
        self._ok(self._confirm(enrollment))
        enrollment.refresh_from_db()
        return enrollment

    def test_a_batch_lists_its_shifts_first_one_is_the_batch_shift(self):
        data = self.client.get(self._batch_url(self.batch)).data
        self.assertEqual([s['name'] for s in data['shifts']], ['Morning', 'Evening'])
        self.assertEqual(self.batch.batch_id, self.morning.id)

    def test_old_single_shift_field_still_works(self):
        other = self._batch('Python 15')
        self._ok(self.client.patch(self._batch_url(other), {'batch': self.evening.id}, format='json'))
        self.assertEqual(list(other.shifts.values_list('shift', flat=True)), [self.evening.id])

    def test_confirm_seats_the_student_in_the_shift_picked(self):
        student = self._student_in(self.e)
        self.assertEqual((student.current_batch_id, student.shift_id), (self.batch.id, self.e.id))
        roster = self._roster(self.batch)['seated']
        self.assertEqual(roster[0]['shift_name'], 'Evening')
        self.assertEqual(self.client.get(self._batch_url(self.batch)).data['shifts'][1]['students'], 1)

    def test_no_shift_picked_with_two_shifts_stops_confirm(self):
        enrollment = self._enroll(self.batch)
        self._refused(self._confirm(enrollment), 'Pick the shift')

    def test_a_batch_with_one_shift_picks_it(self):
        other = self._batch('Python 16')
        self._ok(self.client.patch(self._batch_url(other), {'shift_ids': [self.evening.id]}, format='json'))
        student = self._student(other)
        self.assertEqual(student.shift.shift_id, self.evening.id)

    def test_a_shift_of_another_batch_is_refused(self):
        other = self._batch('Python 17')
        self._ok(self.client.patch(self._batch_url(other), {'shift_ids': [self.evening.id]}, format='json'))
        enrollment = self._enroll(self.batch)
        response = self.client.patch(self._url(enrollment), {'shift': other.shifts.get().id}, format='json')
        self._refused(response, 'Pick a shift of the chosen batch')

    def test_change_shift_writes_history(self):
        student = self._student_in(self.m)
        self._refused(self._act(student, 'change-shift', shift=self.e.id), 'Give a reason')
        self._ok(self._act(student, 'change-shift', shift=self.e.id, reason='Works mornings'))
        student.refresh_from_db()
        self.assertEqual(student.shift_id, self.e.id)
        row = student.history.get(action='change_shift')
        self.assertEqual((row.before, row.after), ({'shift': 'Morning'}, {'shift': 'Evening'}))
        self._refused(self.client.patch(self._url(student), {'shift': self.m.id}, format='json'), 'Use Change shift')

    def test_move_to_a_batch_needs_its_shift(self):
        student = self._student_in(self.m)
        other = self._batch('Python 18')
        self._ok(self.client.patch(
            self._batch_url(other), {'shift_ids': [self.morning.id, self.evening.id]}, format='json',
        ))
        self._refused(self._act(student, 'move', batch=other.id, reason='Swap'), 'Pick the shift')
        target = other.shifts.get(shift=self.evening)
        self._ok(self._act(student, 'move', batch=other.id, shift=target.id, reason='Swap'))
        student.refresh_from_db()
        self.assertEqual((student.current_batch_id, student.shift_id), (other.id, target.id))

    def test_a_shift_with_students_cannot_be_removed(self):
        self._student_in(self.e)
        response = self.client.patch(self._batch_url(self.batch), {'shift_ids': [self.morning.id]}, format='json')
        self._refused(response, 'Students are in the Evening shift')
        self._ok(self.client.patch(self._batch_url(self.batch), {'shift_ids': [self.evening.id]}, format='json'))
        self.assertEqual(list(self.batch.shifts.values_list('shift', flat=True)), [self.evening.id])

    def test_pause_frees_the_shift_and_resume_picks_again(self):
        student = self._student_in(self.e)
        self._ok(self._act(student, 'pause', reason='Exams'))
        student.refresh_from_db()
        self.assertIsNone(student.shift_id)
        self._ok(self._act(student, 'resume', batch=self.batch.id, shift=self.m.id, reason='Back'))
        student.refresh_from_db()
        self.assertEqual(student.shift_id, self.m.id)

    def test_emails_and_fee_page_show_the_students_shift(self):
        from apps.lead.emails import batch_rows

        student = self._student_in(self.e)
        self.assertEqual(dict(batch_rows(student))['Class time'], 'Evening, 5:00 PM – 7:00 PM')
