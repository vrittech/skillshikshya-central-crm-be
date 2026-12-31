"""Who may do what: role-based (requirement 18).

There is one super admin (an active superuser: User.is_super_admin). They
need no rights and can do everything. Everyone else is a user who can do
exactly what the rights of their roles (Django groups) allow. `is_staff`
gives nothing in the API.
"""
from rest_framework.permissions import SAFE_METHODS, AllowAny, BasePermission


def is_super_admin(user):
    """The one user who needs no rights."""
    return bool(user and user.is_authenticated and user.is_active and user.is_superuser)


class IsStaffOrHasPermission(BasePermission):
    """Saves need the model's add / change / delete right; reads are left to
    ReadRights. The super admin passes. (The name is from before roles.)"""

    perms_map = {
        'GET': [],
        'OPTIONS': [],
        'HEAD': [],
        'POST': ['%(app_label)s.add_%(model_name)s'],
        'PUT': ['%(app_label)s.change_%(model_name)s'],
        'PATCH': ['%(app_label)s.change_%(model_name)s'],
        'DELETE': ['%(app_label)s.delete_%(model_name)s'],
    }

    def get_required_permissions(self, method, model_cls):
        if method not in self.perms_map:
            raise ValueError(f'Invalid method: {method}')
        return [perm % {
            'app_label': model_cls._meta.app_label,
            'model_name': model_cls._meta.model_name,
        } for perm in self.perms_map[method]]

    def has_permission(self, request, view):
        if not request.user.is_authenticated:
            return False
        if is_super_admin(request.user):
            return True
        if request.method in SAFE_METHODS:
            return True
        if hasattr(view, 'queryset') and view.queryset is not None:
            model_cls = view.queryset.model
        elif hasattr(view, 'get_queryset'):
            model_cls = view.get_queryset().model
        else:
            return True
        perms = self.get_required_permissions(request.method, model_cls)
        return request.user.has_perms(perms)


def needs(perm):
    """Permission class for one action: a user with this right (the super admin has every right)."""

    class Needs(BasePermission):
        def has_permission(self, request, view):
            return can(request.user, perm)

    return Needs


def needs_any(*perms):
    """Permission class for one action: a user with any one of these rights."""

    class NeedsAny(BasePermission):
        def has_permission(self, request, view):
            return can(request.user, tuple(perms))

    return NeedsAny


# Reads -----------------------------------------------------------------
#
# A read (GET, HEAD, OPTIONS) needs a view right, the same way a save needs
# add, change or delete. These rules decide which kinds of record a user sees.

OPEN = 'open'    # a pick list every signed-in user's forms need
STAFF = 'staff'  # the super admin only
PUBLIC = 'public'  # anyone, signed in or not: the page an invite links to
NO_READ_MESSAGE = "You don't have permission to see this."


def can(user, right):
    """True when the user holds this right. The super admin holds every right.

    A tuple of rights means any one of them."""
    if not (user and user.is_authenticated):
        return False
    if right == OPEN or is_super_admin(user):
        return True
    if right == STAFF:
        return False
    if isinstance(right, (tuple, list)):
        return any(user.has_perm(one) for one in right)
    return user.has_perm(right)


def screen(right):
    """Permission class for a function view whose reads and saves need the same
    right, e.g. a Settings page: a user with `right` (a tuple: any one)."""

    class Screen(BasePermission):
        read_right = right
        message = "You don't have permission to do this."

        def has_permission(self, request, view):
            return can(request.user, right)

    return Screen


class ReadRights:
    """Mixin for class views: reads need `read_perm`, or `read_perms[action]`.

    read_perm is the right every read of the view needs ('lead.view_payment'),
    OPEN for a pick list or STAFF. read_perms gives one action its own right:
    {'money': 'course.view_batchcost'}. A read with no rule is refused, and a
    test checks that every read address has one.
    """

    read_perm = None
    read_perms = {}

    def read_right(self):
        return self.read_perms.get(getattr(self, 'action', None), self.read_perm)

    def check_permissions(self, request):
        super().check_permissions(request)
        if request.method in SAFE_METHODS:
            right = self.read_right()
            if right is None or not can(request.user, right):
                self.permission_denied(request, message=NO_READ_MESSAGE, code='no_read_right')


class PublicReads(AllowAny):
    """For a view anyone may read, signed in or not."""

    read_right = PUBLIC


def reads(right):
    """Permission class for a function view: its reads need this right (or OPEN)."""

    class Reads(BasePermission):
        read_right = right
        message = NO_READ_MESSAGE

        def has_permission(self, request, view):
            return request.method not in SAFE_METHODS or can(request.user, right)

    return Reads
