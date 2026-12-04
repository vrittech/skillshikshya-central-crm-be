"""Completing a follow-up as Not interested or Interested in next batch: two lead tabs beside Dead leads."""
from datetime import timedelta

from apps.global_config.testing import give_rights
from apps.lead.models import FollowUp, Lead, LeadChange, LeadStatus
from apps.lead.test_flow_leads import FlowTestCase


class ParkedLeadTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.counselor)
        self.lead.mark_responded()  # on Responded
        self.followup = self._followup()

    def _followup(self, days=1):
        followup = FollowUp.objects.create(
            lead=self.lead, scheduled_at=self._now() + timedelta(days=days), created_by=self.counselor,
            assigned_to=self.counselor, purpose='Fee details',
        )
        self.lead.sync_followup_dates()
        return followup

    def _complete(self, next, followup=None, **extra):
        followup = followup or self.followup
        return self.client.post(
            f'/api/leads/{self.lead.id}/followups/{followup.id}/complete/', {'next': next, **extra}, format='json',
        )

    def _ids(self, **params):
        response = self.client.get('/api/leads/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id'] for row in response.data['results']}

    def test_not_interested_leaves_responded_for_its_tab(self):
        self.assertIn(self.lead.id, self._ids(responded='true'))
        response = self._complete('not_interested', notes='Joined another institute')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['lead']['parked_as'], 'not_interested')
        self.assertNotIn(self.lead.id, self._ids(responded='true'))
        self.assertNotIn(self.lead.id, self._ids(responded='false'))
        self.assertEqual(self._ids(parked='not_interested'), {self.lead.id})
        self.assertEqual(self._ids(parked='next_batch'), set())
        row = self.client.get(f'/api/leads/{self.lead.id}/').data
        self.assertEqual((row['parked_as'], row['parked_by_name']), ('not_interested', 'Mina'))
        self.assertEqual(FollowUp.objects.get(pk=self.followup.pk).status, FollowUp.Status.COMPLETED)

    def test_next_batch_has_its_own_tab(self):
        self.assertEqual(self._complete('next_batch').status_code, 200)
        self.assertEqual(self._ids(parked='next_batch'), {self.lead.id})
        self.assertNotIn(self.lead.id, self._ids(responded='true'))
        self.assertEqual(self._ids(parked='not_interested'), set())

    def test_a_new_lead_leaves_new_too(self):
        Lead.objects.filter(pk=self.lead.pk).update(responded_at=None)
        self.assertIn(self.lead.id, self._ids(responded='false'))
        self._complete('next_batch')
        self.assertNotIn(self.lead.id, self._ids(responded='false'))
        summary = self.client.get('/api/leads/summary/').data
        self.assertEqual(sum(o['new'] for o in summary['by_origin'].values()), 0)

    def test_not_interested_cancels_other_follow_ups_and_next_batch_keeps_them(self):
        later = self._followup(days=5)
        self._complete('not_interested')
        self.assertEqual(FollowUp.objects.get(pk=later.pk).status, FollowUp.Status.CANCELLED)
        self.assertIsNone(Lead.objects.get(pk=self.lead.pk).next_followup_at)

        self.client.post(f'/api/leads/{self.lead.id}/bring-back/')
        first, later = self._followup(days=1), self._followup(days=5)
        self.assertEqual(self._complete('next_batch', followup=first).status_code, 200)
        self.assertEqual(FollowUp.objects.get(pk=later.pk).status, FollowUp.Status.PENDING)

    def test_the_status_changes_with_it(self):
        cold = LeadStatus.objects.create(name='Cold', sort_order=9)
        self._complete('not_interested', status=cold.id)
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).status, cold)

    def test_bring_back_puts_it_on_responded_and_both_show_in_history(self):
        self._complete('next_batch')
        response = self.client.post(f'/api/leads/{self.lead.id}/bring-back/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['parked_as'], response.data['parked_at']), ('', None))
        self.assertIn(self.lead.id, self._ids(responded='true'))
        self.assertEqual(self._ids(parked='next_batch'), set())
        rows = list(LeadChange.objects.filter(lead=self.lead, field='parked').order_by('id').values_list(
            'from_value', 'to_value'))
        self.assertEqual(rows, [('', 'Interested in next batch'), ('Interested in next batch', '')])
        titles = {(i['title'], i.get('detail')) for i in self.client.get(f'/api/leads/{self.lead.id}/timeline/').data['results']}
        self.assertIn(('Moved to Interested in next batch', ''), titles)
        self.assertIn(('Brought back', 'Was: Interested in next batch'), titles)
        self.assertEqual(self.client.post(f'/api/leads/{self.lead.id}/bring-back/').status_code, 400)

    def test_marking_it_dead_moves_it_to_dead_leads_only(self):
        self._complete('not_interested')
        self.assertEqual(
            self.client.post(f'/api/leads/{self.lead.id}/mark-dead/', {'reason': 'Wrong number'}, format='json').status_code,
            200,
        )
        self.assertEqual(self._ids(parked='not_interested'), set())
        self.assertEqual(self._ids(dead='true'), {self.lead.id})
        self.client.post(f'/api/leads/{self.lead.id}/bring-back/')
        self.assertIn(self.lead.id, self._ids(responded='true'))

    def test_a_student_stays_a_student(self):
        Lead.objects.filter(pk=self.lead.pk).update(is_converted=True)
        self.assertEqual(self._complete('not_interested').status_code, 400)
        self.assertEqual(FollowUp.objects.get(pk=self.followup.pk).status, FollowUp.Status.PENDING)

    def test_moving_needs_the_right_to_edit_leads(self):
        caller = give_rights(self._user(name='Caller'), 'lead.change_followup', 'lead.view_lead')
        self._as(caller)
        self.assertEqual(self._complete('next_batch').status_code, 403)
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).parked_as, '')

    def test_the_tab_cannot_be_set_by_editing(self):
        self.client.patch(f'/api/leads/{self.lead.id}/', {'parked_as': 'next_batch'}, format='json')
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).parked_as, '')
