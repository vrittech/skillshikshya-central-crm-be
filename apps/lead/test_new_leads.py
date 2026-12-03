"""The dashboard banner: leads someone else gave you stay new until you press "Got it"."""
from apps.lead.models import Lead, Notification
from apps.lead.test_flow_leads import FlowTestCase
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace


class NewLeadsBannerTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.mina = self._user('Counselor', name='Mina')
        self.ravi = self._user('Counselor', name='Ravi')
        self.b2c = Workspace.objects.get(slug='b2c')
        self.mc = Workspace.objects.get(slug='masterclass')
        for user in (self.mina, self.ravi):
            user.workspaces.set([self.b2c])

    def _assign(self, lead, user):
        self._as(self.admin)
        response = self.client.patch(f'/api/leads/{lead.pk}/', {'assigned_counselor': user.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def _new_for(self, user):
        self._as(user)
        response = self.client.get('/api/my-new-leads/')
        self.assertEqual(response.status_code, 200)
        return response.data

    def _got_it(self, user, ids):
        self._as(user)
        return self.client.post('/api/my-new-leads/got-it/', {'ids': ids}, format='json')

    def test_a_lead_given_to_you_stays_new_until_you_press_got_it(self):
        lead = self._lead(self.ktm, full_name='Hari Gurung')
        self._assign(lead, self.mina)

        data = self._new_for(self.mina)
        self.assertEqual((data['count'], data['ids']), (1, [lead.pk]))
        [row] = data['results']
        self.assertEqual((row['name'], row['workspace']), ('Hari Gurung', 'b2c'))
        self.assertIsNotNone(row['assigned_at'])
        self.assertEqual(self._new_for(self.ravi)['count'], 0)

        # Reading the notification doesn't count.
        self._as(self.mina)
        self.client.post('/api/notifications/mark_all_read/')
        self.assertFalse(Notification.objects.filter(recipient=self.mina, is_read=False).exists())
        self.assertEqual(self._new_for(self.mina)['count'], 1)

        # Someone else can't press it for you.
        self.assertEqual(self._got_it(self.ravi, [lead.pk]).data['updated'], 0)
        self.assertEqual(self._got_it(self.mina, [lead.pk]).data['updated'], 1)
        self.assertEqual(self._new_for(self.mina)['count'], 0)

    def test_taking_a_lead_yourself_is_not_new(self):
        me = self._as(self.mina)
        response = self.client.post('/api/leads/', {
            'full_name': 'Sita Rai', 'phone': self._phone(), 'branch': self.ktm.id,
            'assigned_counselor': me.pk,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self._new_for(self.mina)['count'], 0)

    def test_a_lead_made_for_you_by_someone_else_is_new(self):
        lead = self._lead(self.ktm, created_by=self.admin, assigned_counselor=self.mina)
        self.assertEqual(self._new_for(self.mina)['ids'], [lead.pk])

    def test_giving_it_to_someone_else_moves_it(self):
        lead = self._lead(self.ktm)
        self._assign(lead, self.mina)
        self._assign(lead, self.ravi)
        self.assertEqual(self._new_for(self.mina)['count'], 0)
        self.assertEqual(self._new_for(self.ravi)['ids'], [lead.pk])
        self._assign(lead, self.mina)
        self.assertEqual(self._new_for(self.mina)['ids'], [lead.pk])

    def test_old_leads_and_deleted_ones_are_not_new(self):
        old = self._lead(self.ktm, assigned_counselor=self.mina)
        Lead._base_manager.filter(pk=old.pk).update(assignment_seen=True, assigned_at=None)
        gone = self._lead(self.ktm, created_by=self.admin, assigned_counselor=self.mina)
        Lead._base_manager.filter(pk=gone.pk).update(is_deleted=True)
        self.assertEqual(self._new_for(self.mina)['count'], 0)

    def test_leads_in_every_workspace_you_may_open(self):
        with use_workspace(self.mc.id):
            mc_lead = self._lead(self.ktm, created_by=self.admin, assigned_counselor=self.mina)
        self.assertEqual(self._new_for(self.mina)['count'], 0)
        self.mina.workspaces.add(self.mc)
        data = self._new_for(self.mina)
        self.assertEqual(data['ids'], [mc_lead.pk])
        self.assertEqual(data['results'][0]['workspace'], 'masterclass')

    def test_got_it_needs_ids(self):
        self.assertEqual(self._got_it(self.mina, []).status_code, 400)
        self._as(self.mina)
        self.assertEqual(self.client.post('/api/my-new-leads/got-it/', {}, format='json').status_code, 400)
