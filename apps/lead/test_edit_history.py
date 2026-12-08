"""Editing a lead or its student leaves one history item listing every field changed."""
from datetime import date
from unittest import mock

from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.branch.models import Branch
from apps.course.models import Course
from apps.lead.models import Enrollment, EnrollmentHistory, Lead, LeadChange
from apps.student.models import Student
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace


class EditHistoryTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('apps.live.events._group_send')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.b2c = Workspace.objects.get(slug='b2c')
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.admin = User.objects.create_user(
            email='admin@edit.test', name='Admin', password='x', is_staff=True, is_superuser=True,
        )
        with use_workspace(self.b2c.id):
            self.lead = Lead.objects.create(full_name='Sita Rai', phone='9801114444', branch=self.branch)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(self.admin)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = 'b2c'

    def edits(self, kind):
        with use_workspace(self.b2c.id):
            return sorted(
                (c.note, c.from_value, c.to_value, c.changed_by.name)
                for c in LeadChange.objects.filter(lead=self.lead, field=kind)
            )

    def timeline(self):
        return self.client.get(f'/api/leads/{self.lead.pk}/timeline/').data['results']

    def test_lead_edit_is_recorded_field_by_field(self):
        response = self.client.patch(
            f'/api/leads/{self.lead.pk}/',
            {'full_name': 'Sita K. Rai', 'email': 'sita@edit.test', 'visited_office': True, 'phone': '9801114444'},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.edits(LeadChange.Field.EDIT), [
            ('Email', '', 'sita@edit.test', 'Admin'),
            ('Name', 'Sita Rai', 'Sita K. Rai', 'Admin'),
            ('Visited office', 'No', 'Yes', 'Admin'),
        ])
        items = [i for i in self.timeline() if i['title'] == 'Lead details edited']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['by'], 'Admin')
        self.assertEqual(items[0]['before'], {'Email': '', 'Name': 'Sita Rai', 'Visited office': 'No'})
        self.assertEqual(
            items[0]['after'], {'Email': 'sita@edit.test', 'Name': 'Sita K. Rai', 'Visited office': 'Yes'},
        )

    def test_saving_without_changes_records_nothing(self):
        response = self.client.patch(f'/api/leads/{self.lead.pk}/', {'full_name': 'Sita Rai'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.edits(LeadChange.Field.EDIT), [])

    def test_student_edit_goes_on_the_lead_history(self):
        with use_workspace(self.b2c.id):
            student = Student.objects.create(
                full_name='Sita Rai', phone='9801114444', lead=self.lead, branch=self.branch,
            )
        response = self.client.patch(
            f'/api/students/{student.pk}/', {'guardian_name': 'Hari Rai', 'gender': 'female'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.edits(LeadChange.Field.STUDENT_EDIT), [
            ('Gender', '', 'Female', 'Admin'),
            ('Guardian name', '', 'Hari Rai', 'Admin'),
        ])
        titles = [i['title'] for i in self.timeline()]
        self.assertIn('Student details edited', titles)

    def test_editing_does_not_count_as_activity_on_the_list(self):
        before = self.client.get('/api/leads/', {'search': '9801114444'}).data['results'][0]['last_activity_at']
        self.client.patch(f'/api/leads/{self.lead.pk}/', {'notes': 'Typo fixed'}, format='json')
        after = self.client.get('/api/leads/', {'search': '9801114444'}).data['results'][0]['last_activity_at']
        self.assertEqual(before, after)

    def test_recycle_bin_and_back_are_in_the_history(self):
        self.assertEqual(self.client.delete(f'/api/leads/{self.lead.pk}/').status_code, 204)
        self.assertEqual(self.client.post(f'/api/leads/{self.lead.pk}/restore/').status_code, 200)
        titles = [i['title'] for i in self.timeline()]
        self.assertIn('Admin moved the lead to the recycle bin', titles)
        self.assertIn('Admin restored the lead from the recycle bin', titles)

    def test_enrollment_edit_is_one_history_row(self):
        with use_workspace(self.b2c.id):
            course = Course.objects.create(name='Python', full_amount=10000)
            enrollment = Enrollment.objects.create(
                lead=self.lead, course=course, listed_fee=10000, agreed_amount=10000, enrollment_date=date(2030, 1, 6),
            )
        response = self.client.patch(
            f'/api/leads/{self.lead.pk}/enrollments/{enrollment.pk}/', {'remarks': 'Pays in two parts'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        with use_workspace(self.b2c.id):
            rows = list(EnrollmentHistory.objects.filter(enrollment=enrollment).values_list('action', 'before', 'after'))
        self.assertEqual(rows, [('edit', {'Remarks': ''}, {'Remarks': 'Pays in two parts'})])
        item = next(i for i in self.timeline() if i['title'] == 'Enrollment edited')
        self.assertEqual((item['detail'], item['by']), ('', 'Admin'))

    def test_student_list_says_which_lead_to_record_payments_on(self):
        with use_workspace(self.b2c.id):
            Student.objects.create(full_name='Sita Rai', phone='9801114444', lead=self.lead, branch=self.branch)
        row = self.client.get('/api/students/').data['results'][0]
        self.assertEqual(row['lead'], self.lead.pk)
