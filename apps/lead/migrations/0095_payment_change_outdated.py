import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0094_approve_payment_change_right'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentchange',
            name='enrollment',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.CASCADE, related_name='payment_changes',
                to='lead.enrollment',
            ),
        ),
        migrations.AlterField(
            model_name='paymentchange',
            name='payment',
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='changes', to='lead.payment',
            ),
        ),
    ]
