"""Settings › Workspaces: admins add, rename, reorder and remove workspaces."""
from apps.account.models import User
from apps.course.models import Course
from apps.lead.models import Campaign, Lead, LeadSource, LeadStatus, ReminderConfig
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace
from apps.workspace.tests import WorkspaceBase


class ManageWorkspacesTests(WorkspaceBase):
    def setUp(self):
        super().setUp()
        with use_workspace(self.b2c.id):
            self.status = LeadStatus.objects.create(name='Call not received', color='#dc2626', sort_order=3)
            self.source = LeadSource.objects.create(name='Facebook', is_protected=True)
            Campaign.objects.create(name='Winter ads', source=self.source)
        self.sign_in(self.admin)

    def _add(self, **body):
        response = self.client.post('/api/workspaces/', {'name': 'Corporate', **body}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return Workspace.objects.get(pk=response.data['id'])

    def test_an_admin_adds_a_workspace_everyone_can_open(self):
        ws = self._add()
        self.assertEqual((ws.slug, ws.is_default), ('corporate', False))
        self.assertEqual(ws.position, Workspace.objects.exclude(pk=ws.pk).order_by('-position')[0].position + 1)
        self.assertIn(ws, self.counselor.workspaces.all())
        self.sign_in(self.counselor, 'corporate')
        self.assertEqual(self.client.get('/api/leads/').status_code, 200)

    def test_a_new_workspace_copies_the_setup_picked(self):
        fields = ('name', 'color', 'sort_order', 'is_final', 'is_active')
        b2c_statuses = sorted(LeadStatus._base_manager.filter(workspace=self.b2c).values_list(*fields))
        ws = self._add(copy_from=self.b2c.id)
        self.assertEqual(sorted(LeadStatus._base_manager.filter(workspace=ws).values_list(*fields)), b2c_statuses)
        self.assertIn(('Call not received', '#dc2626', 3, False, True), b2c_statuses)
        source = LeadSource._base_manager.get(workspace=ws, name='Facebook')
        self.assertTrue(source.is_protected)
        campaign = Campaign._base_manager.get(workspace=ws)
        self.assertEqual(campaign.source, source)
        # B2C keeps its own rows; no leads come along.
        self.assertEqual(sorted(LeadStatus._base_manager.filter(workspace=self.b2c).values_list(*fields)), b2c_statuses)
        self.assertFalse(Lead._base_manager.filter(workspace=ws).exists())

    def test_without_copy_it_starts_empty(self):
        ws = self._add()
        self.assertFalse(LeadStatus._base_manager.filter(workspace=ws).exists())

    def test_names_are_unique_and_slugs_too(self):
        response = self.client.post('/api/workspaces/', {'name': ' b2c '}, format='json')
        self.assertEqual(response.status_code, 400)
        self._add(name='Corporate!')
        ws = self._add(name='Corporate')
        self.assertEqual(ws.slug, 'corporate-2')

    def test_rename_keeps_the_slug(self):
        response = self.client.patch(f'/api/workspaces/{self.mc.id}/', {'name': 'B2B'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.mc.refresh_from_db()
        self.assertEqual((self.mc.name, self.mc.slug), ('B2B', 'masterclass'))

    def test_reorder(self):
        ws = self._add()
        response = self.client.post(
            '/api/workspaces/reorder/', {'ids': [ws.id, self.b2c.id, self.mc.id]}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(Workspace.objects.values_list('slug', flat=True)), ['corporate', 'b2c', 'masterclass'])
        bad = self.client.post('/api/workspaces/reorder/', {'ids': [ws.id]}, format='json')
        self.assertEqual(bad.status_code, 400)

    def test_an_empty_workspace_is_removed_with_its_setup_and_settings(self):
        ws = self._add(copy_from=self.b2c.id)
        with use_workspace(ws.id):
            ReminderConfig.load()
        self.assertEqual(self.client.get('/api/workspaces/').data[-1]['blocked_reason'], '')
        response = self.client.delete(f'/api/workspaces/{ws.id}/')
        self.assertEqual(response.status_code, 204, getattr(response, 'data', None))
        self.assertFalse(Workspace.objects.filter(pk=ws.pk).exists())
        self.assertFalse(LeadSource._base_manager.filter(workspace_id=ws.id).exists())
        self.assertTrue(LeadStatus._base_manager.filter(workspace=self.b2c, name='Call not received').exists())
        self.assertTrue(LeadSource._base_manager.filter(workspace=self.b2c, name='Facebook', is_protected=True).exists())

    def test_a_workspace_in_use_or_the_default_stays(self):
        with use_workspace(self.mc.id):
            Course.objects.create(name='Speaking')
        row = next(w for w in self.client.get('/api/workspaces/').data if w['id'] == self.mc.id)
        self.assertEqual(row['counts'], {'leads': 1, 'courses': 1})
        self.assertEqual(row['blocked_reason'], 'It still has 1 lead, 1 course.')
        for ws in (self.mc, self.b2c):
            response = self.client.delete(f'/api/workspaces/{ws.id}/')
            self.assertEqual(response.status_code, 400)
            self.assertTrue(Workspace.objects.filter(pk=ws.pk).exists())

    def test_only_admins_manage_but_everyone_reads(self):
        self.sign_in(self.counselor)
        rows = self.client.get('/api/workspaces/').data
        self.assertNotIn('counts', rows[0])
        self.assertEqual(self.client.post('/api/workspaces/', {'name': 'X'}, format='json').status_code, 403)
        self.assertEqual(self.client.patch(f'/api/workspaces/{self.mc.id}/', {'name': 'X'}, format='json').status_code, 403)
        self.assertEqual(self.client.delete(f'/api/workspaces/{self.mc.id}/').status_code, 403)
        self.assertEqual(User.objects.get(pk=self.counselor.pk).workspaces.count(), 1)
