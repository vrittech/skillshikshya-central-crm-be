"""The Responded tab sorted by last call or last other change, and calls with no number."""
from datetime import timedelta

from apps.lead.models import LeadCall, LeadChange
from apps.lead.test_flow_leads import FlowTestCase


class ActivitySortTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.old, self.recent, self.quiet = (
            self._lead(self.ktm, assigned_counselor=self.counselor, full_name=name)
            for name in ('Old', 'Recent', 'Quiet')
        )
        LeadChange.objects.all().delete()

    def _call(self, lead, at):
        LeadCall.objects.create(
            lead=lead, call_timestamp=at, caller='Mina', phone_number=lead.phone,
        )

    def _activity(self, lead, at):
        response = self.client.post(f'/api/leads/{lead.id}/activities/', {
            'activity_type': 'whatsapp', 'title': 'Message', 'activity_at': at.isoformat(),
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def _names(self, ordering):
        response = self.client.get('/api/leads/', {'ordering': ordering})
        self.assertEqual(response.status_code, 200, response.data)
        return [row['full_name'] for row in response.data['results']]

    def test_newest_call_first_and_no_call_last(self):
        self._call(self.old, self._now() - timedelta(days=2))
        self._call(self.recent, self._now() - timedelta(hours=1))
        self.assertEqual(self._names('-last_call_at'), ['Recent', 'Old', 'Quiet'])

    def test_newest_other_change_first_and_none_last(self):
        self._activity(self.old, self._now() - timedelta(days=2))
        self._activity(self.recent, self._now() - timedelta(hours=1))
        # A call is not an "other" change.
        self._call(self.quiet, self._now())
        self.assertEqual(self._names('-last_other_at'), ['Recent', 'Old', 'Quiet'])

    def test_the_newest_kind_of_change_counts(self):
        self._activity(self.old, self._now() - timedelta(days=3))
        response = self.client.post(f'/api/leads/{self.old.id}/followups/', {
            'scheduled_at': (self._now() + timedelta(days=1)).isoformat(),
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self._activity(self.recent, self._now() - timedelta(days=1))
        self.assertEqual(self._names('-last_other_at')[:2], ['Old', 'Recent'])

    def test_last_activity_takes_the_newest_call_or_other_change(self):
        self._call(self.old, self._now() - timedelta(days=2))
        self._activity(self.recent, self._now() - timedelta(days=3))
        response = self.client.patch(f'/api/leads/{self.recent.id}/', {'notes': 'Moved to evening'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self._names('-last_any_at'), ['Recent', 'Old', 'Quiet'])
        self.assertEqual(self._names('last_any_at'), ['Old', 'Recent', 'Quiet'])

    def test_a_lead_opened_with_an_activity_sort_still_loads(self):
        response = self.client.get(f'/api/leads/{self.old.id}/', {'ordering': '-last_call_at'})
        self.assertEqual(response.status_code, 200, response.data)


class CallWithoutNumberTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(
            self.ktm, assigned_counselor=self.counselor, phone=None, full_name='', username='insta.user',
        )

    def _log(self, phone_number):
        body = {'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'outcome': 'interested'}
        if phone_number is not ...:
            body['phone_number'] = phone_number
        return self.client.post(f'/api/leads/{self.lead.id}/calls/', body, format='json')

    def test_a_call_is_logged_for_a_lead_with_no_number(self):
        for phone_number in (None, '', ...):
            response = self._log(phone_number)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.data['phone_number'], '')
        self.assertEqual(LeadCall.objects.filter(lead=self.lead).count(), 3)
        self.lead.refresh_from_db()
        self.assertIsNotNone(self.lead.responded_at)

    def test_a_number_given_is_kept(self):
        response = self._log('9800000001')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(LeadCall.objects.get(lead=self.lead).phone_number, '9800000001')
