"""Physical counselling: remarks, the next step, and the sidebar list (requirements 28 and 5)."""
from datetime import timedelta

from django.contrib.auth.models import Permission
from django.utils import timezone

from apps.account.models import User
from apps.lead.models import CounsellingSession, FollowUp, LeadAction, LeadChange, LeadStatus
from apps.lead.test_parked import ParkedLeadTests
from apps.lead.timeline import lead_timeline
from apps.workspace.context import use_workspace


class PhysicalCounsellingTests(ParkedLeadTests):
    for name in [n for n in dir(ParkedLeadTests) if n.startswith('test_')]:
        locals()[name] = None
    del name

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(email='pc-admin@test.com', name='Admin', password='x', is_staff=True, is_superuser=True)
        self._as(self.admin)
        self.url = f'/api/leads/{self.lead.id}/physical-counselling/'

    def add(self, remarks='Came with father, wants weekend batch', **extra):
        return self.client.post(self.url, {'remarks': remarks, **extra}, format='json')

    def test_remarks_turn_visited_office_on_and_show_in_the_history(self):
        self.assertFalse(self.lead.visited_office)
        response = self.add()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['remarks'], 'Came with father, wants weekend batch')
        self.assertEqual(response.data['counselled_by_name'], 'Admin')
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.visited_office)
        changes = set(LeadChange.objects.filter(lead=self.lead).values_list('field', 'note', 'to_value'))
        self.assertIn(('edit', 'Visited office', 'Yes'), changes)
        self.assertIn(('counsel', 'Came with father, wants weekend batch', 'Added'), changes)
        with use_workspace(self.lead.workspace_id):
            titles = [i['title'] for i in lead_timeline(self.lead, self.admin)]
        self.assertIn('Physical counselling', titles)

    def test_remarks_are_needed(self):
        self.assertEqual(self.add(remarks='  ').status_code, 400)
        self.assertFalse(CounsellingSession._base_manager.exists())

    def test_next_step_sets_status_action_and_follow_up(self):
        session = self.add().data['id']
        interested = LeadStatus.objects.create(name='Seems to be interested')
        action = LeadAction._base_manager.filter(
            workspace_id=self.lead.workspace_id, kind=LeadAction.Kind.TAG,
        ).first() or LeadAction.objects.create(name='Responded', workspace_id=self.lead.workspace_id)
        when = (timezone.now() + timedelta(days=2)).isoformat()
        response = self.client.post(f'{self.url}{session}/next/', {
            'status': interested.id, 'action': action.id, 'followup_at': when, 'purpose': 'Share fee details',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['status_after_name'], response.data['action_after']),
                         ('Seems to be interested', action.id))
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.status, self.lead.action_id), (interested, action.id))
        followup = FollowUp.objects.get(pk=response.data['followup'])
        self.assertEqual((followup.purpose, followup.assigned_to), ('Share fee details', self.counselor))

    def test_next_step_needs_something(self):
        session = self.add().data['id']
        self.assertEqual(self.client.post(f'{self.url}{session}/next/', {}, format='json').status_code, 400)

    def test_the_sidebar_list_has_leads_with_a_session_newest_first(self):
        other = self._lead(self.ktm, assigned_counselor=self.counselor)
        self.add(remarks='First visit')
        self.client.post(f'/api/leads/{other.id}/physical-counselling/', {'remarks': 'Other visit'}, format='json')
        self.add(remarks='Second visit')
        self._lead(self.ktm)  # no session: not listed
        data = self.client.get('/api/physical-counselling/').data
        rows = data['results']
        self.assertEqual([r['lead'] for r in rows], [self.lead.id, other.id])
        self.assertEqual((rows[0]['sessions_count'], rows[0]['last_remarks'], rows[0]['last_counselled_by_name']),
                         (2, 'Second visit', 'Admin'))
        self.assertEqual(rows[0]['counselor_name'], 'Mina')
        # Filters and search.
        today = timezone.localdate().isoformat()
        self.assertEqual(len(self.client.get('/api/physical-counselling/', {'from_date': today}).data['results']), 2)
        self.assertEqual(
            [r['lead'] for r in self.client.get('/api/physical-counselling/', {'search': other.phone}).data['results']],
            [other.id],
        )
        self.assertEqual(
            len(self.client.get('/api/physical-counselling/', {'counselled_by': self.counselor.id}).data['results']), 0,
        )

    def test_rights(self):
        clerk = User.objects.create_user(email='pc-clerk@test.com', name='Clerk', password='x')
        clerk.workspaces.set(self.admin.workspaces.all() or [self.lead.workspace])
        clerk.user_permissions.add(Permission.objects.get(codename='view_lead'))
        self._as(User.objects.get(pk=clerk.pk))
        self.assertEqual(self.add().status_code, 403)
        self.assertEqual(self.client.get('/api/physical-counselling/').status_code, 200)
        self.assertEqual(self.client.get(self.url).status_code, 200)
