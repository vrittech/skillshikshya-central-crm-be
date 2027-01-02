from django.db import migrations


def retire_edit_grant(apps, schema_editor):
    """Retire the role grant from 0090 without silently giving anyone approval rights."""
    group = apps.get_model('auth', 'Group')
    grant = group.permissions.through
    grant.objects.using(schema_editor.connection.alias).filter(
        permission__content_type__app_label='lead', permission__codename='add_paymentchange',
    ).delete()


class Migration(migrations.Migration):
    dependencies = [('lead', '0095_require_correction_enrollment')]

    operations = [migrations.RunPython(retire_edit_grant, migrations.RunPython.noop)]
