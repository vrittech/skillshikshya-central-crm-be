"""Online counseling: one cached copy of the bookings, the counselor filter, the
calendar, TidyCal's webhook and the live updates switch."""
import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.branch.models import Branch
from apps.global_config.models import TidyCalSettings
from apps.global_config.testing import give_rights
from apps.global_config.tidycal import signature_ok
from apps.lead import counseling
from apps.lead.test_online_counseling import TEAM_TYPE, FakeTidyCal, _response, booking

SECRET = 'whsec_test_secret_123'


def hosted(id, host, **kwargs):
    row = booking(id, kind=TEAM_TYPE, **kwargs)
    row['hosts'] = [{'id': host[0], 'name': host[1], 'email': None}]
    return row


ASHA = (11, 'Asha Counselor')
BIKASH = (12, 'Bikash Counselor')


def signed(body, secret=SECRET, at=None):
    stamp = str(int(at if at is not None else time.time()))
    digest = hmac.new(secret.encode(), stamp.encode() + b'.' + body, hashlib.sha256).hexdigest()
    return f't={stamp},v1={digest}'


class SignatureTests(SimpleTestCase):
    body = b'{"type": "booking.created"}'

    def test_a_good_signature(self):
        self.assertTrue(signature_ok(SECRET, signed(self.body), self.body))

    def test_bad_ones(self):
        self.assertFalse(signature_ok(SECRET, signed(self.body, secret='whsec_other'), self.body))
        self.assertFalse(signature_ok(SECRET, signed(self.body), self.body + b' '))
        self.assertFalse(signature_ok(SECRET, signed(self.body, at=time.time() - 301), self.body))
        self.assertFalse(signature_ok(SECRET, '', self.body))
        self.assertFalse(signature_ok(SECRET, 't=abc,v1=00', self.body))
        self.assertFalse(signature_ok('', signed(self.body, secret=''), self.body))


@override_settings(TIDYCAL_API_TOKEN='')
class BookingsCopyTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.user = User.objects.create_user(
            email='copy@test.com', name='Counselor', password='pass', branch=self.branch,
        )
        give_rights(self.user, 'lead.view_lead')
        self.client.force_authenticate(self.user)
        row = TidyCalSettings()
        row.api_token = 'tidycal-test-token-123456'
        row.team_id, row.team_name = 1319, 'Skill Shikshya'
        row.save()
        self.fake = FakeTidyCal([], team_bookings=[
            hosted(1, ASHA, hours=2),
            hosted(2, BIKASH, hours=5),
            hosted(3, ASHA, hours=-30),
            hosted(4, BIKASH, hours=24 * 3, cancelled=True),
            hosted(5, BIKASH, hours=24 * 40),
        ])
        patcher = mock.patch('apps.global_config.tidycal.requests.get', side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def team_reads(self):
        return sum(1 for c in self.fake.calls if c[0] == '/teams/1319/bookings')

    def calendar(self, start, end, **params):
        query = {'start': start.isoformat(), 'end': end.isoformat(), **params}
        return self.client.get('/api/online-counseling/calendar/', query)

    def test_one_read_serves_every_view(self):
        now = timezone.now()
        self.client.get('/api/online-counseling/')
        for view in ('upcoming', 'past', 'cancelled'):
            self.client.get(f'/api/online-counseling/bookings/?view={view}')
        self.calendar(now - timedelta(days=3), now + timedelta(days=30))
        self.client.get('/api/online-counseling/?host=11')
        self.assertEqual(self.team_reads(), 1)

    def test_counselors_and_the_filter(self):
        summary = self.client.get('/api/online-counseling/').data
        self.assertEqual(summary['counselors'], [
            {'id': 11, 'name': 'Asha Counselor', 'upcoming': 1},
            {'id': 12, 'name': 'Bikash Counselor', 'upcoming': 2},
        ])
        self.assertEqual(summary['counts']['upcoming'], 3)
        self.assertTrue(summary['fetched_at'])
        self.assertFalse(summary['live_updates'])

        mine = self.client.get('/api/online-counseling/?host=12').data
        self.assertEqual((mine['counts']['upcoming'], mine['counts']['next']['id']), (2, 2))
        # The counselor list stays whole whoever is picked.
        self.assertEqual(len(mine['counselors']), 2)

        rows = self.client.get('/api/online-counseling/bookings/?view=upcoming&host=11').data['results']
        self.assertEqual([r['id'] for r in rows], [1])
        self.assertEqual(rows[0]['hosts'], [{'id': 11, 'name': 'Asha Counselor'}])
        rows = self.client.get('/api/online-counseling/bookings/?view=cancelled&host=11').data['results']
        self.assertEqual(rows, [])
        # Anything that isn't a number shows everyone.
        rows = self.client.get('/api/online-counseling/bookings/?view=upcoming&host=x').data['results']
        self.assertEqual(len(rows), 3)

    def test_calendar(self):
        now = timezone.now()
        response = self.calendar(now - timedelta(days=2), now + timedelta(days=7))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = response.data['results']
        # Soonest first, cancelled ones too, nothing outside the range.
        self.assertEqual([(r['id'], r['status']) for r in rows], [
            (3, 'done'), (1, 'upcoming'), (2, 'upcoming'), (4, 'cancelled'),
        ])
        rows = self.calendar(now - timedelta(days=2), now + timedelta(days=7), host=12).data['results']
        self.assertEqual([r['id'] for r in rows], [2, 4])

    def test_calendar_needs_a_sensible_range(self):
        now = timezone.now()
        self.assertEqual(self.calendar(now, now - timedelta(days=1)).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.calendar(now, now + timedelta(days=70)).status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.get('/api/online-counseling/calendar/?start=2026-11-01&end=2026-12-01')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_refresh_reads_again_but_not_twice_in_a_row(self):
        self.client.get('/api/online-counseling/')
        self.client.get('/api/online-counseling/?refresh=1')
        self.assertEqual(self.team_reads(), 1)
        with mock.patch.object(counseling, 'MIN_REFRESH_SECONDS', 0):
            self.client.get('/api/online-counseling/?refresh=1')
        self.assertEqual(self.team_reads(), 2)
        # Refresh also reads the booking types again.
        self.assertEqual(sum(1 for c in self.fake.calls if c[0] == '/teams/1319/booking-types'), 2)

    def test_the_copy_lasts_longer_with_live_updates(self):
        with mock.patch.object(counseling.cache, 'set', wraps=cache.set) as saved:
            self.client.get('/api/online-counseling/')
            self.assertEqual(saved.call_args_list[-1].args[2], counseling.SNAPSHOT_SECONDS)
            cache.clear()
            row = TidyCalSettings.load()
            row.webhook_id = 99
            row.save()
            self.client.get('/api/online-counseling/')
            lifetimes = [c.args[2] for c in saved.call_args_list if c.args[0].endswith(':bookings:1319')]
        self.assertEqual(lifetimes[-1], counseling.LIVE_SECONDS)


@override_settings(TIDYCAL_API_TOKEN='')
class WebhookTests(APITestCase):
    url = '/api/public/tidycal-webhook/'

    def setUp(self):
        cache.clear()
        self.row = TidyCalSettings()
        self.row.api_token = 'tidycal-test-token-123456'
        self.row.team_id, self.row.team_name = 1319, 'Skill Shikshya'
        self.row.webhook_id = 42
        self.row.webhook_secret = SECRET
        self.row.save()
        self.body = json.dumps({'id': 'evt-1', 'type': 'booking.created', 'data': {'id': 1}}).encode()

    def post(self, signature):
        return self.client.generic(
            'POST', self.url, self.body, content_type='application/json',
            HTTP_TIDYCAL_SIGNATURE=signature, HTTP_TIDYCAL_EVENT='booking.created',
        )

    def test_a_signed_post_drops_the_copy_and_queues_one_read(self):
        from apps.global_config.tidycal import tidycal_config

        cfg = tidycal_config()
        cache.set(counseling._key(cfg), {'bookings': [], 'fetched_at': '2026-11-30T00:00:00Z'}, 60)
        with mock.patch('apps.lead.tasks.refresh_counseling_bookings.apply_async') as queued:
            first = self.post(signed(self.body))
            second = self.post(signed(self.body))
        self.assertEqual((first.status_code, second.status_code), (204, 204))
        self.assertIsNone(cache.get(counseling._key(cfg)))
        from apps.workspace.context import default_workspace_id

        queued.assert_called_once_with((default_workspace_id(),), countdown=3)

    def test_bad_signatures_are_refused(self):
        with mock.patch('apps.lead.tasks.refresh_counseling_bookings.apply_async') as queued:
            self.assertEqual(self.post(signed(self.body, secret='whsec_wrong')).status_code, 401)
            self.assertEqual(self.post(signed(self.body, at=time.time() - 600)).status_code, 401)
            self.assertEqual(self.post('').status_code, 401)
        queued.assert_not_called()

    def test_gone_when_live_updates_are_off(self):
        self.row.webhook_id = None
        self.row.webhook_secret = ''
        self.row.save()
        self.assertEqual(self.post(signed(self.body)).status_code, 410)

    def test_only_posts(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_a_broken_queue_still_answers(self):
        with mock.patch('apps.lead.tasks.refresh_counseling_bookings.apply_async', side_effect=OSError), \
                self.assertLogs('apps.lead.counseling_views', 'ERROR'):
            self.assertEqual(self.post(signed(self.body)).status_code, 204)


@override_settings(TIDYCAL_API_TOKEN='', FRONTEND_URL='https://leads.example.com')
class LiveUpdatesTests(APITestCase):
    url = '/api/settings/tidycal/live-updates/'

    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            email='live@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        row = TidyCalSettings()
        row.api_token = 'abcdefghijklmnop1234'
        row.team_id, row.team_name = 1319, 'Skill Shikshya'
        row.save()
        self.posted, self.deleted = [], []
        patches = [
            mock.patch('apps.global_config.tidycal.requests.get', side_effect=FakeTidyCal([])),
            mock.patch('apps.global_config.tidycal.requests.post', side_effect=self.fake_post),
            mock.patch('apps.global_config.tidycal.requests.delete', side_effect=self.fake_delete),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_post(self, url, json=None, headers=None, timeout=None):
        self.posted.append((url, json))
        return _response(201, {'data': {'id': 77, 'url': json['url'], 'secret': SECRET}})

    def fake_delete(self, url, headers=None, timeout=None):
        self.deleted.append(url)
        return _response(204, None)

    def test_turn_on_and_off(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data['live_updates'])
        self.assertNotIn(SECRET, str(response.data))
        url, body = self.posted[0]
        self.assertEqual(url, 'https://tidycal.com/api/webhooks')
        self.assertEqual(body['url'], 'https://leads.example.com/api/public/tidycal-webhook/')
        self.assertEqual(body['team_id'], 1319)
        self.assertIn('booking.cancelled', body['events'])
        row = TidyCalSettings.load()
        self.assertEqual((row.webhook_id, row.webhook_secret), (77, SECRET))
        self.assertNotIn(SECRET, row.webhook_secret_encrypted)

        # On already: nothing new at TidyCal.
        self.client.post(self.url)
        self.assertEqual(len(self.posted), 1)

        response = self.client.delete(self.url)
        self.assertFalse(response.data['live_updates'])
        self.assertEqual(self.deleted, ['https://tidycal.com/api/webhooks/77'])
        self.assertIsNone(TidyCalSettings.load().webhook_id)

    @override_settings(FRONTEND_URL='http://localhost:5173')
    def test_needs_https(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.posted, [])

    def test_a_new_team_turns_live_updates_off(self):
        self.client.post(self.url)
        self.client.put('/api/settings/tidycal/', {'team_id': 481}, format='json')
        self.assertEqual(self.deleted, ['https://tidycal.com/api/webhooks/77'])
        row = TidyCalSettings.load()
        self.assertEqual((row.team_id, row.webhook_id, row.webhook_secret), (481, None, ''))

    def test_saving_the_same_settings_keeps_it_on(self):
        self.client.post(self.url)
        self.client.put('/api/settings/tidycal/', {'api_token': ''}, format='json')
        self.assertEqual(self.deleted, [])
        self.assertEqual(TidyCalSettings.load().webhook_id, 77)

    def test_admins_only(self):
        user = User.objects.create_user(email='plainlive@test.com', name='Plain', password='pass')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.post(self.url).status_code, status.HTTP_403_FORBIDDEN)
