"""Leads exports: each one is recorded, and admins can be emailed about it.

Exporting needs the "Can export leads" right (lead.export_lead). Every export
adds a LeadExport row: who, when, how many leads, the file type, and what was
exported (the selected leads, or the list or Ledger with its tab, search and
filters).
With Settings › Lead exports › "Email admins when leads are exported" on,
every active admin except the one who exported gets an email.
"""
from django.contrib.auth import get_user_model

from apps.global_config.mailer import queue_email
from apps.global_config.models import EmailLog, LeadExportSettings
from apps.course.models import Course
from apps.lead.models import LeadAction, LeadExport, LeadPriority, LeadSource, LeadStatus
from apps.workspace.context import workspace_or_default
from apps.workspace.models import Workspace

# Query params that only shape the file or the page, not which leads.
NOT_FILTERS = {'ids', 'file_type', 'page', 'page_size', 'format', 'ordering'}

TABS = {('ledger', 'true'): 'Ledger', ('responded', 'true'): 'Responded', ('responded', 'false'): 'New', ('dead', 'true'): 'Dead'}

LABELS = {
    'search': 'Search', 'assigned_counselor': 'Counselor', 'primary_course': 'Course',
    'source': 'Source', 'status': 'Status', 'priority': 'Priority', 'action': 'Tab',
    'origin': 'Origin', 'enrollment_status': 'Enrollment', 'created_date': 'Added',
    'from_date': 'From', 'to_date': 'To', 'next_followup_at__lte': 'Follow-up by',
    'sheet_enrolled': 'Enrolled', 'sheet_call_status': 'Call status', 'sheet_course': 'Course',
    'sheet_highlight': 'Highlight', 'ledger_year': 'Year',
}
YES_NO = {'true': 'Yes', 'false': 'No'}


def _model(key):
    """The model a filter's id points at, or None."""
    return {
        'assigned_counselor': get_user_model(), 'primary_course': Course, 'source': LeadSource,
        'status': LeadStatus, 'priority': LeadPriority, 'action': LeadAction,
    }.get(key)


def filters_text(export):
    """What was exported, in words: "Selected leads", or the list's tab and filters."""
    if export.scope == LeadExport.Scope.SELECTED:
        return 'Selected leads'
    parts = []
    # The tab first, then the filters in the list's order (the stored order isn't kept).
    order = ['ledger', 'responded', 'dead', 'action', *LABELS]
    keys = sorted(export.filters, key=lambda k: order.index(k) if k in order else len(order))
    for key in keys:
        value = export.filters[key]
        values = value if isinstance(value, list) else [value]
        tab = TABS.get((key, str(value).lower()))
        if tab:
            parts.append(f'Tab: {tab}')
            continue
        model = _model(key)
        if model is not None:
            ids = [int(v) for v in values if str(v).isdigit()]
            found = {o.pk: str(getattr(o, 'name', '') or getattr(o, 'email', '') or o)
                     for o in model._base_manager.filter(pk__in=ids)}
            values = [found.get(int(v), v) if str(v).isdigit() else v for v in values]
        elif key == 'sheet_enrolled':
            values = [YES_NO.get(str(v).lower(), v) for v in values]
        parts.append(f"{LABELS.get(key, key.replace('_', ' ').capitalize())}: {', '.join(map(str, values))}")
    return ' · '.join(parts) or 'All leads'


def _name(user):
    return (getattr(user, 'name', '') or getattr(user, 'email', '') or '').strip()


def record(request, *, rows, file_type, ids, extra=None):
    params = request.query_params
    filters = {k: params.getlist(k) if len(params.getlist(k)) > 1 else params.get(k)
               for k in params if k not in NOT_FILTERS and params.get(k) not in (None, '')}
    filters = {**(extra or {}), **filters}
    export = LeadExport.objects.create(
        exported_by=request.user,
        exported_by_name=_name(request.user),
        rows=rows,
        file_type='xlsx' if file_type == 'xlsx' else 'csv',
        scope=LeadExport.Scope.SELECTED if ids else LeadExport.Scope.LIST,
        filters=filters,
    )
    settings_row = LeadExportSettings.load()
    if settings_row is not None and settings_row.notify_admins:
        notify_admins(export)
    return export


def admins(exclude=None):
    """Who hears about an export: the super admin and everyone who may see the export log."""
    from django.contrib.auth.models import Permission
    from django.db.models import Q

    perm = Permission.objects.filter(content_type__app_label='lead', codename='view_leadexport').first()
    who = Q(is_superuser=True)
    if perm is not None:
        who |= Q(user_permissions=perm) | Q(groups__permissions=perm)
    users = get_user_model().objects.filter(who, is_active=True).exclude(email='').distinct()
    if exclude is not None:
        users = users.exclude(pk=exclude)
    return users.order_by('id')


def notify_admins(export):
    from apps.lead.emails import _frontend, when

    workspace = Workspace.objects.filter(pk=export.workspace_id or workspace_or_default()).first()
    file_label = 'Excel' if export.file_type == 'xlsx' else 'CSV'
    subject = f'{export.exported_by_name} exported {export.rows} leads'
    url = f'{_frontend()}/settings?section=lead-exports'
    if workspace is not None:
        url += f'&workspace={workspace.slug}'
    sent = []
    for admin in admins(exclude=export.exported_by_id):
        sent.append(queue_email(
            EmailLog.Kind.LEADS_EXPORTED,
            to=admin.email,
            subject=subject,
            template='lead/emails/leads_exported.html',
            context={
                'admin_name': _name(admin),
                'exported_by': export.exported_by_name,
                'rows_count': export.rows,
                'exports_url': url,
                'rows': [
                    ('Exported by', export.exported_by_name),
                    ('When', when(export.created_at)),
                    ('Leads', str(export.rows)),
                    ('File', file_label),
                    ('What', filters_text(export)),
                    ('Workspace', workspace.name if workspace else ''),
                ],
            },
            user=export.exported_by,
        ))
    return sent
