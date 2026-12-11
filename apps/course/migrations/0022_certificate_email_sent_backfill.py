"""Certificates given before email_sent_at existed: fill it in from their emails,
so ones that were emailed don't show "Not sent". Each certificate email that was
queued (not skipped) is one attempt, as send() counts them now."""
from django.db import migrations
from django.db.models import Count, Max
from django.db.models.functions import Coalesce


def backfill(apps, schema_editor):
    Certificate = apps.get_model('course', 'Certificate')
    EmailLog = apps.get_model('global_config', 'EmailLog')
    rows = (
        EmailLog.objects.filter(kind='certificate', certificate__isnull=False)
        .exclude(status='skipped')
        .values('certificate_id')
        .annotate(attempts=Count('id'), last=Max(Coalesce('sent_at', 'created_at')))
    )
    for row in rows:
        Certificate.objects.filter(pk=row['certificate_id'], email_sent_at__isnull=True).update(
            email_sent_at=row['last'], email_attempts=row['attempts'],
        )


class Migration(migrations.Migration):

    dependencies = [
        ('course', '0021_certificate_email_and_chat'),
        ('global_config', '0015_certificate_email_and_chat'),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
