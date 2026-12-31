"""Requirement 18: one super admin; everyone else does what their roles allow."""
from importlib import import_module
from io import StringIO

from django.apps import apps as django_apps
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from rest_framework.test import APITestCase

from apps.account.models import EmailChangeRequest, User
from apps.account.super_admin import ADMIN_ROLE, admin_role
from apps.global_config.testing import give_rights
from apps.workspace.models import Workspace

migration = import_module('apps.account.migrations.0015_one_super_admin')


def role(name, *rights):
    group = Group.objects.create(name=name)
    for right in rights:
        app, code = right.split('.')
        group.permissions.add(Permission.objects.get(content_type__app_label=app, codename=code))
    return group


class Base(APITestCase):
    def setUp(self):
        self.boss = User.objects.create_user(
            email='boss@sa.test', name='Boss', password='x', is_staff=True, is_superuser=True,
        )
        self.n = 0

    def user(self, *roles, **extra):
        self.n += 1
        user = User.objects.create_user(email=f'u{self.n}@sa.test', name=f'User {self.n}', password='x', **extra)
        user.groups.add(*roles)
        user.workspaces.add(*Workspace.objects.all())
        return User.objects.get(pk=user.pk)

    def as_(self, user):
        self.client.force_authenticate(user)


class OnlyTheSuperAdminSkipsRightsTests(Base):
    def test_staff_alone_gives_nothing(self):
        staff = self.user(is_staff=True)
        self.as_(staff)
        self.assertEqual(self.client.get('/api/settings/organisation/').status_code, 403)
        self.assertEqual(self.client.post('/api/leads/', {'full_name': 'X'}, format='json').status_code, 403)
        me = self.client.get('/api/users/me/').data
        self.assertEqual((me['is_super_admin'], me['user_permissions']), (False, []))

    def test_the_super_admin_does_everything_and_holds_every_right(self):
        self.as_(self.boss)
        self.assertEqual(self.client.get('/api/settings/organisation/').status_code, 200)
        me = self.client.get('/api/users/me/').data
        self.assertTrue(me['is_super_admin'])
        self.assertIn('lead.purge_lead', me['user_permissions'])
        self.assertEqual(len(me['open_workspaces']), Workspace.objects.count())

    def test_a_role_gives_exactly_its_rights(self):
        clerk = self.user(role('Settings clerk', 'global_config.change_organisationsettings'))
        self.as_(clerk)
        self.assertEqual(self.client.get('/api/settings/organisation/').status_code, 200)
        self.assertEqual(self.client.get('/api/settings/email/').status_code, 403)

    def test_workspaces_open_by_membership_except_for_the_super_admin(self):
        staff = User.objects.create_user(email='alone@sa.test', name='Alone', password='x', is_staff=True)
        staff.workspaces.set([Workspace.objects.get(slug='b2c')])
        from apps.workspace.access import open_workspace_ids

        self.assertEqual(open_workspace_ids(staff), [Workspace.objects.get(slug='b2c').id])
        self.assertEqual(len(open_workspace_ids(self.boss)), Workspace.objects.count())


class ManagingUsersTests(Base):
    def setUp(self):
        super().setUp()
        self.managers = role('Managers', 'account.view_user', 'account.change_user', 'account.delete_user',
                             'lead.view_lead', 'lead.add_lead')
        self.manager = self.user(self.managers)
        self.counselor = self.user(role('Counselors', 'lead.view_lead'))
        self.admin = self.user(admin_role())

    def patch(self, user, body):
        return self.client.patch(f'/api/users/{user.id}/', body, format='json')

    def test_nobody_is_made_super_admin_through_the_api(self):
        self.as_(self.boss)
        response = self.patch(self.counselor, {'is_admin': True})
        self.assertEqual(response.status_code, 400)
        self.assertIn('one super admin', str(response.data['is_admin']))
        self.assertEqual(self.patch(self.counselor, {'is_admin': False, 'designation': 'Lead'}).status_code, 200)

    def test_only_the_super_admin_changes_the_super_admin(self):
        self.as_(self.admin)
        self.assertEqual(self.patch(self.boss, {'designation': 'X'}).status_code, 400)
        self.assertEqual(self.client.delete(f'/api/users/{self.boss.id}/').status_code, 403)
        self.as_(self.boss)
        self.assertEqual(self.patch(self.boss, {'is_active': False}).status_code, 400)

    def test_a_manager_changes_only_users_whose_rights_they_all_have(self):
        self.as_(self.manager)
        self.assertEqual(self.patch(self.counselor, {'designation': 'Senior'}).status_code, 200)
        stronger = self.patch(self.admin, {'designation': 'X'})
        self.assertEqual(stronger.status_code, 400)
        self.assertIn('rights you don’t have', str(stronger.data))
        self.assertEqual(self.client.delete(f'/api/users/{self.admin.id}/').status_code, 403)
        self.assertEqual(self.client.delete(f'/api/users/{self.manager.id}/').status_code, 403)
        self.assertEqual(self.client.delete(f'/api/users/{self.counselor.id}/').status_code, 204)

    def test_a_manager_gives_only_roles_whose_rights_they_have(self):
        self.as_(self.manager)
        refused = self.patch(self.counselor, {'groups': [admin_role().id]})
        self.assertIn('Administrator', str(refused.data['groups']))
        self.assertEqual(self.patch(self.counselor, {'groups': [self.managers.id]}).status_code, 200)

    def test_the_administrator_role_manages_everyone_but_the_super_admin(self):
        self.as_(self.admin)
        self.assertEqual(self.patch(self.manager, {'designation': 'Head'}).status_code, 200)
        self.assertEqual(self.client.get('/api/settings/email/').status_code, 200)


class EmailChangeTests(Base):
    def setUp(self):
        super().setUp()
        self.target = self.user(role('Viewers', 'lead.view_lead'))
        self.asker = self.user(role('Askers', 'account.view_user', 'account.change_user', 'lead.view_lead'))
        self.approver = self.user(role(
            'Approvers', 'account.view_user', 'account.change_user', 'account.approve_emailchangerequest',
            'lead.view_lead',
        ))

    def ask(self, user, email):
        return self.client.post(
            f'/api/users/{self.target.id}/change-email/', {'new_email': email, 'reason': 'Typo'}, format='json',
        )

    def test_asking_waits_and_the_approve_right_decides(self):
        self.as_(self.asker)
        asked = self.ask(self.asker, 'new@sa.test')
        self.assertEqual((asked.status_code, asked.data['status']), (201, 'pending'))
        url = f"/api/users/email-changes/{asked.data['id']}/approve/"
        self.assertEqual(self.client.post(url).status_code, 403)
        self.as_(self.approver)
        self.assertEqual(self.client.post(url).data['status'], 'approved')

    def test_the_approve_right_changes_at_once(self):
        self.as_(self.approver)
        done = self.ask(self.approver, 'fast@sa.test')
        self.assertEqual(done.data['status'], 'approved')
        self.assertEqual(EmailChangeRequest.objects.get(pk=done.data['id']).decided_by, self.approver)


class HandOverTests(Base):
    def test_the_command_hands_over_and_the_old_super_admin_keeps_every_right(self):
        heir = self.user()
        out = StringIO()
        call_command('set_super_admin', heir.email, stdout=out)
        heir.refresh_from_db()
        self.boss.refresh_from_db()
        self.assertTrue(heir.is_super_admin)
        self.assertFalse(self.boss.is_superuser or self.boss.is_staff)
        self.assertEqual(list(self.boss.groups.values_list('name', flat=True)), [ADMIN_ROLE])
        self.assertIn('lead.purge_lead', User.objects.get(pk=self.boss.pk).get_all_permissions())

    def test_the_migration_keeps_one_super_admin_and_gives_other_admins_the_role(self):
        chosen = User.objects.create_user(
            email='training@skillshikshya.com', name='Training', password='x', is_staff=True, is_superuser=True,
        )
        staff = User.objects.create_user(email='staff@sa.test', name='Staff', password='x', is_staff=True)
        plain = self.user()
        migration.one_super_admin(django_apps, None)
        for user in (chosen, staff, self.boss, plain):
            user.refresh_from_db()
        self.assertTrue(chosen.is_superuser and chosen.is_staff)
        for demoted in (staff, self.boss):
            self.assertFalse(demoted.is_superuser or demoted.is_staff)
            self.assertTrue(demoted.groups.filter(name=ADMIN_ROLE).exists())
            self.assertEqual(demoted.workspaces.count(), Workspace.objects.count())
        self.assertFalse(plain.groups.exists())
