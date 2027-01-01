"""The calls log (/api/calls/) and its summary."""
from datetime import date, datetime, timezone as dt_timezone

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.account.models import User
from apps.global_config.testing import give_rights
from apps.lead.followup_time import NEPAL
from apps.lead.models import Lead, LeadCall
from apps.workspace.tests import WorkspaceBase

LIST = '/api/calls/'
SUMMARY = '/api/calls/summary/'


class CallsBase(WorkspaceBase):
    def setUp(self):
        super().setUp()
        self.counselor = give_rights(self.counselor, 'lead.view_leadcall')
        self.sign_in(self.admin)

    def call(self, lead=None, **fields):
        return LeadCall.objects.create(**{
            'lead': lead or self.b2c_lead,
            'call_timestamp': datetime(2026, 10, 28, 12, tzinfo=NEPAL),
            'direction': 'outbound', 'caller': 'Counselor', 'phone_number': '9800000001',
            'duration_seconds': 60, 'created_by': self.counselor, **fields,
        })

    def get(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def ids(self, **params):
        return {row['id'] for row in self.get(LIST, **params)['results']}


class CallSummaryTests(CallsBase):
    def test_totals_count_a_call_nobody_answered(self):
        self.call(direction='inbound', duration_seconds=3600)
        self.call(duration_seconds=259)
        self.call(duration_seconds=0)
        self.call(direction='whatsapp', duration_seconds=100)
        data = self.get(SUMMARY)
        expected = {
            'total_calls': 4, 'inbound': 1, 'outbound': 2, 'whatsapp': 1,
            'total_seconds': 3959, 'total_formatted': '01:05:59', 'avg_seconds': 990,
            'connected_calls': 3, 'connect_rate': 0.75,
        }
        self.assertEqual({key: data[key] for key in expected}, expected)

    def test_no_calls_gives_zeros(self):
        self.assertEqual(self.get(SUMMARY), {
            'total_calls': 0, 'inbound': 0, 'outbound': 0, 'whatsapp': 0, 'leads': 0,
            'total_seconds': 0, 'total_formatted': '00:00:00', 'avg_seconds': 0,
            'connected_calls': 0, 'connect_rate': 0,
            'calls': 0, 'talk_seconds': 0, 'average_seconds': 0,
            'by_day': [], 'by_user': [],
        })

    def test_days_are_nepal_days(self):
        # 20:00 UTC is 01:45 the next morning in Nepal.
        self.call(call_timestamp=datetime(2026, 10, 28, 20, tzinfo=dt_timezone.utc))
        # Just after midnight in Nepal is still the day before in UTC.
        self.call(call_timestamp=datetime(2026, 10, 28, 0, 30, tzinfo=NEPAL), duration_seconds=30)
        self.call(call_timestamp=datetime(2026, 10, 28, 23, 59, 59, tzinfo=NEPAL))
        self.assertEqual(self.get(SUMMARY)['by_day'], [
            {'date': date(2026, 10, 28), 'calls': 2, 'seconds': 90},
            {'date': date(2026, 10, 29), 'calls': 1, 'seconds': 60},
        ])

    def test_top_callers_are_ordered_by_calls(self):
        self.call(created_by=self.admin, duration_seconds=900)
        self.call()
        self.call()
        self.assertEqual(self.get(SUMMARY)['by_user'], [
            {'user_id': self.counselor.id, 'name': 'Counselor', 'calls': 2, 'seconds': 120},
            {'user_id': self.admin.id, 'name': 'Admin', 'calls': 1, 'seconds': 900},
        ])

    def test_only_ten_callers_are_listed(self):
        for n in range(11):
            self.call(created_by=User.objects.create_user(email=f'u{n}@ws.test', name=f'U{n}', password='x'))
        self.assertEqual(len(self.get(SUMMARY)['by_user']), 10)

    def test_calls_with_no_user_are_unknown(self):
        self.call(created_by=None)
        self.assertEqual(self.get(SUMMARY)['by_user'], [
            {'user_id': None, 'name': 'Unknown', 'calls': 1, 'seconds': 60},
        ])

    def test_total_matches_the_list_for_the_same_filters(self):
        self.call(direction='inbound', outcome='Interested')
        self.call(created_by=self.admin)
        self.call(call_timestamp=datetime(2026, 10, 30, 23, 59, 59, tzinfo=NEPAL))
        for params, count in (
            ({}, 3),
            ({'direction': 'inbound'}, 1),
            ({'created_by': self.admin.id}, 1),
            ({'search': 'interested'}, 1),
            ({'date_from': '2026-10-30', 'date_to': '2026-10-30'}, 1),
            ({'search': 'nobody'}, 0),
            ({'ordering': '-duration_seconds'}, 3),
        ):
            with self.subTest(params):
                data = self.get(SUMMARY, **params)
                self.assertEqual(self.get(LIST, **params)['count'], count)
                self.assertEqual(data['total_calls'], count)
                self.assertEqual(sum(row['calls'] for row in data['by_day']), count)
                self.assertEqual(sum(row['calls'] for row in data['by_user']), count)


class CallQueryCountTests(CallsBase):
    def queries(self, url):
        with CaptureQueriesContext(connection) as captured:
            self.get(url)
        return len(captured)

    def test_more_calls_make_no_more_queries(self):
        self.call()
        for url in (LIST, SUMMARY):
            self.get(url)  # fills the caches a first request fills
        before = {url: self.queries(url) for url in (LIST, SUMMARY)}
        for n in range(8):
            user = User.objects.create_user(email=f'q{n}@ws.test', name=f'Q{n}', password='x')
            lead = Lead.objects.create(full_name=f'Lead {n}', phone=f'981000000{n}', workspace=self.b2c)
            self.call(lead, created_by=user)
        for url in (LIST, SUMMARY):
            with self.subTest(url):
                self.assertEqual(self.queries(url), before[url])
