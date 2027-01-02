import csv
import io

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.lead.models import Lead, LeadCall

URL = '/api/calls/export/'


class CallExportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='export@test.com', name='सीता', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.lead = Lead.objects.create(full_name='राम बहादुर', phone='9800000000')

    def call(self, **fields):
        data = {
            'lead': self.lead, 'call_timestamp': timezone.now(), 'direction': 'outbound',
            'duration_seconds': 259, 'created_by': self.admin,
        }
        return LeadCall.objects.create(**{**data, **fields})

    def rows(self, query=''):
        response = self.client.get(URL + query)
        self.assertEqual(response.status_code, 200)
        return list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))

    def test_columns_nepali_text_and_duration(self):
        self.call()
        header, row = self.rows()
        self.assertEqual(len(header), 12)
        self.assertEqual(row[2], 'राम बहादुर')
        self.assertEqual(row[7:9], ['04:19', '259'])

    def test_caller_id_shows_as_name(self):
        self.call(caller=str(self.admin.pk))
        self.assertEqual(self.rows()[1][5], 'सीता')

    def test_formula_is_plain_text(self):
        self.call(notes='=1+1')
        self.assertEqual(self.rows()[1][10], "'=1+1")

    def test_filters_apply(self):
        self.call(direction='inbound')
        self.call()
        self.assertEqual(len(self.rows('?direction=inbound')), 2)

    def test_time_is_nepal_time(self):
        self.call(call_timestamp='2026-12-01T17:15:00Z')
        self.assertEqual(self.rows()[1][0], '2026-12-01 23:00')

    def test_query_count_does_not_grow(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.rows()
            return len(queries)

        self.call()
        count()
        one = count()
        for _ in range(5):
            self.call()
        self.assertEqual(count(), one)

    def test_needs_export_right(self):
        user = User.objects.create_user(email='no@test.com', name='No', password='pass', is_staff=False)
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(URL).status_code, 403)
