"""Every workspace gets an "Online counseling" source, the one the Online
counseling page's Add lead picks. Leads with it show as Online counseling on
the dashboard and follow-ups (apps/lead/origin.py). A workspace that already
has a counseling source keeps it.
"""
from django.db import migrations

NAME = 'Online counseling'


def add(apps, schema_editor):
    Workspace = apps.get_model('workspace', 'Workspace')
    LeadSource = apps.get_model('lead', 'LeadSource')
    for workspace_id in Workspace.objects.values_list('id', flat=True):
        if not LeadSource.objects.filter(workspace_id=workspace_id, name__iregex=r'counsel').exists():
            LeadSource.objects.create(workspace_id=workspace_id, name=NAME)


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0055_call_not_received_status'),
        ('workspace', '0002_everyone_opens_every_workspace'),
    ]

    operations = [
        migrations.RunPython(add, migrations.RunPython.noop),
    ]
