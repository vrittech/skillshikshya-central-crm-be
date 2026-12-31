"""One super admin; everyone else a user with roles (requirement 18).

Before, every staff user (and superuser) could do everything. Now only the
super admin can: training@skillshikshya.com when that user exists and is
switched on, otherwise the oldest active superuser. Every other staff user
or superuser keeps what they could do through the new "Administrator" role
(every right) and every workspace, and is no longer staff or superuser.

Also adds the right to change emails at once and approve email changes,
which only admins had.
"""
from django.contrib.auth.management import create_permissions
from django.db import migrations
from django.db.models import Q

SUPER_ADMIN_EMAIL = 'training@skillshikshya.com'
ADMIN_ROLE = 'Administrator'
INTERNAL_APPS = ('admin', 'contenttypes', 'sessions')


def one_super_admin(apps, schema_editor):
    User = apps.get_model('account', 'User')
    privileged = User.objects.filter(Q(is_staff=True) | Q(is_superuser=True))
    if not privileged.exists():
        return
    # Every right must exist before the Administrator role gets them all.
    for app_config in apps.get_app_configs():
        app_config.models_module = True
        create_permissions(app_config, apps=apps, verbosity=0)
        app_config.models_module = None

    chosen = (
        User.objects.filter(email__iexact=SUPER_ADMIN_EMAIL, is_active=True).first()
        or User.objects.filter(is_superuser=True, is_active=True).order_by('id').first()
    )
    others = list(privileged.exclude(pk=chosen.pk) if chosen else privileged)
    if others:
        Group = apps.get_model('auth', 'Group')
        Permission = apps.get_model('auth', 'Permission')
        Workspace = apps.get_model('workspace', 'Workspace')
        role = Group.objects.filter(name__iexact=ADMIN_ROLE).first() or Group.objects.create(name=ADMIN_ROLE)
        role.permissions.add(*Permission.objects.exclude(content_type__app_label__in=INTERNAL_APPS))
        workspaces = list(Workspace.objects.all())
        for user in others:
            user.is_staff = user.is_superuser = False
            user.save(update_fields=['is_staff', 'is_superuser'])
            user.groups.add(role)
            user.workspaces.add(*workspaces)
    if chosen is not None:
        chosen.is_staff = chosen.is_superuser = True
        chosen.save(update_fields=['is_staff', 'is_superuser'])


class Migration(migrations.Migration):

    dependencies = [
        ('auth', '0012_alter_user_first_name_max_length'),
        ('contenttypes', '0002_remove_content_type_name'),
        ('account', '0014_email_change_requests'),
        ('branch', '0001_initial'),
        ('callminutes', '0004_workspace_not_editable'),
        ('course', '0028_certificate_template_page_size'),
        ('global_config', '0018_emaillog_batch'),
        ('invoices', '0010_new_rights'),
        ('lead', '0089_lead_preferred_batch'),
        ('orbitchat', '0005_workspace_not_editable'),
        ('otj', '0003_otj_completed'),
        ('student', '0009_new_rights'),
        ('tasks', '0001_initial'),
        ('workspace', '0002_everyone_opens_every_workspace'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='emailchangerequest',
            options={
                'ordering': ['-created_at'],
                'permissions': [('approve_emailchangerequest', 'Can change emails at once and approve email changes')],
            },
        ),
        migrations.RunPython(one_super_admin, migrations.RunPython.noop),
    ]
