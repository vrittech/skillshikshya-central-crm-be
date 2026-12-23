"""Deleting a course batch removes its enrollments, money, certificates, seat history and lone students."""
from decimal import Decimal

from apps.course.models import BatchCost, Certificate, CourseBatch
from apps.course.test_flow_batches import FlowBase
from apps.invoices.models import Invoice
from apps.lead.models import Adjustment, Enrollment, EnrollmentHistory, Lead, Payment, Placement
from apps.student.models import Student


class DeleteBatchTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.b14 = self._batch('Batch 14', seats=5)
        self.b15 = self._batch('Batch 15', seats=5)
        self.java1 = self._batch('Java 1', seats=5, course=self.java)

    def _delete(self, batch):
        return self.client.delete(self._batch_url(batch))

    def test_everything_of_the_batch_goes(self):
        e = self._student(self.b14, paid='10000')
        Certificate.objects.create(
            number='SS-TEST-1', enrollment=e, course_batch=self.b14, student_name='S', course_name='Python',
            batch_name='Batch 14', completed_on=self.today,
        )
        self._add_cost(self.b14, 'trainer', '5000')
        self._ok(self._act(e, 'adjustments', kind='discount', amount='1000', reason='Early bird'), 201)
        student_id, lead_id = e.student_id, e.lead_id

        check = self._ok(self.client.get(self._batch_url(self.b14, 'delete-check/')))
        self.assertEqual((check['enrollments'], check['students'], check['payments'], check['certificates']),
                         (1, 1, 1, 1))

        self.assertEqual(self._delete(self.b14).status_code, 204)
        self.assertFalse(CourseBatch._base_manager.filter(pk=self.b14.pk).exists())
        self.assertFalse(Enrollment._base_manager.filter(pk=e.pk).exists())
        for model in (Payment, Invoice, Adjustment, EnrollmentHistory, Placement, Certificate):
            self.assertFalse(model._base_manager.filter(enrollment_id=e.pk).exists(), model.__name__)
        self.assertFalse(BatchCost._base_manager.filter(course_batch_id=self.b14.pk).exists())
        self.assertFalse(Student._base_manager.filter(pk=student_id).exists())
        lead = Lead._base_manager.get(pk=lead_id)
        self.assertFalse(lead.is_converted)

    def test_student_with_another_course_stays(self):
        e = self._student(self.b14, paid='10000')
        other = self._student(self.java1, lead=e.lead, paid='5000')
        check = self._ok(self.client.get(self._batch_url(self.b14, 'delete-check/')))
        self.assertEqual((check['students'], check['students_kept']), (0, 1))
        self.assertEqual(self._delete(self.b14).status_code, 204)
        other.refresh_from_db()
        self.assertTrue(Student._base_manager.filter(pk=other.student_id).exists())
        self.assertEqual(Payment._base_manager.filter(enrollment=other).count(), 1)
        self.assertTrue(Lead._base_manager.get(pk=e.lead_id).is_converted)

    def test_moved_in_student_keeps_money_and_loses_only_the_seat_here(self):
        e = self._student(self.b14, paid='10000')
        self._ok(self._act(e, 'move', batch=self.b15.id, reason='Evening suits'))
        check = self._ok(self.client.get(self._batch_url(self.b15, 'delete-check/')))
        self.assertEqual((check['enrollments'], check['moved_through_kept']), (0, 1))
        self.assertEqual(self._delete(self.b15).status_code, 204)
        e.refresh_from_db()
        self.assertIsNone(e.current_batch_id)
        self.assertEqual(e.batch_id, self.b14.id)
        self.assertEqual(Payment._base_manager.filter(enrollment=e).count(), 1)
        self.assertFalse(Placement._base_manager.filter(course_batch_id=self.b15.pk).exists())

    def test_moved_out_student_goes_with_the_money_batch(self):
        e = self._student(self.b14, paid='10000')
        self._ok(self._act(e, 'move', batch=self.b15.id, reason='Evening suits'))
        self.assertEqual(self._delete(self.b14).status_code, 204)
        self.assertFalse(Enrollment._base_manager.filter(pk=e.pk).exists())
        self.assertEqual(self._roster(self.b15)['seated'], [])

    def test_repeat_seats_go_with_their_first_enrollment(self):
        e = self._student(self.b14, paid='10000')
        repeat_id = self._ok(self._act(e, 'repeat', batch=self.b15.id), 201)['id']
        self.assertEqual(self._delete(self.b14).status_code, 204)
        self.assertFalse(Enrollment._base_manager.filter(pk__in=[e.pk, repeat_id]).exists())

    def test_deleting_the_repeat_batch_keeps_the_first_enrollment(self):
        e = self._student(self.b14, paid='10000')
        repeat_id = self._ok(self._act(e, 'repeat', batch=self.b15.id), 201)['id']
        self.assertEqual(self._delete(self.b15).status_code, 204)
        self.assertFalse(Enrollment._base_manager.filter(pk=repeat_id).exists())
        e.refresh_from_db()
        self.assertEqual(e.remaining_amount, Decimal('20000'))
        self.assertTrue(Student._base_manager.filter(pk=e.student_id).exists())

    def test_change_course_link_is_cleared_and_new_course_stays(self):
        e = self._student(self.b14, paid='10000')
        new_id = self._ok(self._act(e, 'change-course', course=self.java.id, batch=self.java1.id,
                                    reason='Wants Java'), 201)['id']
        self.assertEqual(self._delete(self.b14).status_code, 204)
        new = Enrollment._base_manager.get(pk=new_id)
        self.assertIsNone(new.changed_from_id)
        self.assertEqual(new.credits_total, Decimal('10000'))
        self.assertTrue(Student._base_manager.filter(pk=new.student_id).exists())

    def test_empty_batch_deletes(self):
        self.assertEqual(self._delete(self.b15).status_code, 204)
