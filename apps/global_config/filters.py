"""Branch walls, for the lists that have them (the Calls page).

A branch user sees their own branch's rows. The super admin sees every branch
and can narrow to one with ?branch_id=. A view opts in by listing
BranchFilterBackend in `filter_backends`; every read that goes through
`self.filter_queryset(...)` (list, detail, summary, export) is then walled the
same way.
"""
from rest_framework.filters import BaseFilterBackend

from apps.global_config.permissions import is_super_admin


def sees_every_branch(user):
    """True for the super admin. Rights come from roles, and no role crosses branches."""
    return is_super_admin(user)


def walled_branch_id(user):
    """The branch a user is kept inside, or None when nothing keeps them in one."""
    if sees_every_branch(user):
        return None
    return getattr(user, 'branch_id', None)


def picked_branch_id(request):
    """The branch picked with ?branch_id, or None for every branch."""
    picked = request.query_params.get('branch_id', '')
    return int(picked) if picked.isdigit() else None


def new_record_branch(user, lead=None):
    """The branch a new row belongs to: a branch user's own, else the lead's."""
    if walled_branch_id(user) is not None:
        return user.branch
    return lead.branch if lead is not None else None


class BranchFilterBackend(BaseFilterBackend):
    """Branch users see their branch's rows; the super admin sees all, or one with ?branch_id.

    A ?branch_id sent by a branch user is ignored: they stay in their own.
    Known gap, kept as it was (see the pull request): a user who is not the
    super admin and has no branch is not walled at all.
    """

    def filter_queryset(self, request, queryset, view):
        if sees_every_branch(request.user):
            branch_id = picked_branch_id(request)
        else:
            branch_id = walled_branch_id(request.user)
        if branch_id is None:
            return queryset
        branch_field = getattr(view, 'branch_field', 'branch')
        return queryset.filter(**{f'{branch_field}_id': branch_id})
