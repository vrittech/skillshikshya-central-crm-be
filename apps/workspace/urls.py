from django.urls import include, path
from rest_framework.routers import SimpleRouter

from apps.workspace.views import WorkspaceViewSet

router = SimpleRouter()
router.register('workspaces', WorkspaceViewSet, basename='workspace')

urlpatterns = [
    path('', include(router.urls)),
]
