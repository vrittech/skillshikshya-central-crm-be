"""The follow-up list gives the lead's saved name and username apart."""
from datetime import timedelta

from apps.lead.models import FollowUp
from apps.lead.test_flow_leads import FlowTestCase


class FollowUpLeadNameTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))

    def _row(self, **fields):
        lead = self._lead(self.ktm, assigned_counselor=self.counselor, **fields)
        FollowUp.objects.create(
            lead=lead, assigned_to=self.counselor, scheduled_at=self._now() + timedelta(days=1),
        )
        response = self.client.get('/api/followups/')
        self.assertEqual(response.status_code, 200, response.data)
        return next(r for r in response.data['results'] if r['lead'] == lead.id)

    def test_a_username_only_lead_has_a_blank_name(self):
        row = self._row(full_name='', username='insta.user', phone=None)
        self.assertEqual((row['lead_full_name'], row['lead_username']), ('', 'insta.user'))
        self.assertEqual(row['lead_name'], 'insta.user')

    def test_a_named_lead_keeps_both(self):
        row = self._row(full_name='Sita Rai', username='sita.r')
        self.assertEqual((row['lead_full_name'], row['lead_username'], row['lead_name']), ('Sita Rai', 'sita.r', 'Sita Rai'))
