"""The number a call was on: a follow-up from that call rings the same number, and
completing it keeps that number for the next follow-up (FollowUp.phone)."""
from datetime import timedelta

from apps.callminutes.balances import set_balance
from apps.lead.models import FollowUp, LeadCall
from apps.lead.test_flow_leads import FlowTestCase


class CallNumberTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.me = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.me, phone='9800000001',
                               secondary_phone='9811111112')
        self.when = self._now() + timedelta(days=1)

    def _call(self, number, **extra):
        response = self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': number,
            'next_followup_at': self.when.isoformat(), **extra,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_a_call_on_the_second_phone_makes_a_follow_up_on_it(self):
        self._call('9811111112')
        followup = FollowUp.objects.get(lead=self.lead)
        self.assertEqual(followup.phone, '9811111112')
        lead_list = self.client.get(f'/api/leads/{self.lead.id}/followups/').data['results']
        self.assertEqual(lead_list[0]['phone'], '9811111112')
        page = self.client.get('/api/followups/').data['results']
        self.assertEqual((page[0]['phone'], page[0]['lead_phone']), ('9811111112', '9800000001'))

    def test_a_call_on_the_lead_phone_leaves_it_blank(self):
        """Blank rings the lead's phone, so a corrected phone is the one used."""
        self._call('+977 980-0000001')
        self.assertEqual(FollowUp.objects.get(lead=self.lead).phone, '')

    def test_editing_the_call_number_moves_the_follow_up_with_it(self):
        call = self._call('9800000001')
        response = self.client.patch(
            f'/api/leads/{self.lead.id}/calls/{call["id"]}/', {'phone_number': '9811111112'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(FollowUp.objects.get(lead=self.lead).phone, '9811111112')

    def test_completing_keeps_the_number_for_the_next_follow_up_and_the_talk_time_call(self):
        self._call('9811111112')
        followup = FollowUp.objects.get(lead=self.lead)
        set_balance(self.me, 600)
        response = self.client.post(f'/api/leads/{self.lead.id}/followups/{followup.id}/complete/', {
            'next': 'follow_up', 'scheduled_at': (self.when + timedelta(days=2)).isoformat(), 'talk_seconds': 120,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(FollowUp.objects.get(pk=response.data['next_followup']['id']).phone, '9811111112')
        talk = LeadCall.objects.filter(lead=self.lead, duration_seconds=120).get()
        self.assertEqual(talk.phone_number, '9811111112')

    def test_the_follow_ups_page_finds_a_lead_by_its_second_phone(self):
        self._call('9800000001')
        found = self.client.get('/api/followups/', {'search': '981-1111'}).data['results']
        self.assertEqual([row['lead'] for row in found], [self.lead.id])
        self.assertEqual(self.client.get('/api/followups/', {'search': '9822'}).data['results'], [])
