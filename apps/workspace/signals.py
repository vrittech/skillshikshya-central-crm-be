"""A new user can open every workspace unless they are given only some.

The Users API sets the workspaces it was asked for right after; this covers
users made anywhere else (the shell, Django admin, imports, tests).
"""
from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid='workspace_default_for_new_user')
def default_workspace_for_new_user(sender, instance, created, raw=False, **kwargs):
    if not created or raw:
        return
    from apps.workspace.models import Workspace

    if not instance.workspaces.exists():
        instance.workspaces.set(Workspace.objects.all())
