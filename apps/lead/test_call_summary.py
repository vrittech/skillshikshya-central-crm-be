from django.utils import timezone
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.lead.models import Lead, LeadCall


class CallSummaryTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='summary@test.com', name='Sita', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.lead = Lead.objects.create(full_name='Ram', phone='9800000000')

    def call(self, seconds=60, **fields):
        data = {
            'lead': self.lead, 'call_timestamp': timezone.now(), 'direction': 'outbound',
            'duration_seconds': seconds, 'created_by': self.admin,
        }
        return LeadCall.objects.create(**{**data, **fields})

    def summary(self):
        return self.client.get('/api/calls/summary/').data

    def test_connect_rate_and_top_callers(self):
        self.call(60)
        self.call(0)
        data = self.summary()
        self.assertEqual((data['connected'], data['connect_rate']), (1, 50))
        self.assertEqual(data['top_callers'], [{'name': 'Sita', 'calls': 2}])

    def test_days_are_nepal_days(self):
        # 17:15 UTC is 11 pm in Nepal; 18:30 UTC is 00:15 the next day.
        self.call(call_timestamp='2026-12-01T17:15:00Z')
        self.call(call_timestamp='2026-12-03T18:30:00Z')
        self.assertEqual(self.summary()['per_day'], [
            {'date': '2026-12-01', 'calls': 1}, {'date': '2026-12-02', 'calls': 0},
            {'date': '2026-12-03', 'calls': 0}, {'date': '2026-12-04', 'calls': 1},
        ])

    def test_no_calls(self):
        data = self.summary()
        self.assertEqual((data['connect_rate'], data['per_day'], data['top_callers']), (0, [], []))
