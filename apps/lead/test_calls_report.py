"""Calls summary and export (/api/calls/summary/, /api/calls/export/)."""
import csv
from datetime import datetime
from io import StringIO

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from apps.lead.followup_time import NEPAL
from apps.lead.models import Lead, LeadCall

User = get_user_model()


class CallReportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='admin@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.lead = Lead.objects.create(full_name='सीता शर्मा', phone='9800000001')

    def call(self, when, lead=None, **fields):
        data = {
            'caller': 'Admin', 'phone_number': '9800000001', 'duration_seconds': 60,
            'created_by': self.admin, **fields,
        }
        return LeadCall.objects.create(lead=lead or self.lead, call_timestamp=when, **data)

    def export(self, params=None):
        response = self.client.get('/api/calls/export/', params or {})
        self.assertEqual(response.status_code, 200)
        return response, list(csv.DictReader(StringIO(response.content.decode('utf-8-sig'))))

    def queries(self, url):
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(ctx)

    def test_days_are_nepal_days(self):
        # Either side of Nepal midnight; in UTC both are still 30 December.
        self.call(datetime(2026, 12, 30, 23, 59, 59, tzinfo=NEPAL))
        self.call(datetime(2026, 12, 31, 0, 30, tzinfo=NEPAL))
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['per_day'], [
            {'date': '2026-12-30', 'calls': 1}, {'date': '2026-12-31', 'calls': 1},
        ])
        day = {'date_from': '2026-12-30', 'date_to': '2026-12-30'}
        self.assertEqual(self.client.get('/api/calls/summary/', day).data['calls'], 1)
        self.assertEqual(len(self.export(day)[1]), 1)

    def test_no_calls(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(
            (data['calls'], data['connect_rate'], data['per_day'], data['top_callers']),
            (0, 0, [], []),
        )
        self.assertEqual(self.export()[1], [])

    def test_export_file(self):
        self.call(
            datetime(2026, 12, 30, 23, 0, tzinfo=NEPAL), duration_seconds=259,
            notes='=HYPERLINK("http://x")', outcome='+1',
        )
        response, rows = self.export()
        self.assertTrue(response.content.startswith(b'\xef\xbb\xbf'))
        self.assertRegex(response['Content-Disposition'], r'calls-\d{4}-\d\d-\d\d\.csv')
        row = rows[0]
        self.assertEqual(row['Date & time (NPT)'], '2026-12-30 23:00')
        self.assertEqual(row['Lead'], 'सीता शर्मा')
        self.assertEqual((row['Duration (MM:SS)'], row['Seconds']), ('04:19', '259'))
        self.assertEqual(row['Notes'], '\'=HYPERLINK("http://x")')
        self.assertEqual(row['Outcome'], "'+1")

    def test_export_has_every_filtered_row_not_one_page(self):
        for minute in range(25):
            self.call(datetime(2026, 12, 30, 10, minute, tzinfo=NEPAL), direction='inbound')
        self.call(datetime(2026, 12, 30, 11, 0, tzinfo=NEPAL), direction='outbound')
        params = {'direction': 'inbound', 'page': 2, 'page_size': 20}
        self.assertEqual(len(self.export(params)[1]), 25)

    def test_query_counts_do_not_grow_with_rows(self):
        urls = ['/api/calls/', '/api/calls/summary/', '/api/calls/export/']
        self.call(datetime(2026, 12, 30, 10, 0, tzinfo=NEPAL))
        before = [self.queries(u) for u in urls]
        for n in range(8):
            lead = Lead.objects.create(full_name=f'Lead {n}', phone=f'981000000{n}')
            self.call(datetime(2026, 12, 30, 11, n, tzinfo=NEPAL), lead=lead, caller=f'C{n}')
        self.assertEqual([self.queries(u) for u in urls], before)
