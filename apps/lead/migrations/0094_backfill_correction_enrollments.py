from django.db import migrations, models


def keep_enrollment(apps, schema_editor):
    changes = apps.get_model('lead', 'PaymentChange').objects.using(schema_editor.connection.alias)
    payments = apps.get_model('lead', 'Payment').objects.using(schema_editor.connection.alias)
    changes.update(enrollment_id=models.Subquery(
        payments.filter(pk=models.OuterRef('payment_id')).values('enrollment_id')[:1]
    ))
    # Older requests stored only changed fields. Their original state cannot be verified.
    changes.filter(status='pending').update(status='outdated')


class Migration(migrations.Migration):
    dependencies = [('lead', '0093_payment_corrections')]

    operations = [migrations.RunPython(keep_enrollment, migrations.RunPython.noop)]
