import csv
from datetime import datetime, timezone as dt_timezone
from io import StringIO

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.global_config.testing import give_view_rights
from apps.lead.models import Lead, LeadCall

User = get_user_model()


def at(day, hour):
    return datetime(2026, 10, day, hour, tzinfo=dt_timezone.utc)


class CallLogTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='log@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.lead = Lead.objects.create(full_name='सीता कुमारी', phone='9811111111')

    def call(self, **fields):
        values = {
            'lead': self.lead, 'call_timestamp': at(28, 6), 'direction': 'outbound',
            'caller': 'Counselor', 'phone_number': '9811111111', 'duration_seconds': 259,
            'created_by': self.admin,
        }
        return LeadCall.objects.create(**{**values, **fields})

    def export(self, **params):
        response = self.client.get('/api/calls/export/', params)
        self.assertEqual(response.status_code, 200)
        text = response.content.decode('utf-8')
        self.assertTrue(text.startswith('\ufeff'))
        return response, list(csv.reader(StringIO(text[1:])))

    def test_days_are_nepal_days(self):
        self.call(call_timestamp=at(28, 20))  # 01:45 on the 29th in Nepal
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['by_day'], [{'date': '2026-10-29', 'calls': 1}])

    def test_empty_summary_is_zeros(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual((data['calls'], data['connect_rate']), (0, 0))
        self.assertEqual((data['by_day'], data['by_user']), ([], []))

    def test_a_call_with_no_user_counts_as_unknown(self):
        self.call(created_by=None)
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['by_user'], [
            {'user_id': None, 'name': 'Unknown', 'calls': 1, 'talk_seconds': 259},
        ])

    def test_export_file_header_and_rows(self):
        self.call()
        response, rows = self.export()
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        self.assertRegex(response['Content-Disposition'], r'calls-\d{4}-\d{2}-\d{2}\.csv')
        self.assertEqual(rows[0][0], 'Date & time (NPT)')
        self.assertEqual(len(rows[0]), 12)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], '2026-10-28 11:45:00')
        self.assertEqual(rows[1][2], 'सीता कुमारी')
        self.assertEqual(rows[1][7:9], ['04:19', '259'])

    def test_export_keeps_the_filters(self):
        self.call()
        self.call(direction='inbound', notes='the inbound one')
        _, rows = self.export(direction='inbound')
        self.assertEqual([r[10] for r in rows[1:]], ['the inbound one'])

    def test_export_never_writes_a_formula(self):
        for text in ('=HYPERLINK("http://x")', '+1', '-1', '@SUM(A1)'):
            self.call(notes=text)
        _, rows = self.export()
        self.assertTrue(all(r[10].startswith("'") for r in rows[1:]))

    def test_export_needs_the_export_right(self):
        user = User.objects.create_user(email='v@test.com', name='Viewer', password='x')
        give_view_rights(user)
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get('/api/calls/export/').status_code, 403)

    def test_queries_do_not_grow_with_rows(self):
        def count(url):
            with CaptureQueriesContext(connection) as queries:
                self.client.get(url)
            return len(queries)

        urls = ['/api/calls/', '/api/calls/summary/', '/api/calls/export/']
        self.call()
        before = [count(url) for url in urls]
        for _ in range(15):
            self.call(lead=Lead.objects.create(full_name='Another', phone='9822222222'))
        self.assertEqual([count(url) for url in urls], before)

    def test_equal_durations_page_without_repeats(self):
        ids = {self.call().id for _ in range(5)}
        seen = []
        for page in (1, 2, 3):
            response = self.client.get(
                '/api/calls/', {'ordering': 'duration_seconds', 'page_size': 2, 'page': page},
            )
            seen += [row['id'] for row in response.data['results']]
            self.assertEqual(response.data['results'][0]['duration_formatted'], '04:19')
        self.assertEqual(sorted(seen), sorted(ids))
