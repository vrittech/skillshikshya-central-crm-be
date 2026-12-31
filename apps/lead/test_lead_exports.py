"""Exporting leads needs its own right; each export is recorded; admins can be
emailed about it (Settings › Lead exports)."""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APITestCase

from apps.global_config.models import EmailLog, LeadExportSettings
from apps.lead.models import Lead, LeadExport

User = get_user_model()


def rights(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label='lead', codename__in=codenames))
    return User.objects.get(pk=user.pk)


class LeadExportTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='boss@test.com', name='Boss', password='x', is_staff=True, is_superuser=True)
        self.other_admin = User.objects.create_user(email='boss2@test.com', name='Boss Two', password='x', is_staff=True, is_superuser=True)
        User.objects.create_user(email='gone@test.com', name='Gone', password='x', is_staff=True, is_superuser=True, is_active=False)
        self.clerk = User.objects.create_user(email='clerk@test.com', name='Clerk', password='x')
        self.clerk = rights(self.clerk, 'view_lead')
        for i in range(3):
            Lead.objects.create(full_name=f'Lead {i}', phone=f'980000010{i}')

    def _export(self, user, query=''):
        self.client.force_authenticate(user)
        return self.client.get(f'/api/leads/export_csv/{query}')

    def test_needs_the_export_right(self):
        self.assertEqual(self._export(self.clerk).status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(LeadExport.objects.exists())
        clerk = rights(self.clerk, 'export_lead')
        self.assertEqual(self._export(clerk).status_code, status.HTTP_200_OK)

    def test_each_export_is_recorded(self):
        self.assertEqual(self._export(self.admin, '?file_type=xlsx&search=Lead').status_code, 200)
        row = LeadExport.objects.get()
        self.assertEqual((row.exported_by, row.exported_by_name, row.rows), (self.admin, 'Boss', 3))
        self.assertEqual((row.file_type, row.scope), ('xlsx', 'list'))
        self.assertEqual(row.filters, {'search': 'Lead'})

    def test_what_was_exported_in_words(self):
        from apps.lead.models import LeadSource

        source = LeadSource.objects.create(name='Facebook')
        self._export(self.admin, f'?responded=false&source={source.pk}&search=ram&ordering=-created_at')
        self.client.force_authenticate(self.admin)
        what = self.client.get('/api/lead-exports/').data['results'][0]['what']
        self.assertEqual(what, 'Tab: New · Search: ram · Source: Facebook')

    def test_selected_leads(self):
        ids = list(Lead.objects.values_list('pk', flat=True)[:2])
        self._export(self.admin, f'?ids={ids[0]},{ids[1]}')
        row = LeadExport.objects.get()
        self.assertEqual((row.rows, row.scope, row.file_type, row.filters), (2, 'selected', 'csv', {}))

    def test_records_cannot_change(self):
        self._export(self.admin)
        row = LeadExport.objects.get()
        row.rows = 0
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()

    def test_no_email_when_setting_off(self):
        self._export(self.admin)
        self.assertFalse(EmailLog.objects.filter(kind=EmailLog.Kind.LEADS_EXPORTED).exists())

    def test_emails_other_active_admins_when_on(self):
        LeadExportSettings.objects.create(notify_admins=True)
        with self.captureOnCommitCallbacks():
            self._export(self.admin)
        sent = EmailLog.objects.filter(kind=EmailLog.Kind.LEADS_EXPORTED)
        self.assertEqual(list(sent.values_list('to_email', flat=True)), ['boss2@test.com'])
        self.assertEqual(sent.get().subject, 'Boss exported 3 leads')

    def test_clerk_export_emails_every_admin(self):
        LeadExportSettings.objects.create(notify_admins=True)
        clerk = rights(self.clerk, 'export_lead')
        self._export(clerk)
        self.assertEqual(
            set(EmailLog.objects.filter(kind=EmailLog.Kind.LEADS_EXPORTED).values_list('to_email', flat=True)),
            {'boss@test.com', 'boss2@test.com'},
        )

    def test_log_and_setting_are_admin_only(self):
        self._export(self.admin)
        self.client.force_authenticate(self.clerk)
        self.assertEqual(self.client.get('/api/lead-exports/').status_code, 403)
        self.assertEqual(self.client.get('/api/settings/lead-exports/').status_code, 403)
        self.client.force_authenticate(self.admin)
        response = self.client.get('/api/lead-exports/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['results'][0]['rows'], 3)
        self.assertEqual(self.client.get('/api/settings/lead-exports/').data['notify_admins'], False)
        response = self.client.put('/api/settings/lead-exports/', {'notify_admins': True}, format='json')
        self.assertEqual((response.status_code, response.data['notify_admins']), (200, True))
        self.assertEqual(self.client.put('/api/settings/lead-exports/', {'notify_admins': 'yes'}, format='json').status_code, 400)
        self.assertEqual(self.client.delete(f'/api/lead-exports/{LeadExport.objects.get().pk}/').status_code, 405)
