from django.contrib.auth.management import create_permissions
from django.db import migrations

# Name, kind, position.
STARTERS = [
    ('Not interested', 'not_interested', 0),
    ('Seems interested', '', 1),
    ('Enrolled', 'enrolled', 2),
    ('Interested in next batch', 'next_batch', 3),
]


def add_actions(apps, schema_editor):
    """The starting actions in each workspace; leads already set aside or converted get theirs."""
    Workspace = apps.get_model('workspace', 'Workspace')
    LeadAction = apps.get_model('lead', 'LeadAction')
    Lead = apps.get_model('lead', 'Lead')
    for workspace in Workspace.objects.all():
        if LeadAction._base_manager.filter(workspace=workspace).exists():
            continue
        made = {
            kind: LeadAction._base_manager.create(workspace=workspace, name=name, kind=kind, position=position)
            for name, kind, position in STARTERS
        }
        leads = Lead._base_manager.filter(workspace=workspace)
        for kind in ('not_interested', 'next_batch'):
            for lead in leads.filter(parked_as=kind, is_converted=False):
                Lead._base_manager.filter(pk=lead.pk).update(
                    action=made[kind], action_at=lead.parked_at, action_by_id=lead.parked_by_id,
                )
        for lead in leads.filter(is_converted=True):
            Lead._base_manager.filter(pk=lead.pk).update(
                action=made['enrolled'], action_at=lead.converted_at,
            )


def give_rights(apps, schema_editor):
    """Every role can assign itself to a lead and see the actions. Changing them is for admins."""
    lead_app = apps.get_app_config('lead')
    lead_app.models_module = True
    create_permissions(lead_app, apps=apps, verbosity=0)
    lead_app.models_module = None
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    rights = list(Permission.objects.filter(
        content_type__app_label='lead', codename__in=['assign_self', 'view_leadaction'],
    ))
    for group in Group.objects.all():
        group.permissions.add(*rights)


class Migration(migrations.Migration):

    dependencies = [
        ('lead', '0059_actions_missed_followups'),
        ('workspace', '0002_everyone_opens_every_workspace'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(add_actions, migrations.RunPython.noop),
        migrations.RunPython(give_rights, migrations.RunPython.noop),
    ]
