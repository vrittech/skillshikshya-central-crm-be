"""Leads filters take several values and "blank", like an Excel filter (requirement 3)."""
from unittest import mock

from rest_framework.test import APITestCase

from apps.account.models import User
from apps.course.models import Course
from apps.lead.models import Lead, LeadSource, LeadStatus


class MultiFilterTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('apps.live.events._group_send')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = User.objects.create_user(email='mf@test.com', name='Admin', password='x', is_staff=True, is_superuser=True)
        self.client.force_authenticate(self.admin)
        self.python = Course.objects.create(name='Python')
        self.design = Course.objects.create(name='Design')
        self.video = Course.objects.create(name='Video')
        self.hot = LeadStatus.objects.create(name='Hot lead')
        self.facebook = LeadSource.objects.create(name='Facebook')
        self.a = Lead.objects.create(full_name='A', phone='9800000001', primary_course=self.python, status=self.hot,
                                     source=self.facebook, assigned_counselor=self.admin)
        self.b = Lead.objects.create(full_name='B', phone='9800000002', primary_course=self.design)
        self.c = Lead.objects.create(full_name='C', phone='9800000003', primary_course=self.video, join_type='jrp')
        self.blank = Lead.objects.create(full_name='D', phone='9800000004')

    def names(self, **params):
        response = self.client.get('/api/leads/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return sorted(r['full_name'] for r in response.data['results'])

    def test_one_course_still_works(self):
        self.assertEqual(self.names(primary_course=self.python.id), ['A'])

    def test_several_courses(self):
        self.assertEqual(self.names(primary_course=f'{self.python.id},{self.design.id}'), ['A', 'B'])

    def test_blank_course_alone_and_with_courses(self):
        self.assertEqual(self.names(primary_course='blank'), ['D'])
        self.assertEqual(self.names(primary_course=f'blank,{self.video.id}'), ['C', 'D'])

    def test_other_filters_take_several_and_blank(self):
        self.assertEqual(self.names(status='blank'), ['B', 'C', 'D'])
        self.assertEqual(self.names(status=f'{self.hot.id},blank'), ['A', 'B', 'C', 'D'])
        self.assertEqual(self.names(assigned_counselor='blank'), ['B', 'C', 'D'])
        self.assertEqual(self.names(source=f'{self.facebook.id}'), ['A'])
        self.assertEqual(self.names(join_type='jrp,otj'), ['C'])
        self.assertEqual(self.names(join_type='normal'), ['A', 'B', 'D'])

    def test_filters_combine_with_and(self):
        self.assertEqual(self.names(primary_course=f'{self.python.id},{self.design.id}', status='blank'), ['B'])

    def test_old_in_and_isnull_filters_still_work(self):
        self.assertEqual(self.names(status__isnull='true'), ['B', 'C', 'D'])
        self.assertEqual(self.names(source__in=f'{self.facebook.id}'), ['A'])

    def test_bad_values_are_refused(self):
        response = self.client.get('/api/leads/', {'primary_course': 'python'})
        self.assertEqual(response.status_code, 400)
        response = self.client.get('/api/leads/', {'join_type': 'vip'})
        self.assertEqual(response.status_code, 400)

    def test_tab_counts_follow_the_filters(self):
        response = self.client.get('/api/leads/stage-counts/', {'primary_course': f'blank,{self.python.id}'})
        self.assertEqual(response.status_code, 200, response.data)
        counts = {row['status']: row['count'] for row in response.data}
        self.assertEqual((counts[self.hot.id], counts[None]), (1, 1))  # A (hot) and D (no status)
