from django.contrib.auth.management import create_permissions
from django.db import migrations


def give_approve_right(apps, schema_editor):
    """Roles that edit payments approved the edits others ask for, so they keep doing it."""
    lead_app = apps.get_app_config('lead')
    lead_app.models_module = True
    create_permissions(lead_app, apps=apps, verbosity=0)
    lead_app.models_module = None
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    right = Permission.objects.get(content_type__app_label='lead', codename='approve_paymentchangerequest')
    for group in Group.objects.filter(
        permissions__content_type__app_label='lead', permissions__codename='change_payment',
    ).distinct():
        group.permissions.add(right)


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0093_payment_change_approve_right'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(give_approve_right, migrations.RunPython.noop),
    ]
