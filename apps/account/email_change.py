"""Changing a user's sign-in email.

The email is how someone signs in and resets their password, so it isn't
edited on the user form. It changes here, with a reason, and each change is
kept (EmailChangeRequest):

- Someone with account.approve_emailchangerequest (or the super admin)
  changes it at once, and approves or rejects what others asked for.
- Someone else with the right to change users (account.change_user) asks for
  it; it waits for an approval.
- Only the super admin changes the super admin's email, and nobody changes
  the email of a user who has rights they don't have
  (apps.account.super_admin).

When it changes, the user is signed out everywhere (their old sessions and
reset links stop working) and both the old and the new address get a notice.
"""
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.account.models import EmailChangeRequest, User
from apps.account.super_admin import rights_beyond
from apps.account.tokens import sign_out_everywhere

Status = EmailChangeRequest.Status
APPROVE = 'account.approve_emailchangerequest'


def can_approve(user):
    """Changes emails at once and decides what others asked for."""
    return bool(user and user.is_authenticated and user.has_perm(APPROVE))


def can_ask(actor, target):
    if target.is_superuser and not actor.is_superuser:
        raise PermissionDenied('Only the super admin can change the super admin’s email.')
    if not (can_approve(actor) or actor.has_perm('account.change_user')):
        raise PermissionDenied('You can’t change users.')
    if target.pk != actor.pk and rights_beyond(actor, target):
        raise PermissionDenied(f'You can’t change {target.name}’s email: they have rights you don’t have.')


def can_decide(actor, request):
    if not can_approve(actor):
        raise PermissionDenied('You can’t approve or reject email changes.')
    can_ask(actor, request.user)


def _check_free(email, user):
    if User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
        raise ValidationError({'new_email': ['Another user already signs in with this email.']})


@transaction.atomic
def ask(target, *, new_email, reason, actor):
    """Ask to change the email; a change by someone who may approve is approved straight away."""
    can_ask(actor, target)
    target = User.objects.select_for_update().get(pk=target.pk)
    new_email = User.objects.normalize_email((new_email or '').strip()).lower()
    if new_email == target.email.lower():
        raise ValidationError({'new_email': ['This is already their email.']})
    _check_free(new_email, target)
    if EmailChangeRequest.objects.filter(user=target, status=Status.PENDING).exists():
        raise ValidationError('An email change for this user is already waiting. Approve or reject it first.')
    change = EmailChangeRequest.objects.create(
        user=target, old_email=target.email, new_email=new_email, reason=reason.strip(), requested_by=actor,
    )
    if can_approve(actor):
        _apply(change, target, actor)
    return change


def _apply(change, user, actor):
    _check_free(change.new_email, user)
    user.email = change.new_email
    user.save(update_fields=['email', 'updated_at'])
    sign_out_everywhere(user)
    change.status = Status.APPROVED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    from apps.account.tasks import send_email_changed_task

    args = (user.name, change.old_email, change.new_email, actor.name if actor else '')
    transaction.on_commit(lambda: send_email_changed_task.delay(*args))


def _pending(change):
    change = EmailChangeRequest.objects.select_for_update().select_related('user').get(pk=change.pk)
    if change.status != Status.PENDING:
        raise ValidationError(f'This email change was already {change.get_status_display().lower()}.')
    return change


@transaction.atomic
def approve(change, *, actor):
    change = _pending(change)
    can_decide(actor, change)
    user = User.objects.select_for_update().get(pk=change.user_id)
    if user.email.lower() != change.old_email.lower():
        raise ValidationError('Their email changed since this was asked. Reject it and ask again.')
    _apply(change, user, actor)
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    change = _pending(change)
    can_decide(actor, change)
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = (reason or '').strip()
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    return change
