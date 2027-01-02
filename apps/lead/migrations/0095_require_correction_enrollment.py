from django.db import migrations, models


class Migration(migrations.Migration):
    # Apply after the data migration has committed its foreign-key updates.
    dependencies = [('lead', '0094_backfill_correction_enrollments')]

    operations = [
        migrations.AlterField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(on_delete=models.CASCADE, related_name='payment_changes', to='lead.enrollment'),
        ),
        migrations.AddConstraint(
            model_name='paymentchange',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'pending')), fields=('payment',), name='one_pending_payment_change'),
        ),
    ]
