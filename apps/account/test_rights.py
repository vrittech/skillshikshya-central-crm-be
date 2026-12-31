"""Item 17: every right can be given to a role (apps.account.rights).

The catalogue offers every right the server checks, nothing is left
staff-only, and each former staff-only page works for a user with its right.
"""
import pathlib
import re
from unittest import mock

from django.contrib.auth.models import Permission
from rest_framework.test import APITestCase

from apps.account import rights
from apps.account.models import User
from apps.global_config.testing import give_rights
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace

APPS = pathlib.Path(__file__).resolve().parent.parent

# Checked in code but not offered, on purpose.
NOT_OFFERED = {
    'student.move_branch',  # branches are switched off
}


def _app_code():
    for path in APPS.rglob('*.py'):
        text = str(path)
        if '/migrations/' in text or '/test' in text or path.name == 'testing.py':
            continue
        yield path, path.read_text()


class CatalogueTests(APITestCase):
    def test_every_right_the_code_checks_is_offered(self):
        known = {
            f'{app}.{code}' for app, code in Permission.objects.values_list('content_type__app_label', 'codename')
        }
        offered = rights.offered_names()
        missing = set()
        for path, text in _app_code():
            for name in re.findall(r"['\"]([a-z_]+\.[a-z_]+)['\"]", text):
                if name in known and name not in offered and name not in NOT_OFFERED:
                    missing.add(f'{name} ({path.relative_to(APPS)})')
        self.assertEqual(sorted(missing), [])

    def test_every_model_right_a_save_checks_is_offered(self):
        """Views with IsStaffOrHasPermission need add / change / delete of their model."""
        from django.urls import get_resolver
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from apps.global_config.permissions import IsStaffOrHasPermission

        offered = rights.offered_names()
        staff = User.objects.create_user(email='scan@test.com', name='Scan', password='x', is_staff=True, is_superuser=True)
        missing = set()

        def walk(patterns):
            for pattern in patterns:
                if hasattr(pattern, 'url_patterns'):
                    yield from walk(pattern.url_patterns)
                elif getattr(pattern.callback, 'cls', None) is not None:
                    yield pattern

        for pattern in walk(get_resolver().url_patterns):
            cls = pattern.callback.cls
            if not hasattr(cls, 'get_queryset'):
                continue
            for action, method, verb in [
                ('create', 'post', 'add'), ('update', 'put', 'change'), ('destroy', 'delete', 'delete'),
            ]:
                view = cls()
                view.action, view.format_kwarg = action, None
                view.kwargs = {name: 1 for name in pattern.pattern.regex.groupindex}
                view.request = Request(getattr(APIRequestFactory(), method)('/'))
                view.request.user = staff
                try:
                    checks = view.get_permissions()
                    if not any(isinstance(check, IsStaffOrHasPermission) for check in checks):
                        continue
                    model = view.get_queryset().model
                except Exception:
                    continue
                name = f'{model._meta.app_label}.{verb}_{model._meta.model_name}'
                if name not in offered:
                    missing.add(f'{name} ({cls.__name__})')
        self.assertEqual(sorted(missing), [])

    def test_nothing_is_left_staff_only(self):
        found = []
        for path, text in _app_code():
            for pattern in ('IsAdminUser', 'read_perm = STAFF', 'reads(STAFF)', 'IsStaffOrReadOnly]'):
                if pattern in text:
                    found.append(f'{pattern} in {path.relative_to(APPS)}')
        self.assertEqual(found, [])

    def test_every_offered_right_has_a_section_and_a_label(self):
        for permission in rights.offered():
            self.assertTrue(rights.section_of(permission), rights.name_of(permission))
            self.assertTrue(rights.label_of(permission)[0], rights.name_of(permission))
            self.assertNotIn('.', rights.title_of(permission))
        sections = [s['section'] for s in rights.grouped()]
        self.assertEqual(sections, [section for section, _models in rights.SECTIONS])
        self.assertEqual(len(rights.grouped()[-1]['groups']), 9)  # Settings pages


class FormerStaffPageTests(APITestCase):
    """Each page that was staff-only: refused without its right, open with it."""

    def setUp(self):
        patcher = mock.patch('apps.live.events._group_send')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.b2c = Workspace.objects.get(slug='b2c')
        self.user = User.objects.create_user(email='member@test.com', name='Member', password='x')
        self.user.workspaces.set(Workspace.objects.all())
        self.client.defaults['HTTP_X_WORKSPACE'] = 'b2c'

    def as_user(self, *names):
        self.user.user_permissions.clear()
        user = give_rights(self.user, *names)
        self.client.force_authenticate(user)
        return user

    def test_settings_pages(self):
        pages = {
            '/api/settings/storage/': 'global_config.change_storagesettings',
            '/api/settings/email/': 'global_config.change_emailsettings',
            '/api/settings/organisation/': 'global_config.change_organisationsettings',
            '/api/settings/certificate/': 'global_config.change_certificatesettings',
            '/api/settings/lead-exports/': 'global_config.change_leadexportsettings',
            '/api/settings/tidycal/': 'global_config.change_tidycalsettings',
            '/api/settings/fonepay/': 'global_config.change_fonepaysettings',
            '/api/settings/messaging/': 'global_config.change_messagingsettings',
            '/api/settings/orbitchat/': 'orbitchat.change_orbitchatsettings',
            '/api/emails/automatic/': 'global_config.change_autoemail',
            '/api/emails/design/': 'global_config.change_emaildesign',
            '/api/lead-exports/': 'lead.view_leadexport',
        }
        for url, right in pages.items():
            self.as_user()
            self.assertEqual(self.client.get(url).status_code, 403, url)
            self.as_user(right)
            self.assertEqual(self.client.get(url).status_code, 200, f'{url} with {right}')
        # One page's right opens only that page.
        self.as_user('global_config.change_organisationsettings')
        self.assertEqual(self.client.get('/api/settings/storage/').status_code, 403)

    def test_saving_a_settings_page_with_its_right(self):
        self.as_user('global_config.change_leadexportsettings')
        response = self.client.put('/api/settings/lead-exports/', {'notify_admins': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.as_user('global_config.change_emaildesign')
        self.assertEqual(self.client.post('/api/emails/preview/', {}, format='json').status_code, 400)  # no kind
        self.as_user()
        self.assertEqual(self.client.post('/api/emails/preview/', {}, format='json').status_code, 403)

    def test_invoice_resend_and_cancel(self):
        for action, right in (('resend', 'invoices.resend_invoice'), ('cancel', 'invoices.cancel_invoice')):
            url = f'/api/invoices/999999/{action}/'
            self.as_user('invoices.view_invoice')
            self.assertEqual(self.client.post(url).status_code, 403, url)
            self.as_user(right)
            self.assertEqual(self.client.post(url).status_code, 404, url)  # let in; no such invoice

    def test_call_minutes(self):
        other = User.objects.create_user(email='other@test.com', name='Other', password='x')
        add = f'/api/users/{other.pk}/call-minutes/add/'
        self.as_user()
        self.assertEqual(self.client.post(add, {'amount': 10}, format='json').status_code, 403)
        self.assertEqual(self.client.get('/api/call-balance/').status_code, 403)
        self.as_user('callminutes.add_callminutestransaction')
        with use_workspace(self.b2c.pk):
            self.assertEqual(self.client.post(add, {'amount': 10}, format='json').status_code, 200)
        # Without "see everyone's", the history shows only their own.
        self.assertEqual(self.client.get('/api/call-minutes/history/').data['count'], 0)
        self.as_user('callminutes.view_callminutestransaction')
        self.assertEqual(self.client.get('/api/call-balance/').status_code, 200)
        self.assertEqual(self.client.get('/api/call-minutes/history/').data['count'], 1)
        self.assertEqual(self.client.get(f'/api/users/{other.pk}/call-minutes/transactions/').status_code, 200)

    def test_workspaces(self):
        self.as_user()
        self.assertEqual(self.client.post('/api/workspaces/', {'name': 'Technical'}, format='json').status_code, 403)
        self.assertNotIn('counts', self.client.get('/api/workspaces/').data[0])
        self.as_user('workspace.add_workspace')
        self.assertIn('counts', self.client.get('/api/workspaces/').data[0])
        response = self.client.post('/api/workspaces/', {'name': 'Technical'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        ids = list(Workspace.objects.values_list('id', flat=True))
        self.assertEqual(self.client.post('/api/workspaces/reorder/', {'ids': ids}, format='json').status_code, 403)
        self.as_user('workspace.change_workspace')
        self.assertEqual(self.client.post('/api/workspaces/reorder/', {'ids': ids}, format='json').status_code, 200)

    def test_delete_a_lead_for_good_only_in_the_open_workspace(self):
        from apps.lead.models import Lead

        with use_workspace(self.b2c.pk):
            here = Lead.objects.create(full_name='Here', phone='9801000001', is_deleted=True)
        with use_workspace(Workspace.objects.get(slug='masterclass').pk):
            there = Lead.objects.create(full_name='There', phone='9801000002', is_deleted=True)
        self.as_user('lead.delete_lead')
        self.assertEqual(self.client.post(f'/api/leads/{here.pk}/purge/').status_code, 403)
        self.as_user('lead.purge_lead')
        self.assertEqual(self.client.post(f'/api/leads/{there.pk}/purge/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/leads/{here.pk}/purge/').status_code, 204)
        self.assertTrue(Lead._base_manager.filter(pk=there.pk).exists())

    def test_stop_anyones_send(self):
        from apps.lead.messaging_views import _may_cancel
        from apps.lead.models import MessageBatch

        starter = User.objects.create_user(email='starter@test.com', name='Starter', password='x')
        batch = MessageBatch(created_by=starter)
        self.assertTrue(_may_cancel(starter, batch))
        self.assertFalse(_may_cancel(self.as_user('lead.send_sms'), batch))
        self.assertTrue(_may_cancel(self.as_user('lead.change_messagebatch'), batch))
