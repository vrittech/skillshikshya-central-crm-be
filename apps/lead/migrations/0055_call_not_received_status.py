"""Every workspace gets a "Call not received" status, the one the side panel's
Call not received chip sets. A workspace that already has a status of that
name keeps it. It sorts first, so it adds nothing to the lead score.
"""
from django.db import migrations

NAME = 'Call not received'


def add(apps, schema_editor):
    Workspace = apps.get_model('workspace', 'Workspace')
    LeadStatus = apps.get_model('lead', 'LeadStatus')
    for workspace_id in Workspace.objects.values_list('id', flat=True):
        if not LeadStatus.objects.filter(workspace_id=workspace_id, name__iexact=NAME).exists():
            LeadStatus.objects.create(workspace_id=workspace_id, name=NAME, color='#6b7280', sort_order=0)


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0054_dead_leads'),
        ('workspace', '0002_everyone_opens_every_workspace'),
    ]

    operations = [
        migrations.RunPython(add, migrations.RunPython.noop),
    ]
