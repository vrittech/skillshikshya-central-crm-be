"""A student added by hand joins a batch: Enroll on the student makes their lead first."""
from apps.course.models import CourseBatch
from apps.global_config.models import EmailLog
from apps.lead.models import Enrollment, Lead
from apps.lead.test_flow_money import MoneyFlowBase
from apps.student.models import Student


class StudentBatchTests(MoneyFlowBase):
    def add_student(self, **extra):
        body = {'full_name': 'Hand Added', 'phone': '9800000111', 'email': 'hand@example.com', **extra}
        response = self.client.post('/api/students/', body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return Student.objects.get(pk=response.data['id'])

    def enroll(self, student, batch=None, paid='5000', **extra):
        body = {
            'course': self.course.id, 'batch': (batch or self.batch).id, 'enrollment_date': str(self.today),
            'standard_discount': '0', 'additional_discount': '0', 'agreed_amount': '30000', **extra,
        }
        if paid:
            body['first_payment'] = {'amount': paid, 'payment_method': 'cash'}
        return self.client.post(f'/api/students/{student.id}/enroll/', body, format='json')

    def test_a_hand_added_student_gets_a_lead_and_a_seat(self):
        student = self.add_student()
        self.assertIsNone(student.lead_id)
        response = self.enroll(student)
        self.assertEqual(response.status_code, 201, response.data)
        student.refresh_from_db()
        lead = Lead.objects.get(pk=student.lead_id)
        self.assertEqual((lead.full_name, lead.phone, lead.email), ('Hand Added', '9800000111', 'hand@example.com'))
        self.assertTrue(lead.is_converted)
        enrollment = Enrollment.objects.get(pk=response.data['id'])
        self.assertEqual(enrollment.status, Enrollment.Status.CONFIRMED)
        self.assertEqual(enrollment.student_id, student.id)
        self.assertEqual(enrollment.current_batch_id, self.batch.id)
        self.assertEqual(Student.objects.count(), 1)
        self.assertFalse(EmailLog.objects.filter(kind=EmailLog.Kind.LEAD_ASSIGNED).exists())

    def test_a_refused_enroll_keeps_no_lead(self):
        student = self.add_student()
        response = self.enroll(student, paid=None)
        self.assertEqual(response.status_code, 400, response.data)
        student.refresh_from_db()
        self.assertIsNone(student.lead_id)
        self.assertFalse(Lead.objects.exists())
        self.assertFalse(Enrollment.objects.exists())

    def test_a_student_with_a_lead_uses_it(self):
        student = self.add_student()
        self.assertEqual(self.enroll(student).status_code, 201)
        lead_id = Student.objects.get(pk=student.pk).lead_id
        other = CourseBatch.objects.create(
            name='Python Dec', course=self.course, capacity=10, status='upcoming', branch=self.ktm,
        )
        response = self.enroll(student, batch=other)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Lead.objects.count(), 1)
        self.assertEqual(Enrollment.objects.filter(lead_id=lead_id, student=student).count(), 2)

    def test_pending_only_saves_the_enrollment(self):
        student = self.add_student()
        response = self.enroll(student, paid=None, pending=True)
        self.assertEqual(response.status_code, 201, response.data)
        enrollment = Enrollment.objects.get(pk=response.data['id'])
        self.assertEqual(enrollment.status, Enrollment.Status.PENDING)
        self.assertEqual(enrollment.lead_id, Student.objects.get(pk=student.pk).lead_id)

    def test_the_student_then_changes_batch(self):
        student = self.add_student()
        enrollment = Enrollment.objects.get(pk=self.enroll(student).data['id'])
        other = CourseBatch.objects.create(
            name='Python Dec', course=self.course, capacity=10, status='upcoming', branch=self.ktm,
        )
        response = self.client.post(
            self.url(enrollment, 'move/'), {'batch': other.id, 'reason': 'Evening suits them'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.current_batch_id, other.id)

    def test_needs_the_enrollment_rights(self):
        student = self.add_student()
        self.client.force_authenticate(self.role_user('Trainer'))
        self.assertEqual(self.enroll(student).status_code, 403)
        self.assertIsNone(Student.objects.get(pk=student.pk).lead_id)
