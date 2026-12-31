from rest_framework.exceptions import PermissionDenied

from apps.workspace.context import HEADER, current_workspace_id, default_workspace_id, set_workspace

QUIET_PATHS = ('/api/auth/', '/api/users/me/')


def open_workspace_ids(user):
    """The workspaces a user may open: the super admin every one, others theirs."""
    from apps.workspace.models import Workspace

    if user.is_active and user.is_superuser:
        return list(Workspace.objects.values_list('id', flat=True))
    return list(user.workspaces.values_list('id', flat=True))


def pick_request_workspace(request, user):
    """Move the request to the workspace in the X-Workspace header.

    Without the header the request stays in the default workspace, or the
    user's first one when they can't open the default.
    """
    from apps.workspace.models import Workspace

    allowed = open_workspace_ids(user)
    quiet = request.path.startswith(QUIET_PATHS)
    slug = (request.META.get(HEADER) or '').strip()
    workspace_id = None
    if slug:
        workspace_id = Workspace.objects.filter(slug=slug).values_list('id', flat=True).first()
        if workspace_id is None or workspace_id not in allowed:
            if not quiet:
                raise PermissionDenied(
                    detail={'detail': 'You cannot open this workspace.', 'code': 'workspace_denied'},
                )
            # Reading who you are still works, so the app can pick another one.
            workspace_id = None
    if workspace_id is None:
        workspace_id = default_workspace_id()
        if workspace_id not in allowed:
            if not allowed:
                # Signing in and out, and reading who you are, still work.
                if quiet:
                    return
                raise PermissionDenied(
                    detail={'detail': 'You have no workspace. Ask an admin.', 'code': 'workspace_denied'},
                )
            workspace_id = allowed[0]
    set_workspace(workspace_id)
    request.workspace_id = workspace_id


def open_workspaces(user):
    """The workspaces a user may open, in switcher order."""
    from apps.workspace.models import Workspace

    return Workspace.objects.filter(id__in=open_workspace_ids(user))


def can_open_q(workspace_id=None):
    """Users who may open the workspace (default: the current one)."""
    from django.db.models import Q

    workspace_id = workspace_id or current_workspace_id() or default_workspace_id()
    return Q(is_superuser=True) | Q(workspaces=workspace_id)
