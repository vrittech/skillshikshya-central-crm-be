from django.db import migrations
from django.db.models import OuterRef, Subquery


def fill_enrollment(apps, schema_editor):
    """Every edit so far has its payment, so its enrollment is known."""
    PaymentChange = apps.get_model('lead', 'PaymentChange')
    Payment = apps.get_model('lead', 'Payment')
    PaymentChange.objects.filter(enrollment__isnull=True).update(
        enrollment_id=Subquery(Payment.objects.filter(pk=OuterRef('payment_id')).values('enrollment_id')[:1]),
    )


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0095_payment_change_outdated'),
    ]

    operations = [
        migrations.RunPython(fill_enrollment, migrations.RunPython.noop),
    ]
