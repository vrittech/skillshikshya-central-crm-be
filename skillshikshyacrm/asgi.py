"""
ASGI config: the realtime service (docker-compose: realtime), which serves the
browsers' live connection at /ws/live/ (apps.live). The API itself runs on
gunicorn (wsgi.py).
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'skillshikshyacrm.settings')

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402

from apps.live.routing import websocket_urlpatterns  # noqa: E402

application = ProtocolTypeRouter({
    'http': django_asgi_app,
    # Only pages served from our own host may connect.
    'websocket': AllowedHostsOriginValidator(URLRouter(websocket_urlpatterns)),
})
