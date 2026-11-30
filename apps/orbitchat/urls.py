from django.urls import path

from apps.orbitchat.views import check_now, orbitchat_settings, orbitchat_switch, test_orbitchat

urlpatterns = [
    path('settings/orbitchat/', orbitchat_settings, name='settings-orbitchat'),
    path('settings/orbitchat/test/', test_orbitchat, name='settings-orbitchat-test'),
    path('settings/orbitchat/switch/', orbitchat_switch, name='settings-orbitchat-switch'),
    path('settings/orbitchat/check-now/', check_now, name='settings-orbitchat-check-now'),
]
