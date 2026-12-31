"""One super admin, and everyone else a user with roles (requirement 18).

- The super admin is the one active superuser. They need no rights: every
  check passes for them, they open every workspace, and only they change or
  delete their own account. Nobody becomes super admin through the API; the
  `set_super_admin <email>` command hands it over.
- Everyone else can do what the rights of their roles allow, nothing more.
  `is_staff` gives nothing in the app.
- Managing users is role-based too: someone with the user rights changes,
  deletes or invites only users whose rights they have all of themselves, and
  gives only roles whose rights they have (UserSerializer). So nobody can
  take over a stronger account or make one.

The former admins (staff) were given the "Administrator" role, which has
every right, so they kept what they could do (account migration 0015).
"""
from django.contrib.auth.models import Group, Permission
from django.db import transaction

ADMIN_ROLE = 'Administrator'
# Django's own models: no right of theirs is used in the app.
INTERNAL_APPS = ('admin', 'contenttypes', 'sessions')


def rights_of(user):
    """Every right the user holds, as 'app.codename' (from roles and their own)."""
    return set(user.get_all_permissions())


def rights_beyond(actor, target):
    """Rights the target holds that the actor doesn't: empty when the actor may manage them."""
    if actor.is_active and actor.is_superuser:
        return set()
    return rights_of(target) - rights_of(actor)


def every_right():
    return Permission.objects.exclude(content_type__app_label__in=INTERNAL_APPS)


def admin_role():
    """The Administrator role, made if missing, with every right."""
    group = Group.objects.filter(name__iexact=ADMIN_ROLE).first() or Group.objects.create(name=ADMIN_ROLE)
    group.permissions.add(*every_right())
    return group


def current():
    from apps.account.models import User

    return User.objects.filter(is_superuser=True, is_active=True).order_by('id').first()


@transaction.atomic
def hand_over(user):
    """Make `user` the super admin. Any other superuser becomes a user with the
    Administrator role and every workspace, so they lose nothing they could do."""
    from apps.account.models import User
    from apps.workspace.models import Workspace

    if not user.is_active:
        raise ValueError(f'{user.email} is switched off. Switch them on first.')
    others = list(User.objects.select_for_update().filter(is_superuser=True).exclude(pk=user.pk))
    role = admin_role() if others else None
    workspaces = list(Workspace.objects.all())
    for other in others:
        other.is_superuser = other.is_staff = False
        other.save(update_fields=['is_superuser', 'is_staff', 'updated_at'])
        other.groups.add(role)
        other.workspaces.add(*workspaces)
    user.is_superuser = user.is_staff = True
    user.save(update_fields=['is_superuser', 'is_staff', 'updated_at'])
    return others
