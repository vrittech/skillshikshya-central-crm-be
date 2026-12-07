"""A number is found however it was typed or saved (apps/global_config/search.py)."""
from datetime import timedelta

from apps.global_config.search import number_digits
from apps.lead.models import FollowUp, LeadCall
from apps.lead.test_flow_leads import FlowTestCase


class NumberSearchTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self._as(self.admin)
        self.plain = self._lead(self.ktm, full_name='Plain', phone='9860534340')
        self.dashed = self._lead(self.ktm, full_name='Dashed', phone='986-0534340')
        self.country = self._lead(self.ktm, full_name='Country', phone='+9779860534340')
        self.other = self._lead(self.ktm, full_name='Other', phone='9841000000')
        self.second = self._lead(self.ktm, full_name='Second', phone='9800000001', secondary_phone='986 053 4340')

    def _leads(self, search):
        response = self.client.get('/api/leads/', {'search': search})
        self.assertEqual(response.status_code, 200, response.data)
        return {row['full_name'] for row in response.data['results']}

    def test_digits_find_the_number_with_or_without_dashes(self):
        everyone = {'Plain', 'Dashed', 'Country', 'Second'}
        self.assertEqual(self._leads('9860534340'), everyone)
        self.assertEqual(self._leads('986053'), everyone)
        self.assertEqual(self._leads('986-053'), everyone)
        self.assertEqual(self._leads('+977 986-0534340'), everyone)
        self.assertEqual(self._leads('9779860534340'), everyone)

    def test_words_search_as_before(self):
        self.assertEqual(self._leads('Dash'), {'Dashed'})
        self.assertEqual(self._leads('98'), {'Plain', 'Dashed', 'Country', 'Other', 'Second'})

    def test_follow_ups_and_calls_find_the_number_too(self):
        FollowUp.objects.create(lead=self.dashed, scheduled_at=self._now() + timedelta(days=1), purpose='Fees')
        FollowUp.objects.create(lead=self.other, scheduled_at=self._now() + timedelta(days=1), purpose='Fees')
        response = self.client.get('/api/followups/', {'search': '9860534340'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['lead'] for row in response.data['results']], [self.dashed.id])

        LeadCall.objects.create(
            lead=self.dashed, call_timestamp=self._now(), caller='Mina', phone_number='986-0534340',
        )
        response = self.client.get('/api/calls/', {'search': '98605'})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['results']), 1)

    def test_the_digits_looked_for(self):
        self.assertEqual(number_digits('+977 980-029'), '980029')
        self.assertEqual(number_digits('977980029'), '977980029')  # too short to have a country code
        self.assertEqual(number_digits('+977 980-0290000'), '9800290000')
        self.assertEqual(number_digits('00977 9800290000'), '9800290000')
        self.assertEqual(number_digits('(980) 029'), '980029')
