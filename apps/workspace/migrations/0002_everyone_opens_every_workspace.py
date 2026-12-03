"""Every user can open every workspace (Master class as well as B2C).

Admins can still take a workspace away from someone on the Users page.
"""
from django.db import migrations


def give_every_workspace(apps, schema_editor):
    User = apps.get_model('account', 'User')
    Workspace = apps.get_model('workspace', 'Workspace')
    Access = User.workspaces.through

    workspace_ids = list(Workspace.objects.values_list('id', flat=True))
    have = set(Access.objects.values_list('user_id', 'workspace_id'))
    Access.objects.bulk_create([
        Access(user_id=user_id, workspace_id=workspace_id)
        for user_id in User.objects.values_list('id', flat=True)
        for workspace_id in workspace_ids
        if (user_id, workspace_id) not in have
    ])


class Migration(migrations.Migration):

    dependencies = [
        ('workspace', '0001_initial'),
        ('account', '0013_user_workspaces'),
    ]

    operations = [
        migrations.RunPython(give_every_workspace, migrations.RunPython.noop),
    ]
