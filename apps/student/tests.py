from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from apps.branch.models import Branch
from apps.course.models import Course
from apps.lead.models import Enrollment, Lead
from apps.student.models import Student

User = get_user_model()


class LeadConversionTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='admin@test.com', name='Admin', password='pass', is_staff=True,
        )
        self.client.force_authenticate(self.admin)
        self.lead = Lead.objects.create(
            full_name='Fresh Lead', phone='9800000077',
        )

    def test_student_from_a_lead_is_refused(self):
        # A lead becomes a student only through Confirm enrollment.
        response = self.client.post('/api/students/', {
            'full_name': 'Converted Student',
            'phone': '9800000077',
            'lead': self.lead.id,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Confirm enrollment', str(response.data['lead']))
        self.assertFalse(Student.objects.exists())
        self.lead.refresh_from_db()
        self.assertFalse(self.lead.is_converted)

    def test_standalone_student_does_not_touch_leads(self):
        other_lead = Lead.objects.create(full_name='Untouched', phone='1')
        branch = Branch.objects.create(name='Kathmandu', code='KTM')
        response = self.client.post('/api/students/', {
            'full_name': 'No Lead Student',
            'phone': '9800000080',
            'branch': branch.id,
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        other_lead.refresh_from_db()
        self.assertFalse(other_lead.is_converted)

class NoBranchStudentTests(APITestCase):
    """Students have no branch any more: no moves, no walls, no branch on new rows."""

    def setUp(self):
        from datetime import date

        from django.contrib.auth.models import Group
        from django.utils import timezone

        from apps.course.models import CourseBatch
        from apps.lead import services
        from apps.lead.models import Payment

        self.ktm = Branch.objects.create(name='Kathmandu', code='KTM')
        self.pkr = Branch.objects.create(name='Pokhara', code='PKR')
        self.admin = User.objects.create_user(email='a@test.com', name='Admin', password='x', is_staff=True)
        manager = Group.objects.get(name='Branch Manager')
        self.ktm_manager = User.objects.create_user(email='km@test.com', name='KTM M', password='x', branch=self.ktm)
        self.ktm_manager.groups.add(manager)
        self.pkr_manager = User.objects.create_user(email='pm@test.com', name='PKR M', password='x', branch=self.pkr)
        self.pkr_manager.groups.add(manager)
        self.ktm_desk = User.objects.create_user(email='kd@test.com', name='KTM D', password='x', branch=self.ktm)
        self.ktm_desk.groups.add(Group.objects.get(name='Front Desk'))

        course = Course.objects.create(name='Python', full_amount=30000)
        self.ktm_batch = CourseBatch.objects.create(name='Python KTM', course=course, capacity=5, branch=self.ktm)
        self.pkr_batch = CourseBatch.objects.create(name='Python PKR', course=course, capacity=5, branch=self.pkr)
        self.lead = Lead.objects.create(full_name='Sita', phone='9800000990', branch=self.ktm)
        self.student = Student.objects.create(full_name='Sita', phone='9800000990', branch=self.ktm, lead=self.lead)
        fee = {'enrollment_date': date.today(), 'listed_fee': 30000, 'agreed_amount': 30000}
        self.enrollment = Enrollment.objects.create(
            lead=self.lead, student=self.student, course=course, branch=self.ktm, status='confirmed', **fee,
        )
        services.join_batch(self.enrollment, self.ktm_batch, user=self.admin)
        self.done = Enrollment.objects.create(
            lead=self.lead, student=self.student, course=course, branch=self.ktm, status='completed', **fee,
        )
        self.payment = Payment.objects.create(
            enrollment=self.enrollment, amount=5000, payment_date=timezone.now(),
            payment_method='cash', branch=self.ktm,
        )

    def _enrollment_url(self, action=''):
        return f'/api/leads/{self.lead.id}/enrollments/{self.enrollment.id}/{action}'

    def test_move_branch_routes_are_gone(self):
        self.client.force_authenticate(self.admin)
        url = f'/api/students/{self.student.id}/'
        body = {'branch': self.pkr.id, 'reason': 'Family moved to Pokhara'}
        self.assertEqual(self.client.post(f'{url}move-branch/', body, format='json').status_code, 404)
        self.assertEqual(self.client.get(f'{url}branch-moves/').status_code, 404)
        self.assertEqual(self.client.get('/api/branches/').status_code, 404)
        self.student.refresh_from_db()
        self.assertEqual(self.student.branch, self.ktm)

    def test_a_manager_of_another_branch_works_the_student(self):
        self.client.force_authenticate(self.pkr_manager)
        self.assertEqual(self.client.get(f'/api/students/{self.student.id}/').status_code, 200)
        self.assertEqual(self.client.get(f'/api/leads/{self.lead.id}/').status_code, 200)
        self.assertEqual(self.client.get(self._enrollment_url()).status_code, 200)
        payments = self.client.get(self._enrollment_url('payments/')).data['results']
        self.assertEqual([p['id'] for p in payments], [self.payment.id])
        self.assertEqual(self.client.get('/api/payments/', {'branch_id': self.pkr.id}).data['count'], 1)
        response = self.client.post(
            self._enrollment_url('move/'), {'batch': self.pkr_batch.id, 'reason': 'Closer'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.current_batch, self.pkr_batch)

    def test_branch_is_neither_needed_nor_changed(self):
        self.client.force_authenticate(self.admin)
        url = f'/api/students/{self.student.id}/'
        response = self.client.patch(url, {'branch': self.pkr.id, 'full_name': 'Sita K'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('branch', response.data)
        self.assertNotIn('branch_name', response.data)
        self.client.patch(self._enrollment_url(), {'branch': self.pkr.id}, format='json')
        self.student.refresh_from_db()
        self.enrollment.refresh_from_db()
        self.assertEqual((self.student.full_name, self.student.branch), ('Sita K', self.ktm))
        self.assertEqual(self.enrollment.branch, self.ktm)
        # New students get no branch, whoever adds them.
        self.client.force_authenticate(self.ktm_desk)
        response = self.client.post('/api/students/', {
            'full_name': 'Ram', 'phone': '9800000991', 'branch': self.pkr.id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(Student.objects.get(pk=response.data['id']).branch)
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/students/', {'full_name': 'Hari', 'phone': '9800000992'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(Student.objects.get(pk=response.data['id']).branch)

    def test_a_student_made_from_an_enrollment_has_no_branch(self):
        from datetime import date

        from apps.lead.services import student_for_lead

        lead = Lead.objects.create(full_name='Gita', phone='9800000993', branch=self.ktm)
        enrollment = Enrollment.objects.create(
            lead=lead, course=self.ktm_batch.course, branch=self.pkr, enrollment_date=date.today(),
            listed_fee=30000, agreed_amount=30000,
        )
        student, created = student_for_lead(lead, enrollment=enrollment, user=self.admin)
        self.assertTrue(created)
        self.assertIsNone(student.branch)

    def test_old_moves_stay_but_are_not_shown(self):
        from django.core.exceptions import ValidationError

        from apps.lead.models import EnrollmentHistory
        from apps.student.models import BranchMove

        move = BranchMove.objects.create(
            student=self.student, from_branch=self.ktm, to_branch=self.pkr, reason='Old move', moved_by=self.admin,
        )
        EnrollmentHistory.record(
            enrollment=self.enrollment, action=EnrollmentHistory.Action.MOVE_BRANCH,
            reason='Moved from Kathmandu to Pokhara.', performed_by=self.admin,
            before={'branch': 'Kathmandu'}, after={'branch': 'Pokhara'},
        )
        move.reason = 'Other'
        with self.assertRaises(ValidationError):
            move.save()
        with self.assertRaises(ValidationError):
            move.delete()

        self.client.force_authenticate(self.admin)
        history = self.client.get(self._enrollment_url('history/')).data
        rows = history['results'] if isinstance(history, dict) else history
        self.assertNotIn('move_branch', [r['action'] for r in rows])
        timeline = self.client.get(f'/api/leads/{self.lead.id}/timeline/').data['results']
        self.assertFalse([i for i in timeline if 'Kathmandu to Pokhara' in str(i)])

    def test_an_enrollment_takes_a_batch_of_any_branch(self):
        from datetime import date

        self.client.force_authenticate(self.admin)
        lead = Lead.objects.create(full_name='Gita', phone='9800000994', branch=self.ktm)
        body = {
            'course': self.ktm_batch.course_id, 'enrollment_date': str(date.today()),
            'listed_fee': '30000', 'agreed_amount': '30000', 'batch': self.pkr_batch.id,
        }
        response = self.client.post(f'/api/leads/{lead.id}/enrollments/', body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(Enrollment.objects.get(pk=response.data['id']).branch)
        other = Lead.objects.create(full_name='Hari', phone='9800000995', branch=self.ktm)
        body['branch'] = self.ktm.id  # ignored
        response = self.client.post(f'/api/leads/{other.id}/enrollments/', body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(Enrollment.objects.get(pk=response.data['id']).branch)
