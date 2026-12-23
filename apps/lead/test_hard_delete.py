"""Hard deletes of a student, a payment and a certificate (apps.lead.hard_delete), through the API."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from apps.course.models import Certificate
from apps.course.test_flow_batches import FlowBase
from apps.global_config.models import EmailLog
from apps.invoices.models import Invoice
from apps.lead.models import Adjustment, Enrollment, EnrollmentHistory, Lead, Payment, Placement
from apps.student.models import Student, StudentDocument


def D(value):
    return Decimal(str(value))


class HardDeleteBase(FlowBase):
    def setUp(self):
        super().setUp()
        self.b14 = self._batch('Batch 14', seats=5)
        self.b15 = self._batch('Batch 15', seats=5)
        self.java1 = self._batch('Java 1', seats=5, course=self.java)

    def _cert(self, enrollment, batch, number='SS-T-1'):
        return Certificate.objects.create(
            number=number, enrollment=enrollment, course_batch=batch, student_name='S', course_name='Python',
            batch_name=batch.name, completed_on=self.today,
        )

    def _clerk(self, *perms):
        user = get_user_model().objects.create_user(email=f'clerk{len(perms)}@test.com', name='Clerk', password='p')
        for perm in perms:
            app, codename = perm.split('.')
            user.user_permissions.add(Permission.objects.get(codename=codename, content_type__app_label=app))
        self._as(get_user_model().objects.get(pk=user.pk))
        return user


class StudentDeleteTests(HardDeleteBase):
    def test_check_then_delete_everything_of_the_student(self):
        python = self._student(self.b14, paid='10000')
        java = self._student(self.java1, lead=python.lead, paid='5000')
        repeat_id = self._ok(self._act(python, 'repeat', batch=self.b15.id), 201)['id']
        self._cert(python, self.b14)
        self._ok(self._act(python, 'adjustments', kind='discount', amount='1000', reason='Early'), 201)
        student = Student.objects.get(pk=python.student_id)
        StudentDocument.objects.create(student=student, document_type='Citizenship', file='https://x.test/a.pdf')

        check = self._ok(self.client.get(f'/api/students/{student.pk}/delete-check/'))
        self.assertEqual(
            {k: check[k] for k in ('student', 'name', 'enrollments', 'payments', 'certificates', 'documents')},
            {'student': student.pk, 'name': student.full_name, 'enrollments': 3, 'payments': 2,
             'certificates': 1, 'documents': 1},
        )
        self.assertEqual(check['money_entries'], 1)
        self.assertGreaterEqual(check['invoices'], 4)
        self.assertGreaterEqual(check['placements'], 3)

        self.assertEqual(self.client.delete(f'/api/students/{student.pk}/').status_code, 204)
        ids = [python.pk, java.pk, repeat_id]
        self.assertFalse(Student._base_manager.filter(pk=student.pk).exists())
        self.assertFalse(Enrollment._base_manager.filter(pk__in=ids).exists())
        for model in (Payment, Invoice, Adjustment, EnrollmentHistory, Placement, Certificate):
            self.assertFalse(model._base_manager.filter(enrollment_id__in=ids).exists(), model.__name__)
        self.assertFalse(StudentDocument._base_manager.filter(student_id=student.pk).exists())
        lead = Lead._base_manager.get(pk=python.lead_id)
        self.assertFalse(lead.is_converted)
        self.assertEqual(self._roster(self.b14)['seated'], [])

    def test_change_course_link_from_another_students_record_is_cleared(self):
        e = self._student(self.b14, paid='10000')
        new_id = self._ok(self._act(e, 'change-course', course=self.java.id, batch=self.java1.id,
                                    reason='Wants Java'), 201)['id']
        # Both belong to this student, so both go.
        self.assertEqual(self.client.delete(f'/api/students/{e.student_id}/').status_code, 204)
        self.assertFalse(Enrollment._base_manager.filter(pk__in=[e.pk, new_id]).exists())

    def test_needs_delete_student(self):
        e = self._student(self.b14, paid='1000')
        self._clerk('student.view_student')
        self.assertEqual(self.client.delete(f'/api/students/{e.student_id}/').status_code, 403)
        self.assertTrue(Student._base_manager.filter(pk=e.student_id).exists())


class PaymentDeleteTests(HardDeleteBase):
    def _url_of(self, payment):
        return self._url(payment.enrollment, f'payments/{payment.pk}/')

    def test_delete_with_reason_removes_receipt_and_notes_history(self):
        e = self._student(self.b14, paid='10000')
        payment = Payment.objects.get(enrollment=e)
        receipt = Invoice.objects.get(payment=payment)
        log = EmailLog.objects.create(to_email='s@test.com', subject='Receipt', invoice=receipt, enrollment=e)
        self.assertEqual(e.remaining_amount, D(20000))

        self._refused(self.client.delete(self._url_of(payment)), 'Give a reason')
        response = self.client.delete(self._url_of(payment), {'reason': 'Typed on the wrong student'}, format='json')
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Payment._base_manager.filter(pk=payment.pk).exists())
        self.assertFalse(Invoice._base_manager.filter(pk=receipt.pk).exists())
        log.refresh_from_db()
        self.assertIsNone(log.invoice_id)
        e.refresh_from_db()
        self.assertEqual(e.remaining_amount, D(30000))
        self.assertFalse(e.is_full_paid)
        row = EnrollmentHistory.objects.filter(enrollment=e, action='delete_payment').get()
        self.assertIn('Typed on the wrong student', row.reason)
        self.assertEqual(row.before['amount'], '10000.00')
        self.assertEqual(row.after['balance'], '30000.00')
        # The fee invoice stays.
        self.assertTrue(Invoice.objects.filter(enrollment=e, type='enrollment').exists())

    def test_reason_in_the_query(self):
        e = self._student(self.b14, paid='10000')
        payment = Payment.objects.get(enrollment=e)
        self.assertEqual(self.client.delete(self._url_of(payment) + '?reason=Duplicate').status_code, 204)

    def test_needs_delete_payment(self):
        e = self._student(self.b14, paid='10000')
        payment = Payment.objects.get(enrollment=e)
        self._clerk('lead.view_payment', 'lead.change_payment')
        response = self.client.delete(self._url_of(payment) + '?reason=x')
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Payment._base_manager.filter(pk=payment.pk).exists())


class CertificateDeleteTests(HardDeleteBase):
    def test_delete_unlinks_emails(self):
        e = self._student(self.b14, paid='10000')
        cert = self._cert(e, self.b14)
        log = EmailLog.objects.create(to_email='s@test.com', subject='Certificate', certificate=cert)
        self.assertEqual(self.client.delete(f'/api/certificates/{cert.pk}/').status_code, 204)
        self.assertFalse(Certificate._base_manager.filter(pk=cert.pk).exists())
        log.refresh_from_db()
        self.assertIsNone(log.certificate_id)
        self.assertTrue(Enrollment.objects.filter(pk=e.pk).exists())

    def test_needs_delete_certificate(self):
        e = self._student(self.b14, paid='10000')
        cert = self._cert(e, self.b14)
        self._clerk('lead.view_enrollment', 'lead.change_enrollment')
        self.assertEqual(self.client.delete(f'/api/certificates/{cert.pk}/').status_code, 403)
        self.assertTrue(Certificate._base_manager.filter(pk=cert.pk).exists())
