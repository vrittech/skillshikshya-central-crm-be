from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone


class UserManager(BaseUserManager):
    def create_user(self, email, name, password=None, **extra_fields):
        if not email:
            raise ValueError('Email is required')
        email = self.normalize_email(email)
        user = self.model(email=email, name=name, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, name, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        return self.create_user(email, name, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    name = models.CharField(max_length=255)
    email = models.EmailField(max_length=255, unique=True)
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='users',
    )
    daily_call_target_min = models.IntegerField(null=True, blank=True)
    monthly_enrollment_target = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # The workspaces this user may open (admins open every one).
    workspaces = models.ManyToManyField('workspace.Workspace', blank=True, related_name='users')
    designation = models.CharField(max_length=150, null=True, blank=True)
    phone = models.CharField(max_length=20, null=True, blank=True)
    shift_start = models.TimeField(null=True, blank=True)
    shift_end = models.TimeField(null=True, blank=True)
    custom_weekly_offs = models.BooleanField(default=False)

    work_sun = models.BooleanField(default=False)
    work_mon = models.BooleanField(default=False)
    work_tue = models.BooleanField(default=False)
    work_wed = models.BooleanField(default=False)
    work_thu = models.BooleanField(default=False)
    work_fri = models.BooleanField(default=False)
    work_sat = models.BooleanField(default=False)

    exclude_from_calls = models.BooleanField(default=False)
    exclude_from_enrollment = models.BooleanField(default=False)

    is_active = models.BooleanField(default=True)
    # Only lets the super admin into Django's /admin/ pages. It gives nothing in
    # the app: the super admin (is_superuser) has every right, everyone else
    # the rights of their roles (requirement 18).
    is_staff = models.BooleanField(default=False)
    # False for someone added in the app until they open their invite and set a
    # password; they can't sign in before that.
    email_verified = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['name']

    class Meta:
        db_table = 'users'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    @property
    def is_super_admin(self):
        """The one user who needs no rights (apps.account.super_admin)."""
        return self.is_active and self.is_superuser

    @property
    def call_seconds_balance(self):
        """Call seconds left in the current workspace (each workspace has its own)."""
        from apps.callminutes.balances import balance_of

        return balance_of(self)


class EmailChangeRequest(models.Model):
    """A change to a user's sign-in email (apps.account.email_change).

    A change by someone with the approve right (or the super admin) is
    approved at once; one asked for by someone else with user rights waits for
    them. Kept for the record.
    """

    class Status(models.TextChoices):
        PENDING = 'pending', 'Waiting for approval'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='email_changes')
    old_email = models.EmailField(max_length=255)
    new_email = models.EmailField(max_length=255)
    reason = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='email_changes_requested',
    )
    decided_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='email_changes_decided',
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    reject_reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'email_change_requests'
        ordering = ['-created_at']
        permissions = [('approve_emailchangerequest', 'Can change emails at once and approve email changes')]

    def __str__(self):
        return f'{self.old_email} → {self.new_email}'
