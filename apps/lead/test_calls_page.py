"""The Calls page: the summary (GET /api/calls/summary/)."""
from datetime import datetime, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.callminutes.utils import format_hours
from apps.lead.followup_time import NEPAL
from apps.lead.models import Lead, LeadCall

User = get_user_model()


def nepal(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=NEPAL)


class CallsCase(APITestCase):
    """An admin, two counselors and a lead; `call()` adds a call."""

    def setUp(self):
        self.admin = User.objects.create_user(
            email='admin@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.shikhar = User.objects.create_user(email='shikhar@test.com', name='Shikhar', password='pass')
        self.sita = User.objects.create_user(email='sita@test.com', name='Sita', password='pass')
        self.lead = Lead.objects.create(full_name='Ram Bahadur', phone='9811111111')
        self.client.force_authenticate(self.admin)

    def call(self, when, seconds=60, by=None, direction='outbound', lead=None, **fields):
        by = by if by is not None or 'created_by' in fields else self.shikhar
        fields.setdefault('created_by', by)
        fields.setdefault('caller', by.name if by else 'Someone')
        fields.setdefault('phone_number', '9811111111')
        return LeadCall.objects.create(
            lead=lead or self.lead, call_timestamp=when, direction=direction,
            duration_seconds=seconds, **fields,
        )


class CallsSummaryTests(CallsCase):
    def setUp(self):
        super().setUp()
        self.call(nepal(2026, 10, 27, 10), seconds=300)
        self.call(nepal(2026, 10, 27, 15), seconds=0)
        self.call(nepal(2026, 10, 28, 9), seconds=90, by=self.sita, direction='inbound')
        self.call(nepal(2026, 10, 28, 11), seconds=45, direction='whatsapp')

    def test_totals_average_and_connect_rate(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['total_calls'], 4)
        self.assertEqual((data['outbound'], data['inbound'], data['whatsapp']), (2, 1, 1))
        self.assertEqual(data['total_seconds'], 435)
        self.assertEqual(data['total_formatted'], '00:07:15')
        self.assertEqual(data['avg_seconds'], 109)  # 435 / 4 = 108.75
        # Three of the four lasted more than 0 seconds.
        self.assertEqual(data['connected_calls'], 3)
        self.assertEqual(data['connect_rate'], 0.75)
        self.assertEqual(data['leads'], 1)

    def test_calls_per_day_oldest_first(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['by_day'], [
            {'date': '2026-10-27', 'calls': 2, 'seconds': 300},
            {'date': '2026-10-28', 'calls': 2, 'seconds': 135},
        ])

    def test_days_are_nepal_days(self):
        LeadCall.objects.all().delete()
        # 23:00 in Nepal on the 27th is 17:15 UTC that day; 00:00 UTC on the 28th is 05:45 in Nepal.
        self.call(nepal(2026, 10, 27, 23))
        self.call(datetime(2026, 10, 28, 0, 0, tzinfo=dt_timezone.utc))
        # 20:00 UTC on the 28th is already 01:45 on the 29th in Nepal.
        self.call(datetime(2026, 10, 28, 20, 0, tzinfo=dt_timezone.utc))
        days = {row['date']: row['calls'] for row in self.client.get('/api/calls/summary/').data['by_day']}
        self.assertEqual(days, {'2026-10-27': 1, '2026-10-28': 1, '2026-10-29': 1})
        # The date filters cut at the same Nepal midnights.
        one_day = {'date_from': '2026-10-28', 'date_to': '2026-10-28'}
        self.assertEqual(self.client.get('/api/calls/summary/', one_day).data['total_calls'], 1)
        self.assertEqual(self.client.get('/api/calls/', one_day).data['count'], 1)

    def test_a_day_runs_to_its_last_second(self):
        LeadCall.objects.all().delete()
        last = self.call(datetime(2026, 10, 28, 23, 59, 59, tzinfo=NEPAL))
        self.call(datetime(2026, 10, 29, 0, 0, 0, tzinfo=NEPAL))
        rows = self.client.get('/api/calls/', {'date_to': '2026-10-28'}).data['results']
        self.assertEqual([r['id'] for r in rows], [last.id])

    def test_top_callers_by_number_of_calls(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['by_user'], [
            {'user_id': self.shikhar.id, 'name': 'Shikhar', 'calls': 3, 'seconds': 345},
            {'user_id': self.sita.id, 'name': 'Sita', 'calls': 1, 'seconds': 90},
        ])

    def test_a_call_logged_by_nobody_is_unknown(self):
        self.call(nepal(2026, 10, 29), seconds=10, created_by=None)
        by_user = self.client.get('/api/calls/summary/').data['by_user']
        self.assertEqual(by_user[-1], {'user_id': None, 'name': 'Unknown', 'calls': 1, 'seconds': 10})

    def test_only_the_top_ten_callers(self):
        for n in range(11):
            user = User.objects.create_user(email=f'u{n}@test.com', name=f'User {n}', password='pass')
            self.call(nepal(2026, 10, 29), by=user)
        by_user = self.client.get('/api/calls/summary/').data['by_user']
        self.assertEqual(len(by_user), 10)
        self.assertEqual(by_user[0]['name'], 'Shikhar')

    def test_follows_the_lists_filters_and_search(self):
        inbound = self.client.get('/api/calls/summary/', {'direction': 'inbound'}).data
        self.assertEqual((inbound['total_calls'], inbound['total_seconds']), (1, 90))
        self.assertEqual([row['name'] for row in inbound['by_user']], ['Sita'])
        by_sita = self.client.get('/api/calls/summary/', {'created_by': self.sita.id}).data
        self.assertEqual(by_sita['total_calls'], 1)
        for params in ({}, {'direction': 'outbound'}, {'search': 'Ram'}, {'date_from': '2026-10-28'}):
            self.assertEqual(
                self.client.get('/api/calls/summary/', params).data['total_calls'],
                self.client.get('/api/calls/', params).data['count'], params,
            )

    def test_no_calls_is_all_zeros(self):
        data = self.client.get('/api/calls/summary/', {'search': 'nobody at all'}).data
        self.assertEqual(data, {
            'total_calls': 0, 'inbound': 0, 'outbound': 0, 'whatsapp': 0, 'total_seconds': 0,
            'connected_calls': 0, 'leads': 0, 'total_formatted': '00:00:00', 'avg_seconds': 0,
            'connect_rate': 0, 'by_day': [], 'by_user': [],
        })

    def test_the_same_queries_however_many_calls(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.client.get('/api/calls/summary/')
            return len(seen)

        before = queries()
        for n in range(30):
            self.call(nepal(2026, 11, 1 + n % 20), by=self.sita if n % 2 else self.shikhar)
        self.assertEqual(queries(), before)

    def test_hours_format(self):
        self.assertEqual(format_hours(30210), '08:23:30')
        self.assertEqual(format_hours(0), '00:00:00')
        self.assertEqual(format_hours(360000), '100:00:00')
        self.assertEqual(format_hours(None), '00:00:00')
