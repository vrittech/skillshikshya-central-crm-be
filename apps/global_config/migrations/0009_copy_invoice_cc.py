"""The addresses copied on invoice, receipt and Teams emails move from the
invoice email settings to each automatic email (Email templates › Automatic)."""
from django.db import migrations


def _addresses(emails):
    out = []
    for email in emails or []:
        email = str(email).strip().lower()
        if email and email not in out:
            out.append(email)
    return out


def copy_cc(apps, schema_editor):
    InvoiceEmailConfig = apps.get_model('invoices', 'InvoiceEmailConfig')
    AutoEmail = apps.get_model('global_config', 'AutoEmail')
    for config in InvoiceEmailConfig.objects.all():
        money = _addresses(config.cc_emails) if config.is_active else []
        teams = _addresses(config.teams_cc_emails)
        for kind, cc in (('enrollment_confirmed', money), ('payment_received', money), ('teams_account', teams)):
            if cc:
                AutoEmail.objects.update_or_create(
                    workspace_id=config.workspace_id, kind=kind, defaults={'cc': cc},
                )


class Migration(migrations.Migration):
    dependencies = [
        ('global_config', '0008_email_design_and_auto_emails'),
        ('invoices', '0008_invoiceemailconfig_teams_cc_emails'),
    ]

    operations = [migrations.RunPython(copy_cc, migrations.RunPython.noop)]
