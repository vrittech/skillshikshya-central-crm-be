from django.urls import path

from apps.global_config.settings_views import (
    certificate_settings, email_settings, fonepay_settings, lead_export_settings, organisation_settings, storage_settings, test_email, test_storage,
    test_tidycal, tidycal_live_updates, tidycal_settings,
)

urlpatterns = [
    path('settings/storage/', storage_settings, name='settings-storage'),
    path('settings/storage/test/', test_storage, name='settings-storage-test'),
    path('settings/email/', email_settings, name='settings-email'),
    path('settings/email/test/', test_email, name='settings-email-test'),
    path('settings/tidycal/', tidycal_settings, name='settings-tidycal'),
    path('settings/tidycal/test/', test_tidycal, name='settings-tidycal-test'),
    path('settings/tidycal/live-updates/', tidycal_live_updates, name='settings-tidycal-live-updates'),
    path('settings/fonepay/', fonepay_settings, name='settings-fonepay'),
    path('settings/organisation/', organisation_settings, name='settings-organisation'),
    path('settings/lead-exports/', lead_export_settings, name='settings-lead-exports'),
    path('settings/certificate/', certificate_settings, name='settings-certificate'),
]
