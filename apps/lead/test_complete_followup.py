"""Completing a follow-up says what comes next (apps/lead/followup_complete.py)."""
from datetime import timedelta

from django.contrib.auth.models import Permission

from apps.lead.models import FollowUp, Lead, LeadChange, LeadStatus
from apps.lead.test_flow_leads import FlowTestCase


class CompleteFollowUpTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.me = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.me)
        self.followup = FollowUp.objects.create(
            lead=self.lead, scheduled_at=self._now() + timedelta(hours=1), purpose='Fee details',
            assigned_to=self.me, created_by=self.me,
        )
        self.url = f'/api/leads/{self.lead.id}/followups/{self.followup.id}/complete/'

    def _complete(self, **body):
        return self.client.post(self.url, body, format='json')

    def test_done_closes_it_with_what_happened(self):
        response = self._complete(next='done', notes='  Talked, will think  ')
        self.assertEqual(response.status_code, 200, response.data)
        self.followup.refresh_from_db()
        self.assertEqual((self.followup.status, self.followup.notes), ('completed', 'Talked, will think'))
        self.assertEqual(self.followup.updated_by, self.me)
        self.assertIsNotNone(self.followup.completed_at)
        self.assertIsNone(response.data['next_followup'])

    def test_next_follow_up_is_added_for_the_same_person_and_purpose(self):
        when = self._now() + timedelta(days=1)
        response = self._complete(next='follow_up', scheduled_at=when.isoformat())
        self.assertEqual(response.status_code, 200, response.data)
        new = FollowUp.objects.get(pk=response.data['next_followup']['id'])
        self.assertEqual((new.status, new.scheduled_at, new.purpose, new.assigned_to), ('pending', when, 'Fee details', self.me))
        self.assertIsNotNone(new.reminder_at)
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).next_followup_at, when)

    def test_next_follow_up_needs_a_time(self):
        self.assertEqual(self._complete(next='follow_up').status_code, 400)
        self.followup.refresh_from_db()
        self.assertEqual(self.followup.status, 'pending')

    def test_dead_moves_the_lead_with_the_reason(self):
        response = self._complete(next='dead', dead_reason='Not interested', notes='Said no')
        self.assertEqual(response.status_code, 200, response.data)
        lead = Lead.objects.get(pk=self.lead.pk)
        self.assertEqual(lead.dead_reason, 'Not interested')
        self.assertIsNotNone(response.data['lead']['dead_at'])
        self.followup.refresh_from_db()
        self.assertEqual(self.followup.status, 'completed')

    def test_dead_needs_a_reason(self):
        self.assertEqual(self._complete(next='dead').status_code, 400)

    def test_the_status_can_change_too(self):
        interested = LeadStatus.objects.create(name='Interested')
        response = self._complete(next='done', status=interested.id)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).status, interested)
        change = LeadChange.objects.filter(lead=self.lead, field='status').latest('id')
        self.assertEqual((change.to_value, change.changed_by), ('Interested', self.me))

    def test_a_student_cannot_be_marked_dead_and_nothing_is_saved(self):
        Lead.objects.filter(pk=self.lead.pk).update(is_converted=True)
        self.assertEqual(self._complete(next='dead', dead_reason='x').status_code, 400)
        self.followup.refresh_from_db()
        self.assertEqual(self.followup.status, 'pending')

    def test_a_closed_follow_up_cannot_be_completed_again(self):
        self._complete(next='done')
        self.assertEqual(self._complete(next='done').status_code, 400)

    def test_dead_needs_the_right_to_change_leads(self):
        clerk = self._user(name='Clerk')
        clerk.user_permissions.add(*Permission.objects.filter(
            codename__in=['change_followup', 'view_followup', 'view_lead'],
        ))
        # Only the follow-up's person completes it (apps.lead.followup_owner).
        FollowUp.objects.filter(pk=self.followup.pk).update(assigned_to=clerk)
        self._as(clerk)
        self.assertEqual(self._complete(next='dead', dead_reason='x').status_code, 403)
        self.assertEqual(self._complete(next='follow_up', scheduled_at=self._now().isoformat()).status_code, 403)
        self.assertEqual(self._complete(next='done').status_code, 200)

    def test_history_shows_the_chain(self):
        self._complete(next='dead', dead_reason='Wrong number', notes='Not her number')
        items = self.client.get(f'/api/leads/{self.lead.id}/timeline/').data
        items = items['results'] if isinstance(items, dict) else items
        titles = {(i['title'], i.get('detail')) for i in items}
        self.assertIn(('Follow-up done', 'Not her number'), titles)
        self.assertIn(('Moved to Dead leads', 'Wrong number'), titles)

    def test_the_follow_up_list_says_what_the_lead_can_become(self):
        row = next(r for r in self.client.get('/api/followups/').data['results'] if r['id'] == self.followup.id)
        self.assertEqual((row['lead_is_converted'], row['lead_status'], row['lead_course']), (False, None, None))
