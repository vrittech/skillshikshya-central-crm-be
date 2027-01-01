"""The Google Forms script posts to the public intake with its own token."""
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.course.models import Course
from apps.lead.followup_time import NEPAL
from apps.lead.models import Lead

URL = '/api/public/lead-intake/'


def no_public_catalog(test):
    """No public course catalog in tests: course matching must not call the real site."""
    from apps.course import matching

    before = matching._CACHE.get('public', 'unset')
    matching._CACHE['public'] = []
    test.addCleanup(lambda: matching._CACHE.pop('public', None) if before == 'unset'
                    else matching._CACHE.__setitem__('public', before))


@override_settings(LEAD_INTAKE_TOKEN='site-key', FORM_INTAKE_TOKEN='form-key')
class FormIntakeTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        no_public_catalog(self)
        self.course = Course.objects.create(name='Content Creation Masterclass', full_amount=5000)

    def _post(self, token='form-key', **body):
        self.client.credentials(HTTP_X_INTAKE_TOKEN=token)
        return self.client.post(URL, {
            'name': 'Form Person', 'phone_number': '9800000777',
            'course_interests': 'Content Creation Masterclass', **body,
        }, format='json')

    def test_either_token_works(self):
        self.assertEqual(self._post(token='form-key').status_code, 201)
        self.assertEqual(self._post(token='site-key', phone_number='9800000778').status_code, 201)
        self.assertEqual(self._post(token='wrong', phone_number='9800000779').status_code, 403)

    @override_settings(LEAD_INTAKE_TOKEN='')
    def test_form_token_alone_works(self):
        self.assertEqual(self._post(token='form-key').status_code, 201)
        self.assertEqual(self._post(token='', phone_number='9800000778').status_code, 403)

    @override_settings(FORM_INTAKE_TOKEN='')
    def test_without_the_form_token_set_only_the_site_one_works(self):
        self.assertEqual(self._post(token='form-key').status_code, 403)
        self.assertEqual(self._post(token='site-key').status_code, 201)

    def test_the_form_token_skips_the_limit(self):
        from rest_framework.throttling import SimpleRateThrottle

        with mock.patch.object(SimpleRateThrottle, 'THROTTLE_RATES', {'lead_intake': '2/hour'}):
            codes = [self._post(phone_number=f'98000007{i:02d}').status_code for i in range(3)]
        self.assertEqual(codes, [201, 201, 201])

    def test_a_new_lead_is_dated_from_the_form(self):
        response = self._post(submitted_at='2026-11-20T04:15:00Z')
        self.assertEqual(response.status_code, 201, response.data)
        lead = Lead.objects.get(pk=response.data['id'])
        sent = datetime(2026, 11, 20, 4, 15, tzinfo=dt_timezone.utc)
        self.assertEqual(lead.created_at, sent)
        self.assertEqual(lead.course_interests.get().created_at, sent)

    def test_a_time_without_a_zone_is_nepal_time(self):
        response = self._post(submitted_at='2026-11-20 10:00:00')
        lead = Lead.objects.get(pk=response.data['id'])
        self.assertEqual(lead.created_at, datetime(2026, 11, 20, 10, 0, tzinfo=NEPAL))

    def test_a_future_time_counts_as_now(self):
        later = (timezone.now() + timedelta(days=3)).isoformat()
        response = self._post(submitted_at=later)
        lead = Lead.objects.get(pk=response.data['id'])
        self.assertLessEqual(lead.created_at, timezone.now())

    def test_a_bad_time_is_refused(self):
        response = self._post(submitted_at='last tuesday')
        self.assertEqual(response.status_code, 400)
        self.assertIn('submitted_at', response.data)
        self.assertFalse(Lead.objects.exists())

    def test_answers_go_on_the_enquiry(self):
        response = self._post(answers='Skill level: Beginner\nGoal: Become a content creator')
        lead = Lead.objects.get(pk=response.data['id'])
        enquiry = lead.course_interests.get()
        self.assertEqual(enquiry.course, self.course)
        self.assertEqual(enquiry.description, 'Skill level: Beginner\nGoal: Become a content creator')

    def test_a_known_number_gets_the_enquiry_with_answers_and_keeps_its_date(self):
        lead = Lead.objects.create(full_name='Known', phone='+977 980-000-0777')
        before = Lead.objects.get(pk=lead.pk).created_at
        response = self._post(answers='Goal: Grow my business', submitted_at='2026-11-01T00:00:00Z')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['existing'])
        self.assertEqual(Lead.objects.count(), 1)
        enquiry = lead.course_interests.get()
        self.assertEqual(enquiry.description, 'Goal: Grow my business')
        self.assertEqual(Lead.objects.get(pk=lead.pk).created_at, before)

    def test_sending_the_same_answer_twice_adds_nothing(self):
        self._post(answers='Goal: Grow my business')
        again = self._post(answers='Goal: Grow my business')
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Lead.objects.count(), 1)
        self.assertEqual(Lead.objects.get().course_interests.count(), 1)


@override_settings(LEAD_INTAKE_TOKEN='site-key', FORM_INTAKE_TOKEN='form-key')
class ScriptPayloadTests(APITestCase):
    """Exactly what integrations/google-forms/masterclass-forms.gs sends."""

    def setUp(self):
        no_public_catalog(self)

    def test_lands_in_master_class_with_its_course_source_and_answers(self):
        from apps.workspace.context import use_workspace
        from apps.workspace.models import Workspace

        mc = Workspace.objects.get(slug='masterclass')
        with use_workspace(mc.id):
            course = Course.objects.create(
                name='Powerful Public Speaking Masterclass: Speak, Connect & Influence', full_amount=5000,
            )
        response = self.client.post(URL, {
            'workspace': 'masterclass',
            'source_name': 'Google Form - Manoj',
            'course_interests': 'Powerful Public Speaking Masterclass: Speak, Connect & Influence',
            'name': 'Form Person',
            'phone_number': '9800000766',
            'email': 'person@example.com',
            'address': 'Kathmandu',
            'heard_from': 'Instagram',
            'answers': '',
            'submitted_at': '2026-11-25T08:00:00.000Z',
        }, format='json', HTTP_X_INTAKE_TOKEN='form-key')
        self.assertEqual(response.status_code, 201, response.data)
        lead = Lead._base_manager.get(pk=response.data['id'])
        self.assertEqual(lead.workspace_id, mc.id)
        self.assertEqual((lead.source.name, lead.heard_from, lead.address), ('Google Form - Manoj', 'Instagram', 'Kathmandu'))
        self.assertEqual(lead.source.workspace_id, mc.id)
        enquiry = lead.course_interests.get()
        self.assertEqual(enquiry.course, course)
        self.assertEqual(lead.created_at, datetime(2026, 11, 25, 8, 0, tzinfo=dt_timezone.utc))
