"""Workspaces keep their data apart: B2C and Master class see only their own."""
from django.contrib.auth.models import Permission
from django.test import override_settings
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.branch.models import Branch
from apps.callminutes.balances import balance_of, set_balance
from apps.course.models import Course
from apps.global_config.models import EmailSettings, uses_env_fallback
from apps.lead.models import Lead, LeadSource, LeadStatus, ReminderConfig
from apps.student.models import Student
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace


class WorkspaceBase(APITestCase):
    def setUp(self):
        self.b2c = Workspace.objects.get(slug='b2c')
        self.mc = Workspace.objects.get(slug='masterclass')
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.admin = User.objects.create_user(email='admin@ws.test', name='Admin', password='x', is_staff=True, is_superuser=True)
        self.counselor = User.objects.create_user(
            email='c@ws.test', name='Counselor', password='x', branch=self.branch,
        )
        self.counselor.workspaces.set([self.b2c])
        self.counselor.user_permissions.add(Permission.objects.get(codename='view_lead'))
        with use_workspace(self.b2c.id):
            self.b2c_lead = Lead.objects.create(full_name='B2C Lead', phone='9800000001', branch=self.branch)
        with use_workspace(self.mc.id):
            self.mc_lead = Lead.objects.create(full_name='Master Lead', phone='9800000002', branch=self.branch)

    def sign_in(self, user, workspace=None):
        """A real token, so the request goes through the workspace check."""
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.client.defaults.pop('HTTP_X_WORKSPACE', None)
        if workspace:
            self.client.defaults['HTTP_X_WORKSPACE'] = workspace

    def names(self, response):
        return {row['full_name'] for row in response.data['results']}


class WorkspaceIsolationTests(WorkspaceBase):
    def test_rows_land_in_their_workspace(self):
        self.assertEqual(self.b2c_lead.workspace_id, self.b2c.id)
        self.assertEqual(self.mc_lead.workspace_id, self.mc.id)

    def test_without_header_the_app_works_in_b2c(self):
        self.sign_in(self.admin)
        response = self.client.get('/api/leads/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.names(response), {'B2C Lead'})

    def test_header_switches_the_workspace(self):
        self.sign_in(self.admin, 'masterclass')
        response = self.client.get('/api/leads/')
        self.assertEqual(self.names(response), {'Master Lead'})

    def test_a_lead_from_the_other_workspace_is_not_found(self):
        self.sign_in(self.admin, 'masterclass')
        self.assertEqual(self.client.get(f'/api/leads/{self.b2c_lead.id}/').status_code, 404)
        self.assertEqual(self.client.get(f'/api/leads/{self.mc_lead.id}/').status_code, 200)

    def test_new_rows_go_to_the_open_workspace(self):
        self.sign_in(self.admin, 'masterclass')
        response = self.client.post('/api/lead-sources/', {'name': 'LinkedIn'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        source = LeadSource._base_manager.get(pk=response.data['id'])
        self.assertEqual(source.workspace_id, self.mc.id)
        self.sign_in(self.admin)
        names = {row['name'] for row in self.client.get('/api/lead-sources/').data['results']}
        self.assertNotIn('LinkedIn', names)

    def test_lookups_are_separate(self):
        with use_workspace(self.mc.id):
            LeadStatus.objects.create(name='Proposal Sent')
            Course.objects.create(name='Leadership Master Class')
        with use_workspace(self.b2c.id):
            self.assertFalse(LeadStatus.objects.filter(name='Proposal Sent').exists())
            self.assertFalse(Course.objects.filter(name='Leadership Master Class').exists())
        with use_workspace(self.mc.id):
            self.assertTrue(Course.objects.filter(name='Leadership Master Class').exists())

    def test_children_follow_their_lead(self):
        self.sign_in(self.admin, 'masterclass')
        response = self.client.get(f'/api/leads/{self.b2c_lead.id}/calls/')
        self.assertIn(response.status_code, (200, 404))
        if response.status_code == 200:
            self.assertEqual(response.data.get('count', len(response.data)), 0)

    def test_reference_numbers_never_collide(self):
        self.assertNotEqual(self.b2c_lead.reference_number, self.mc_lead.reference_number)

    def test_student_numbers_never_collide(self):
        with use_workspace(self.b2c.id):
            one = Student.objects.create(lead=self.b2c_lead, full_name='One', branch=self.branch)
        with use_workspace(self.mc.id):
            two = Student.objects.create(lead=self.mc_lead, full_name='Two', branch=self.branch)
        self.assertNotEqual(one.student_id, two.student_id)

    def test_no_workspace_sees_everything(self):
        # Jobs and shell sessions start unscoped.
        self.assertEqual(Lead.objects.count(), 2)


class WorkspaceAccessTests(WorkspaceBase):
    def test_user_cannot_open_a_workspace_they_were_not_given(self):
        self.sign_in(self.counselor, 'masterclass')
        response = self.client.get('/api/leads/')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['code'], 'workspace_denied')

    def test_unknown_workspace_is_refused(self):
        self.sign_in(self.admin, 'nope')
        self.assertEqual(self.client.get('/api/leads/').status_code, 403)

    def test_user_without_the_default_lands_in_their_own(self):
        self.counselor.workspaces.set([self.mc])
        self.sign_in(self.counselor)
        response = self.client.get('/api/leads/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('B2C Lead', self.names(response))

    def test_user_with_no_workspace_can_still_read_who_they_are(self):
        self.counselor.workspaces.clear()
        self.sign_in(self.counselor)
        self.assertEqual(self.client.get('/api/leads/').status_code, 403)
        me = self.client.get('/api/users/me/')
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data['open_workspaces'], [])

    def test_a_user_who_lost_a_workspace_can_still_read_who_they_are(self):
        self.sign_in(self.counselor, 'masterclass')
        me = self.client.get('/api/users/me/')
        self.assertEqual(me.status_code, 200)
        self.assertEqual([w['slug'] for w in me.data['open_workspaces']], ['b2c'])

    def test_me_lists_the_workspaces_the_user_can_open(self):
        self.sign_in(self.counselor)
        slugs = [w['slug'] for w in self.client.get('/api/users/me/').data['open_workspaces']]
        self.assertEqual(slugs, ['b2c'])
        self.sign_in(self.admin)
        slugs = [w['slug'] for w in self.client.get('/api/users/me/').data['open_workspaces']]
        self.assertEqual(slugs, ['b2c', 'masterclass'])

    def test_admin_gives_a_user_another_workspace(self):
        self.sign_in(self.admin)
        response = self.client.patch(
            f'/api/users/{self.counselor.id}/', {'workspaces': [self.b2c.id, self.mc.id]}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(self.counselor.workspaces.values_list('slug', flat=True)), {'b2c', 'masterclass'})

    def test_picker_lists_only_people_who_can_open_the_workspace(self):
        self.sign_in(self.admin, 'masterclass')
        emails = {u['email'] for u in self.client.get('/api/users/?in_workspace=true').data['results']}
        self.assertIn('admin@ws.test', emails)
        self.assertNotIn('c@ws.test', emails)

    def test_a_new_user_can_open_every_workspace(self):
        user = User.objects.create_user(email='new@ws.test', name='New', password='x', branch=self.branch)
        self.assertEqual(sorted(user.workspaces.values_list('slug', flat=True)), ['b2c', 'masterclass'])

    def test_a_user_added_from_the_users_page_can_open_every_workspace(self):
        self.sign_in(self.admin, 'masterclass')
        response = self.client.post(
            '/api/auth/register/', {'name': 'Mc', 'email': 'mc@ws.test', 'branch': self.branch.id}, format='json',
        )
        self.assertIn(response.status_code, (200, 201), response.data)
        user = User.objects.get(email='mc@ws.test')
        self.assertEqual(sorted(user.workspaces.values_list('slug', flat=True)), ['b2c', 'masterclass'])

    def test_a_user_given_one_workspace_keeps_only_that_one(self):
        self.sign_in(self.admin)
        response = self.client.post('/api/auth/register/', {
            'name': 'Only', 'email': 'only@ws.test', 'branch': self.branch.id, 'workspaces': [self.b2c.id],
        }, format='json')
        self.assertIn(response.status_code, (200, 201), response.data)
        user = User.objects.get(email='only@ws.test')
        self.assertEqual(list(user.workspaces.values_list('slug', flat=True)), ['b2c'])

    def test_existing_users_are_given_every_workspace(self):
        from importlib import import_module

        from django.apps import apps

        import_module('apps.workspace.migrations.0002_everyone_opens_every_workspace').give_every_workspace(apps, None)
        self.assertEqual(sorted(self.counselor.workspaces.values_list('slug', flat=True)), ['b2c', 'masterclass'])

    def test_workspace_list(self):
        self.sign_in(self.admin)
        slugs = [w['slug'] for w in self.client.get('/api/workspaces/').data]
        self.assertEqual(slugs, ['b2c', 'masterclass'])


class WorkspaceSettingsTests(WorkspaceBase):
    def test_email_settings_are_per_workspace(self):
        with use_workspace(self.mc.id):
            EmailSettings.objects.create(host='smtp.masterclass.test')
            self.assertEqual(EmailSettings.load().host, 'smtp.masterclass.test')
            self.assertFalse(uses_env_fallback())
        with use_workspace(self.b2c.id):
            self.assertIsNone(EmailSettings.load())
            self.assertTrue(uses_env_fallback())

    def test_reminder_settings_are_per_workspace(self):
        with use_workspace(self.mc.id):
            mc = ReminderConfig.load()
        with use_workspace(self.b2c.id):
            b2c = ReminderConfig.load()
        self.assertNotEqual(mc.pk, b2c.pk)

    def test_call_balance_is_per_workspace(self):
        with use_workspace(self.b2c.id):
            set_balance(self.counselor, 600)
        with use_workspace(self.mc.id):
            self.assertEqual(balance_of(self.counselor), 0)
            set_balance(self.counselor, 120)
        with use_workspace(self.b2c.id):
            self.assertEqual(self.counselor.call_seconds_balance, 600)


@override_settings(LEAD_INTAKE_TOKEN='t', LEAD_INTAKE_BRANCH_CODE='KTM')
class WorkspaceIntakeTests(WorkspaceBase):
    def post(self, data, query=''):
        return self.client.post(
            f'/api/public/lead-intake/{query}', data, format='json', HTTP_X_INTAKE_TOKEN='t',
        )

    def test_intake_defaults_to_b2c(self):
        response = self.post({'name': 'Web One', 'phone_number': '9811111111'})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Lead._base_manager.get(pk=response.data['id']).workspace_id, self.b2c.id)

    def test_intake_into_master_class(self):
        response = self.post({'name': 'Web Two', 'phone_number': '9822222222', 'workspace': 'masterclass'})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Lead._base_manager.get(pk=response.data['id']).workspace_id, self.mc.id)

    def test_intake_workspace_in_query_string(self):
        response = self.post({'name': 'Web Three', 'phone_number': '9833333333'}, '?workspace=masterclass')
        self.assertEqual(Lead._base_manager.get(pk=response.data['id']).workspace_id, self.mc.id)

    def test_same_phone_in_another_workspace_is_a_new_lead(self):
        response = self.post({'name': 'Again', 'phone_number': '9800000001', 'workspace': 'masterclass'})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotEqual(response.data['id'], self.b2c_lead.id)

    def test_unknown_workspace_is_a_bad_request(self):
        response = self.post({'name': 'X', 'phone_number': '9844444444', 'workspace': 'nope'})
        self.assertEqual(response.status_code, 400)


class CallReportWorkspaceTests(APITestCase):
    """The calls list, summary and export keep to the open workspace."""

    def test_calls_stay_in_their_workspace(self):
        from django.utils import timezone

        from apps.lead.models import LeadCall

        b2c, mc = Workspace.objects.order_by('id')[:2]
        admin = User.objects.create_user(email='a@ws.test', name='A', password='x', is_staff=True, is_superuser=True)
        for workspace, name in ((b2c, 'B2C Person'), (mc, 'Master Person')):
            with use_workspace(workspace.id):
                lead = Lead.objects.create(full_name=name, phone='9800000001')
                LeadCall.objects.create(
                    lead=lead, call_timestamp=timezone.now(), caller='A', phone_number='9800000001',
                )
        token = AccessToken.for_user(admin)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}', HTTP_X_WORKSPACE=b2c.slug)
        self.assertEqual(self.client.get('/api/calls/').data['count'], 1)
        self.assertEqual(self.client.get('/api/calls/summary/').data['calls'], 1)
        text = self.client.get('/api/calls/export/').content.decode('utf-8-sig')
        self.assertIn('B2C Person', text)
        self.assertNotIn('Master Person', text)
