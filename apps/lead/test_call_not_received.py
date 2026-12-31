"""The "Call not received" button never changes the lead's status (requirement 2)."""
from datetime import datetime
from unittest import mock

from django.contrib.auth.models import Permission
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.lead.followup_time import NEPAL, is_any_time
from apps.lead.models import FollowUp, Lead, LeadCall, LeadStatus


class CallNotReceivedTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('apps.live.events._group_send')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = User.objects.create_user(email='cnr@test.com', name='Asha', password='x', is_staff=True, is_superuser=True)
        self.client.force_authenticate(self.admin)
        self.switched_off = LeadStatus.objects.create(name='Switched off')
        self.lead = Lead.objects.create(
            full_name='Sita', phone='9800000001', status=self.switched_off, assigned_counselor=self.admin,
        )

    def url(self):
        return f'/api/leads/{self.lead.pk}/calls/not-received/'

    def at(self, *args):
        return datetime(*args, tzinfo=NEPAL)

    def test_logs_the_call_and_a_follow_up_for_tomorrow_and_keeps_the_status(self):
        with mock.patch('django.utils.timezone.now', return_value=self.at(2027, 1, 4, 11, 0)):  # a Monday
            response = self.client.post(self.url(), {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        call = LeadCall.objects.get(pk=response.data['id'])
        self.assertEqual(
            (call.outcome, call.duration_seconds, call.direction, call.phone_number, call.caller),
            ('Call not received', 0, 'outbound', '9800000001', 'Asha'),
        )
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.status, self.switched_off)
        followup = FollowUp.objects.get(lead=self.lead)
        self.assertTrue(is_any_time(followup.scheduled_at))
        self.assertEqual(followup.scheduled_at.astimezone(NEPAL).date().isoformat(), '2027-01-05')

    def test_saturday_moves_to_sunday(self):
        with mock.patch('django.utils.timezone.now', return_value=self.at(2027, 1, 8, 11, 0)):  # a Friday
            self.client.post(self.url(), {}, format='json')
        followup = FollowUp.objects.get(lead=self.lead)
        self.assertEqual(followup.scheduled_at.astimezone(NEPAL).date().isoformat(), '2027-01-10')

    def test_number_and_time_can_be_given(self):
        response = self.client.post(
            self.url(), {'phone_number': '9811111111', 'call_timestamp': '2027-01-04T05:00:00Z'}, format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        call = LeadCall.objects.get(pk=response.data['id'])
        self.assertEqual((call.phone_number, call.call_timestamp.isoformat()), ('9811111111', '2027-01-04T05:00:00+00:00'))

    def test_needs_the_right_to_log_calls(self):
        user = User.objects.create_user(email='nocall@test.com', name='No', password='x')
        user.user_permissions.add(Permission.objects.get(codename='view_lead'))
        self.client.force_authenticate(user)
        self.assertEqual(self.client.post(self.url(), {}, format='json').status_code, 403)
        self.assertFalse(LeadCall.objects.exists())


class SwitchCourseTests(APITestCase):
    """Requirement 27: Next action "Switch course" in Log a call."""

    def setUp(self):
        from apps.course.models import Course

        patcher = mock.patch('apps.live.events._group_send')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.counselor = User.objects.create_user(email='sw@test.com', name='Asha', password='x')
        # Logs calls but may not edit leads.
        self.counselor.user_permissions.add(*Permission.objects.filter(
            codename__in=['view_lead', 'view_leadcall', 'add_leadcall'],
        ))
        self.client.force_authenticate(self.counselor)
        self.content = Course.objects.create(name='Content Creation')
        self.ai_video = Course.objects.create(name='AI Video Making')
        self.lead = Lead.objects.create(
            full_name='Sita', phone='9800000001', primary_course=self.content, assigned_counselor=self.counselor,
        )
        from apps.lead.enquiries import ensure_primary_enquiry

        ensure_primary_enquiry(self.lead, user=self.counselor)

    def log(self, **extra):
        return self.client.post(f'/api/leads/{self.lead.pk}/calls/', {
            'call_timestamp': '2027-01-04T05:00:00Z', 'caller': 'Asha', 'direction': 'outbound',
            'outcome': 'Talked', 'duration_seconds': 0, 'next_action': 'Switch course', **extra,
        }, format='json')

    def test_the_lead_takes_the_new_course_and_keeps_the_old_enquiry(self):
        from apps.lead.models import LeadChange

        response = self.log(switch_course=self.ai_video.id)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['primary_course'], self.ai_video.id)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.primary_course, self.ai_video)
        enquiries = {e.course_id: e.is_primary for e in self.lead.course_interests.all()}
        self.assertEqual(enquiries, {self.content.id: False, self.ai_video.id: True})
        self.assertEqual(
            list(LeadChange.objects.filter(lead=self.lead, field='edit').values_list(
                'note', 'from_value', 'to_value', 'changed_by__name',
            )),
            [('Course', 'Content Creation', 'AI Video Making', 'Asha')],
        )

    def test_same_course_or_none_changes_nothing(self):
        from apps.lead.models import LeadChange

        self.assertEqual(self.log(switch_course=self.content.id).status_code, 201)
        self.assertEqual(self.log().status_code, 201)
        self.assertFalse(LeadChange.objects.filter(lead=self.lead, field='edit').exists())

    def test_unknown_course_is_refused(self):
        response = self.log(switch_course=999999)
        self.assertEqual(response.status_code, 400)
        self.assertIn('switch_course', response.data)
