from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.account.models import User
from apps.branch.models import Branch
from apps.course.models import Course
from apps.lead.models import Lead, LeadCourseInterest
from apps.orbitchat.client import PAGE_SIZE, orbitchat_config, page_of
from apps.orbitchat.contacts import read_contact
from apps.orbitchat.models import OrbitChatContact, OrbitChatSettings
from apps.orbitchat.services import (
    CREATED, LOCK_KEY, MATCHED, NO_PHONE, SEEN, handle_contact, run_sync,
)

LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError('no json')
        return self._data


def contact(n, phone='9800000001', **extra):
    return {'id': f'c-{n}', 'name': f'Person {n}', 'phone': phone, 'channel_type': 'instagram', **extra}


class FakeOrbitChat:
    """Stands in for requests.request: a login, then pages of contacts."""

    def __init__(self, contacts=(), total=None, login_status=200, contacts_status=None):
        self.contacts = list(contacts)
        self.total = total
        self.login_status = login_status
        self.contacts_status = list(contacts_status or [])
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith('/api/auth/user/login'):
            if self.login_status != 200:
                return FakeResponse(self.login_status, {'detail': 'Invalid credentials'})
            return FakeResponse(200, {'status': 'success', 'tokens': {'access_token': f'tok{len(self.calls)}'}})
        if self.contacts_status:
            code = self.contacts_status.pop(0)
            if code != 200:
                return FakeResponse(code, {'detail': 'Token expired'})
        params = kwargs['params']
        page = self.contacts[params['skip']:params['skip'] + params['limit']]
        total = len(self.contacts) if self.total is None else self.total
        return FakeResponse(200, {'status': 'success', 'data': {'contacts': page, 'total': total}})

    def contact_calls(self):
        return [c for c in self.calls if c[1].endswith('/api/contacts')]

    def logins(self):
        return [c for c in self.calls if c[1].endswith('/api/auth/user/login')]


class ReadContactTests(TestCase):
    def test_reads_the_basic_fields(self):
        c = read_contact({
            'id': 'abc', 'name': ' Sita ', 'phone': '+977 980-000-0001', 'email': 's@x.com',
            'address': 'Lalitpur', 'channel_type': 'WhatsApp',
        })
        self.assertEqual(
            (c.orbit_id, c.name, c.phone, c.email, c.address, c.channel),
            ('abc', 'Sita', '+977 980-000-0001', 's@x.com', 'Lalitpur', 'whatsapp'),
        )

    def test_course_comes_from_a_course_answer(self):
        self.assertEqual(read_contact({'leads_fields': {'course_interest': 'Python'}}).course, 'Python')
        self.assertEqual(
            read_contact({'leads_fields': {'f1': {'label': 'Course', 'value': ['Flutter']}}}).course, 'Flutter',
        )
        self.assertEqual(read_contact({'leads_fields': [{'key': 'course', 'value': 'UI/UX'}]}).course, 'UI/UX')
        self.assertEqual(read_contact({'notes': 'Data Science'}).course, 'Data Science')

    def test_phone_from_an_answer_and_short_numbers_ignored(self):
        self.assertEqual(read_contact({'leads_fields': {'phone_number': '9811111111'}}).phone, '9811111111')
        self.assertEqual(read_contact({'phone': '12345'}).phone, '')
        self.assertEqual(read_contact({'phone': None}).phone, '')

    def test_long_phone_is_cut_to_fit(self):
        phone = read_contact({'phone': '+977 (980) 000 0001 ext. 22'}).phone
        self.assertLessEqual(len(phone), 20)
        self.assertTrue(phone.startswith('+977980'))


class PageOfTests(TestCase):
    def test_shapes(self):
        self.assertEqual(page_of({'data': {'contacts': [{'id': 1}], 'total': 9}}), ([{'id': 1}], 9))
        self.assertEqual(page_of({'items': [{'id': 1}, 'x'], 'total': 2}), ([{'id': 1}], 2))
        self.assertEqual(page_of([{'id': 1}]), ([{'id': 1}], None))
        self.assertEqual(page_of({'total': 0, 'data': []}), ([], 0))
        self.assertEqual(page_of('nope'), ([], None))


class HandleContactTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.course = Course.objects.create(name='Python Advanced')

    def test_new_contact_with_a_phone_makes_a_lead(self):
        result = handle_contact(contact(1, leads_fields={'course': 'Python Advanced'}), self.branch)
        self.assertEqual(result, CREATED)
        lead = Lead.objects.get()
        self.assertEqual((lead.full_name, lead.phone, lead.branch), ('Person 1', '9800000001', self.branch))
        self.assertEqual(lead.source.name, 'Instagram')
        self.assertEqual(lead.heard_from, 'Instagram')
        self.assertEqual(lead.custom_data['orbitchat_id'], 'c-1')
        self.assertEqual(lead.primary_course, self.course)
        self.assertTrue(lead.course_interests.get().is_primary)
        self.assertTrue(OrbitChatContact.objects.get(orbit_id='c-1').made_lead)

    def test_unknown_channel_is_orbit_chat(self):
        handle_contact(contact(1, channel_type='email'), self.branch)
        self.assertEqual(Lead.objects.get().source.name, 'Orbit chat')

    def test_no_phone_waits_until_one_is_shared(self):
        self.assertEqual(handle_contact(contact(1, phone=None), self.branch), NO_PHONE)
        self.assertFalse(Lead.objects.exists())
        self.assertFalse(OrbitChatContact.objects.exists())
        self.assertEqual(handle_contact(contact(1), self.branch), CREATED)

    def test_handled_once(self):
        handle_contact(contact(1), self.branch)
        self.assertEqual(handle_contact(contact(1), self.branch), SEEN)
        self.assertEqual(Lead.objects.count(), 1)

    def test_matching_phone_adds_the_course_to_the_lead(self):
        existing = Lead.objects.create(full_name='Ram', phone='+977-9800000001')
        result = handle_contact(contact(1, leads_fields={'course': 'Python Advanced'}), self.branch)
        self.assertEqual(result, MATCHED)
        self.assertEqual(Lead.objects.count(), 1)
        enquiry = existing.course_interests.get()
        self.assertEqual(enquiry.course, self.course)
        self.assertEqual(enquiry.source.name, 'Instagram')
        record = OrbitChatContact.objects.get()
        self.assertEqual((record.lead, record.made_lead), (existing, False))

    def test_unknown_course_is_kept_as_text_without_a_new_course(self):
        handle_contact(contact(1, leads_fields={'course': 'Robotics for kids'}), self.branch)
        enquiry = LeadCourseInterest.objects.get()
        self.assertIsNone(enquiry.course)
        self.assertEqual(enquiry.course_name, 'Robotics for kids')
        self.assertEqual(Course.objects.count(), 1)

    def test_long_free_text_goes_to_notes(self):
        text = 'I want to know about ' + 'everything ' * 40
        handle_contact(contact(1, notes=text), self.branch)
        self.assertFalse(LeadCourseInterest.objects.exists())
        self.assertEqual(Lead.objects.get().notes, text.strip())


@override_settings(CACHES=LOCMEM, ORBITCHAT_API_URL='https://orbit.test')
class RunSyncTests(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = Branch.objects.create(name='Pokhara', code='PKR')
        self.row = OrbitChatSettings(email='bot@skillshikshya.com', branch=self.branch)
        self.row.password = 'secret-pass'
        self.row.is_enabled = True
        self.row.sync_from = timezone.now() - timedelta(hours=1)
        self.row.save()

    def run_with(self, fake, **kwargs):
        with mock.patch('apps.orbitchat.client.requests.request', side_effect=fake):
            return run_sync(**kwargs)

    def test_off_does_nothing(self):
        OrbitChatSettings.objects.update(is_enabled=False)
        fake = FakeOrbitChat([contact(1)])
        self.assertEqual(self.run_with(fake), {'status': 'off'})
        self.assertEqual(fake.calls, [])

    def test_reads_only_since_the_switch_went_on(self):
        fake = FakeOrbitChat([contact(1), contact(2, phone=None)])
        result = self.run_with(fake)
        self.assertEqual((result['status'], result['created'], result['no_phone']), ('ok', 1, 1))
        params = fake.contact_calls()[0][2]['params']
        self.assertEqual(params['date_from'], self.row.sync_from.isoformat(timespec='seconds'))
        self.assertEqual(params['ordering'], 'date_created')
        self.assertEqual(fake.contact_calls()[0][2]['headers']['Authorization'], 'Bearer tok1')
        lead = Lead.objects.get()
        self.assertEqual(lead.branch, self.branch)
        self.row.refresh_from_db()
        self.assertIsNotNone(self.row.last_run_at)
        self.assertEqual(self.row.last_error, '')

    def test_window_is_at_most_the_last_days(self):
        OrbitChatSettings.objects.update(sync_from=timezone.now() - timedelta(days=90))
        fake = FakeOrbitChat([])
        before = timezone.now()
        self.run_with(fake, days=30)
        since = fake.contact_calls()[0][2]['params']['date_from']
        self.assertGreaterEqual(since, (before - timedelta(days=30, seconds=5)).isoformat(timespec='seconds'))

    def test_reads_every_page(self):
        many = [contact(i, phone=f'98{i:08d}') for i in range(PAGE_SIZE + 3)]
        fake = FakeOrbitChat(many)
        result = self.run_with(fake)
        self.assertEqual(result['created'], PAGE_SIZE + 3)
        self.assertEqual([c[2]['params']['skip'] for c in fake.contact_calls()], [0, PAGE_SIZE])

    def test_token_is_kept_and_renewed_once_on_401(self):
        self.run_with(FakeOrbitChat([]))
        fake = FakeOrbitChat([contact(1)], contacts_status=[401, 200])
        result = self.run_with(fake)
        self.assertEqual(result['created'], 1)
        self.assertEqual(len(fake.logins()), 1)  # the kept token was tried first

    def test_refused_sign_in_is_shown(self):
        result = self.run_with(FakeOrbitChat([contact(1)], login_status=401))
        self.assertEqual(result['status'], 'error')
        self.row.refresh_from_db()
        self.assertEqual(self.row.last_error, "Orbit chat didn't accept the email or password.")
        self.assertFalse(Lead.objects.exists())
        self.assertIsNone(cache.get(LOCK_KEY))

    def test_one_run_at_a_time(self):
        cache.add(LOCK_KEY, 1, 60)
        fake = FakeOrbitChat([contact(1)])
        self.assertEqual(self.run_with(fake), {'status': 'busy'})
        self.assertEqual(fake.calls, [])

    def test_branch_defaults_to_the_website_branch(self):
        ktm = Branch.objects.create(name='Kathmandu', code='KTM')
        OrbitChatSettings.objects.update(branch=None)
        self.run_with(FakeOrbitChat([contact(1)]))
        self.assertEqual(Lead.objects.get().branch, ktm)


@override_settings(CACHES=LOCMEM, ORBITCHAT_API_URL='https://orbit.test')
class OrbitChatSettingsAPITests(TestCase):
    URL = '/api/settings/orbitchat/'

    def setUp(self):
        cache.clear()
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.admin = User.objects.create_user(email='admin@test.com', name='Admin', password='pass')
        self.admin.is_staff = True
        self.admin.is_superuser = True
        self.admin.save()
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def save(self, **extra):
        body = {'email': 'bot@skillshikshya.com', 'password': 'secret-pass', 'branch_id': self.branch.id, **extra}
        return self.client.put(self.URL, body, format='json')

    def test_admins_only(self):
        user = User.objects.create_user(email='u@test.com', name='User', password='pass', branch=self.branch)
        client = APIClient()
        client.force_authenticate(user)
        self.assertEqual(client.get(self.URL).status_code, 403)
        self.assertEqual(client.post(self.URL + 'switch/').status_code, 403)

    def test_save_keeps_the_password_secret(self):
        response = self.save()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('password', response.data)
        self.assertTrue(response.data['password_set'])
        self.assertEqual(response.data['branch'], {'id': self.branch.id, 'name': 'Kathmandu'})
        row = OrbitChatSettings.load()
        self.assertNotIn('secret-pass', row.password_encrypted)
        self.assertEqual(orbitchat_config().password, 'secret-pass')
        # A blank password keeps the saved one.
        self.assertEqual(self.save(password='', email='new@skillshikshya.com').status_code, 200)
        self.assertEqual(orbitchat_config().password, 'secret-pass')

    def test_save_needs_a_password_and_a_branch(self):
        self.assertEqual(self.save(password='').data['password'], ['Enter the password.'])
        response = self.save(branch_id=None)
        self.assertEqual(response.data['branch_id'], ['Pick a branch.'])

    def test_switch_starts_from_now(self):
        self.assertEqual(self.client.post(self.URL + 'switch/').status_code, 400)
        self.save()
        before = timezone.now()
        response = self.client.post(self.URL + 'switch/')
        self.assertTrue(response.data['is_enabled'])
        self.assertGreaterEqual(OrbitChatSettings.load().sync_from, before)
        # Turning it on again while on keeps the start.
        start = OrbitChatSettings.load().sync_from
        self.client.post(self.URL + 'switch/')
        self.assertEqual(OrbitChatSettings.load().sync_from, start)
        self.assertFalse(self.client.delete(self.URL + 'switch/').data['is_enabled'])

    def test_check_now(self):
        self.save()
        self.assertEqual(self.client.post(self.URL + 'check-now/').status_code, 400)
        self.client.post(self.URL + 'switch/')
        fake = FakeOrbitChat([contact(1)])
        with mock.patch('apps.orbitchat.client.requests.request', side_effect=fake):
            response = self.client.post(self.URL + 'check-now/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['result']['created'], 1)
        self.assertEqual(response.data['settings']['leads_made'], 1)
        self.assertIsNotNone(response.data['settings']['last_run_at'])

    def test_test_connection(self):
        fake = FakeOrbitChat([contact(1), contact(2, phone=None)], total=1500)
        with mock.patch('apps.orbitchat.client.requests.request', side_effect=fake):
            response = self.client.post(self.URL + 'test/', {'email': 'bot@x.com', 'password': 'typed'}, format='json')
        self.assertEqual(response.data['ok'], True)
        self.assertEqual((response.data['total'], response.data['latest'], response.data['with_phone']), (1500, 2, 1))
        self.assertEqual(fake.logins()[0][2]['json'], {'email': 'bot@x.com', 'password': 'typed'})
        self.assertEqual(fake.contact_calls()[0][2]['params']['ordering'], '-date_created')

    def test_test_connection_refused(self):
        with mock.patch('apps.orbitchat.client.requests.request', side_effect=FakeOrbitChat(login_status=401)):
            response = self.client.post(self.URL + 'test/', {'email': 'bot@x.com', 'password': 'bad'}, format='json')
        self.assertEqual(response.data['ok'], False)
        self.assertEqual(response.data['error'], "Orbit chat didn't accept the email or password.")

    def test_remove_turns_it_off(self):
        self.save()
        self.client.post(self.URL + 'switch/')
        response = self.client.delete(self.URL)
        self.assertEqual((response.data['ready'], response.data['is_enabled']), (False, False))


class PublicIntakePrimaryCourseTests(TestCase):
    def setUp(self):
        self.python = Course.objects.create(name='Python Advanced')
        Course.objects.create(name='Flutter')

    @override_settings(LEAD_INTAKE_TOKEN='t')
    def test_first_course_becomes_primary_course(self):
        from rest_framework.test import APIClient

        response = APIClient(HTTP_X_INTAKE_TOKEN='t').post('/api/public/lead-intake/', {
            'name': 'Intake Person',
            'phone_number': '9812340000',
            'course_interests': ['Python Advanced', 'Flutter'],
        }, format='json')
        self.assertEqual(response.status_code, 201)

        lead = Lead.objects.get(id=response.data['id'])
        self.assertEqual(lead.primary_course_id, self.python.id)
        self.assertEqual(lead.course_interests.count(), 2)


class BackfillCommandTests(TestCase):
    def test_backfill_sets_missing_primary_courses(self):
        course = Course.objects.create(name='DevOps Course in Nepal')
        lead = Lead.objects.create(full_name='Old Lead', phone='111')
        LeadCourseInterest.objects.create(
            lead=lead, course=course, is_primary=True,
        )
        self.assertIsNone(lead.primary_course_id)

        out = StringIO()
        call_command('backfill_primary_courses', stdout=out)

        lead.refresh_from_db()
        self.assertEqual(lead.primary_course_id, course.id)
        self.assertIn('Updated 1 leads', out.getvalue())

    def test_backfill_skips_leads_with_existing_primary(self):
        keep = Course.objects.create(name='Keep Me')
        other = Course.objects.create(name='Other')
        lead = Lead.objects.create(full_name='Already Set', phone='222')
        lead.primary_course = keep
        lead.save(update_fields=['primary_course'])
        LeadCourseInterest.objects.create(lead=lead, course=other, is_primary=True)

        out = StringIO()
        call_command('backfill_primary_courses', stdout=out)

        lead.refresh_from_db()
        self.assertEqual(lead.primary_course_id, keep.id)
