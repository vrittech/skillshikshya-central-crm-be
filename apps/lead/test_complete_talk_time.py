"""Talk time on Complete follow-up logs a call of that length, like Log call."""
from datetime import timedelta

from apps.callminutes.balances import balance_of, set_balance
from apps.global_config.testing import give_rights
from apps.lead.models import FollowUp, Lead, LeadCall, LeadStatus
from apps.lead.test_flow_leads import FlowTestCase


class CompleteTalkTimeTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.mina = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.mina, phone='9779860534340')
        self.followup = FollowUp.objects.create(
            lead=self.lead, scheduled_at=self._now() + timedelta(hours=1), created_by=self.mina,
            assigned_to=self.mina, purpose='Fee details',
        )
        set_balance(self.mina, 600)

    def _complete(self, **body):
        return self.client.post(
            f'/api/leads/{self.lead.id}/followups/{self.followup.id}/complete/', body, format='json',
        )

    def test_talk_time_logs_a_call_charged_to_the_counselor(self):
        response = self._complete(talk_seconds=240, notes='Asked about fees')
        self.assertEqual(response.status_code, 200, response.data)
        call = LeadCall.objects.get(lead=self.lead)
        self.assertEqual(
            (call.duration_seconds, call.caller, call.phone_number, call.notes, call.created_by),
            (240, 'Mina', '9779860534340', 'Asked about fees', self.mina),
        )
        self.assertEqual(balance_of(self.mina), 360)
        self.assertEqual(FollowUp.objects.get(pk=self.followup.pk).status, FollowUp.Status.COMPLETED)
        lead = Lead.objects.get(pk=self.lead.pk)
        self.assertIsNotNone(lead.responded_at)
        self.assertIsNotNone(lead.last_contact_at)
        kinds = [i['kind'] for i in self.client.get(f'/api/leads/{self.lead.id}/timeline/').data['results']]
        self.assertIn('call', kinds)

    def test_without_talk_time_no_call_is_logged(self):
        self.assertEqual(self._complete(notes='Busy').status_code, 200)
        self.assertFalse(LeadCall.objects.exists())
        self.assertEqual(balance_of(self.mina), 600)

    def test_not_enough_call_minutes_saves_nothing(self):
        set_balance(self.mina, 60)
        response = self._complete(talk_seconds=240, status=LeadStatus.objects.create(name='Warm').id)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(LeadCall.objects.exists())
        self.assertEqual(FollowUp.objects.get(pk=self.followup.pk).status, FollowUp.Status.PENDING)
        self.assertEqual(balance_of(self.mina), 60)

    def test_only_the_counselor_logs_talk_time(self):
        sita = self._as(self._user('Counselor', name='Sita'))
        set_balance(sita, 600)
        # The follow-up is hers, the lead is still Mina's.
        FollowUp.objects.filter(pk=self.followup.pk).update(assigned_to=sita)
        refused = self._complete(talk_seconds=120)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual((refused.data['code'], refused.data['counselor']), ('counselor_needed', 'Mina'))
        self.assertEqual(FollowUp.objects.get(pk=self.followup.pk).status, FollowUp.Status.PENDING)
        # Completing without talk time needs no counselor.
        self.assertEqual(self._complete().status_code, 200)

    def test_talk_time_needs_the_right_to_log_calls(self):
        caller = give_rights(self._user(name='Caller'), 'lead.change_followup', 'lead.view_lead')
        Lead._base_manager.filter(pk=self.lead.pk).update(assigned_counselor=caller)
        FollowUp.objects.filter(pk=self.followup.pk).update(assigned_to=caller)
        self._as(caller)
        self.assertEqual(self._complete(talk_seconds=60).status_code, 403)
        self.assertFalse(LeadCall.objects.exists())

    def test_talk_time_is_checked(self):
        self.assertEqual(self._complete(talk_seconds=-5).status_code, 400)
        self.assertEqual(self._complete(talk_seconds=5 * 60 * 60).status_code, 400)
