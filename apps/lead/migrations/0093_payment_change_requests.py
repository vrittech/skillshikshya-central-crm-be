import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def fill_enrollment(apps, schema_editor):
    """The requests made so far all still have their payment."""
    PaymentChangeRequest = apps.get_model('lead', 'PaymentChangeRequest')
    for change in PaymentChangeRequest._base_manager.select_related('payment'):
        change.enrollment_id = change.payment.enrollment_id
        change.save(update_fields=['enrollment'])


def drop_old_rights(apps, schema_editor):
    """Asking now needs lead.change_payment, and approving has its own right."""
    Permission = apps.get_model('auth', 'Permission')
    Permission.objects.filter(
        content_type__app_label='lead',
        codename__in=[f'{action}_paymentchange' for action in ('add', 'change', 'delete', 'view')],
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('lead', '0092_sheet_row_edits'),
    ]

    operations = [
        migrations.RenameModel('PaymentChange', 'PaymentChangeRequest'),
        migrations.RenameField('PaymentChangeRequest', 'before', 'snapshot'),
        migrations.RenameField('PaymentChangeRequest', 'after', 'changes'),
        migrations.AddField(
            model_name='paymentchangerequest',
            name='enrollment',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='payment_change_requests', to='lead.enrollment'),
        ),
        migrations.RunPython(fill_enrollment, migrations.RunPython.noop),
        migrations.RunPython(drop_old_rights, migrations.RunPython.noop),
    ]
