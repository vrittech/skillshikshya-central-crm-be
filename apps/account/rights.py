"""The rights a role can be given: what Settings › Roles offers.

Every right the server checks is here, in sections, each with a short label
and, where the name says too little, a description. A test
(apps.account.test_rights) fails when a view checks a right that is missing.

The super admin needs no rights: they can do everything. Everyone else can
do only what their roles' rights allow (requirement 18).

SECTIONS is the order of the Roles screen: (section, [(model, only)]).
`model` is 'app_label.model'. `only` lists the codenames offered when not
all of that model's rights do something; None offers them all.
"""
from django.contrib.auth.models import Permission
from django.db.models import Q

from apps.global_config.permissions import is_super_admin

ALL = None

# Settings pages: their reads and saves need the one "change" right.
SETTINGS = ['change']

SECTIONS = [
    ('Leads', [
        ('lead.lead', ALL),
        ('lead.leadcourseinterest', ALL),
        ('lead.leadcall', ALL),
        ('lead.leadactivity', ALL),
        ('lead.followup', ALL),
        ('lead.leaddocument', ALL),
        ('lead.voicenote', ALL),
        ('lead.leadexport', ['view_leadexport']),
    ]),
    ('Lead setup', [
        ('lead.leadstatus', ALL),
        ('lead.leadsource', ALL),
        ('lead.campaign', ALL),
        ('lead.leadpriority', ALL),
        ('lead.leadtag', ALL),
        ('lead.leadaction', ALL),
        ('lead.sector', ALL),
        ('lead.learningmode', ALL),
        ('lead.institution', ALL),
        ('lead.province', ALL),
        ('lead.city', ALL),
    ]),
    ('Email, SMS and WhatsApp', [
        ('lead.emailtemplate', ALL),
        ('lead.message', ['send_sms', 'send_whatsapp']),
        ('lead.messagetemplate', ALL),
        ('lead.messagebatch', ['change_messagebatch']),
        ('lead.automation', ALL),
        ('global_config.autoemail', ['change_autoemail']),
        ('global_config.emaildesign', ['change_emaildesign']),
    ]),
    ('Students and enrollments', [
        # Branches are switched off, so moving a student to another branch is not offered.
        ('student.student', ['add_student', 'change_student', 'delete_student', 'view_student', 'transfer_student']),
        ('student.studentdocument', ALL),
        ('lead.enrollment', ALL),
        ('lead.teamslicence', ALL),
        ('lead.teamsaccount', ALL),
    ]),
    ('Courses and batches', [
        ('course.course', ALL),
        ('course.coursecategory', ALL),
        ('course.coursebatch', ALL),
        ('course.batch', ALL),
        ('course.batchcost', ALL),
        ('course.batchclosing', ALL),
        # Giving and cancelling certificates use the enrollment rights.
        ('course.certificate', ['issue_early', 'choose_chat_notices', 'delete_certificate']),
        ('course.certificatetemplate', ALL),
    ]),
    ('Refunds', [
        ('lead.refundcase', ALL),
    ]),
    ('Money', [
        ('lead.payment', ALL),
        # Correcting a payment, two-person: lead.change_payment asks, this approves.
        # (add_paymentchange is the superseded "ask" right, kept so existing roles
        # that hold it still see it on the screen.)
        ('lead.paymentchange', ['add_paymentchange', 'approve_paymentchangerequest']),
        ('lead.paymentplan', ALL),
        ('lead.installment', ALL),
        ('lead.adjustment', ALL),
        ('invoices.invoice', ALL),
        ('lead.paymentaccount', ALL),
    ]),
    ('Mentors', [
        # Mentors teach B2B trainings and course batches in every workspace.
        ('lead.mentor', ALL),
        ('lead.mentorpayment', ALL),
    ]),
    ('B2B', [
        ('lead.visit', ALL),
        ('lead.training', ALL),
        ('lead.expense', ALL),
    ]),
    ('OTJ', [
        ('otj.partner', ALL),
        ('otj.otjbatch', ALL),
        ('otj.otjmember', ALL),
        ('otj.otjpayment', ALL),
    ]),
    ('Tasks and call minutes', [
        # Everyone works their own tasks; these see or change everyone's.
        ('tasks.task', ['view_all_tasks', 'change_all_tasks']),
        ('callminutes.callminutestransaction', ['add_callminutestransaction', 'view_callminutestransaction']),
        ('lead.notification', ALL),
    ]),
    ('Users, roles and workspaces', [
        ('account.user', ALL),
        ('account.emailchangerequest', ['approve_emailchangerequest']),
        ('auth.group', ['add_group', 'change_group', 'delete_group']),
        ('workspace.workspace', ['add_workspace', 'change_workspace', 'delete_workspace']),
    ]),
    ('Settings', [
        ('global_config.organisationsettings', ['change_organisationsettings']),
        ('global_config.emailsettings', ['change_emailsettings']),
        ('global_config.storagesettings', ['change_storagesettings']),
        ('global_config.certificatesettings', ['change_certificatesettings']),
        ('global_config.leadexportsettings', ['change_leadexportsettings']),
        ('global_config.tidycalsettings', ['change_tidycalsettings']),
        ('global_config.fonepaysettings', ['change_fonepaysettings']),
        ('global_config.messagingsettings', ['change_messagingsettings']),
        ('orbitchat.orbitchatsettings', ['change_orbitchatsettings']),
    ]),
]

# Group headings where the model's own name reads badly.
TITLES = {
    'lead.leadcourseinterest': 'Enquiries',
    'lead.leadactivity': 'Notes',
    'lead.followup': 'Follow-ups',
    'lead.leadcall': 'Calls',
    'lead.leadexport': 'Lead exports',
    'lead.leadaction': 'Actions',
    'lead.message': 'SMS and WhatsApp',
    'lead.messagetemplate': 'Saved SMS / WhatsApp texts',
    'lead.messagebatch': 'SMS / WhatsApp sends',
    'lead.automation': 'Automations',
    'global_config.autoemail': 'Automatic emails',
    'global_config.emaildesign': 'Email design',
    'lead.teamslicence': 'Teams licences',
    'lead.teamsaccount': 'Teams accounts',
    'course.coursebatch': 'Batches',
    'course.batch': 'Shifts',
    'lead.adjustment': 'Money entries',
    'lead.mentorpayment': 'Mentor payments (batches)',
    'lead.paymentchange': 'Payment corrections',
    'lead.refundcase': 'Refund cases',
    'otj.otjbatch': 'OTJ batches',
    'otj.otjmember': 'OTJ members',
    'otj.otjpayment': 'OTJ payments',
    'callminutes.callminutestransaction': 'Call minutes',
    'account.user': 'Users',
    'account.emailchangerequest': 'Email changes',
    'auth.group': 'Roles',
    'workspace.workspace': 'Workspaces',
    'global_config.organisationsettings': 'Settings › Organisation',
    'global_config.emailsettings': 'Settings › Email (SMTP)',
    'global_config.storagesettings': 'Settings › Cloud storage',
    'global_config.certificatesettings': 'Settings › Certificates',
    'global_config.leadexportsettings': 'Settings › Lead exports',
    'global_config.tidycalsettings': 'Settings › TidyCal',
    'global_config.fonepaysettings': 'Settings › Fonepay',
    'global_config.messagingsettings': 'Settings › SMS and WhatsApp',
    'orbitchat.orbitchatsettings': 'Settings › Orbit chat',
}

# (label, description) where "See / Add / Edit / Delete" says too little.
LABELS = {
    'lead.view_lead': ('See', 'Open the Leads list and lead pages. Also the overview reports.'),
    'lead.assign_self': ('Assign themselves', 'Take an unassigned lead.'),
    'lead.transfer_lead': ('Move to another workspace', 'Move leads that are not students.'),
    'lead.export_lead': ('Export', 'Download the Leads list as Excel or CSV.'),
    'lead.purge_lead': ('Delete for good', 'Empty a lead out of the recycle bin. It can’t be brought back.'),
    'lead.view_leadexport': ('See the export log', 'Settings › Lead exports: who exported which leads.'),
    'lead.send_email': ('Send emails', 'Email one lead, or many at once.'),
    'lead.send_sms': ('Send SMS', 'To one lead, or many at once.'),
    'lead.send_whatsapp': ('Send WhatsApp messages', 'To one lead, or many at once.'),
    'lead.change_messagebatch': ('Stop anyone’s send', 'Everyone can stop the sends they started.'),
    'global_config.change_autoemail': (
        'Manage', 'Email templates › Automatic: the words, switches and CC of every automatic email, and '
        'the payment reminders (days, SMS and WhatsApp).'),
    'global_config.change_emaildesign': ('Manage', 'Email templates › Design: logo, colours and footer.'),
    'student.transfer_student': (
        'Move to another workspace', 'The student and their lead move. Enrollments, payments, invoices and '
        'certificates stay in the old workspace, still linked to the student.'),
    'lead.change_sale_agent': ('Change the counselor of a sale', 'Who gets the credit for an enrollment.'),
    'course.issue_early': ('Issue early', 'Give a certificate before the batch is complete.'),
    'course.choose_chat_notices': ('Choose Google Chat notices', 'When giving certificates.'),
    'lead.view_payment': ('See', 'Payments, and the money reports: revenue, who owes, batch profit.'),
    'lead.change_payment': ('Edit', 'Ask to correct a payment (amount, date, account, reference, note), with a '
                            'reason: someone else approves it. Also confirm, void, move to another account and '
                            'make a new receipt.'),
    'lead.view_refundcase': ('See all', 'The Refunds section with every case, and the refund report. Without '
                             'it, a user sees only the cases given to them or that they opened.'),
    'lead.add_refundcase': ('Open a case', 'Pick a student and open a refund case: amount asked, reason, files, '
                            'and the counselor who calls them.'),
    'lead.change_refundcase': ('Edit', 'Change an open case (amount asked, reason, parent’s number, who it is '
                               'given to, files) and log calls on any open case.'),
    'lead.delete_refundcase': ('Delete', 'Delete a case that wasn’t approved.'),
    'lead.decide_refundcase': ('Approve or reject', 'Approve a case with the amount refunded (it adds a refund to '
                               'the enrollment), or reject it, each with a reason.'),
    'lead.add_paymentchange': ('Ask for an edit', 'Ask to change a payment’s amount, date, account, reference or '
                               'note. It is applied when someone who can edit payments approves it.'),
    'lead.approve_paymentchangerequest': (
        'Approve corrections', 'See the Payment corrections inbox and approve or reject the corrections others ask '
        'for. Nobody can approve their own request.'),
    'lead.view_mentorpayment': ('See', 'What each course batch’s mentors are paid, and the monthly totals.'),
    'lead.change_mentorpayment': ('Edit', 'Change a payment and mark payments paid.'),
    'invoices.resend_invoice': ('Email again', 'Send an invoice or receipt to the student again.'),
    'invoices.cancel_invoice': ('Cancel', 'Cancel an invoice. A cancelled invoice is never sent.'),
    'tasks.view_all_tasks': ('See everyone’s tasks', 'Everyone sees their own.'),
    'tasks.change_all_tasks': ('Change everyone’s tasks', 'Everyone changes their own.'),
    'callminutes.add_callminutestransaction': ('Add minutes', 'Top up a user’s call minutes.'),
    'callminutes.view_callminutestransaction': (
        'See everyone’s', 'Everyone’s balance and history. Everyone sees their own.'),
    'account.view_user': ('See', 'The Users list and everyone’s details.'),
    'account.add_user': ('Add', 'Invite users, with roles whose rights they all have themselves.'),
    'account.change_user': (
        'Edit', 'Change users whose rights they all have themselves, and ask to change their email.'),
    'account.delete_user': ('Delete', 'Users whose rights they all have themselves.'),
    'account.approve_emailchangerequest': (
        'Change and approve', 'Change a user’s sign-in email at once, and approve or reject the changes others ask for.'),
    'auth.add_group': ('Add', 'Only with rights they have themselves.'),
    'auth.change_group': ('Edit', 'Give or take away only rights they have themselves.'),
    'auth.delete_group': ('Delete', 'Only a role whose rights they all have.'),
    'workspace.add_workspace': ('Add', 'Settings › Workspaces.'),
    'workspace.change_workspace': ('Rename and reorder', 'Settings › Workspaces.'),
    'workspace.delete_workspace': ('Delete', 'Only an empty workspace.'),
    'global_config.change_storagesettings': ('Manage', 'Where files are kept, and its keys.'),
    'global_config.change_emailsettings': ('Manage', 'The mail server emails go out from, and its password.'),
    'global_config.change_organisationsettings': ('Manage', 'Name, address and contact details on PDFs and emails.'),
    'global_config.change_certificatesettings': ('Manage', 'Certificate signatures and Google Chat notices.'),
    'global_config.change_leadexportsettings': (
        'Manage', 'Whether the super admin and those who see the export log get an email about each export.'),
    'global_config.change_tidycalsettings': ('Manage', 'The TidyCal account and its live updates.'),
    'global_config.change_fonepaysettings': ('Manage', 'The Fonepay merchant account for online payments.'),
    'global_config.change_messagingsettings': ('Manage', 'The Easy Service and Branding Beam accounts and keys.'),
    'orbitchat.change_orbitchatsettings': ('Manage', 'The Orbit chat account and the contact sync.'),
}

VERBS = {'view': 'See', 'add': 'Add', 'change': 'Edit', 'delete': 'Delete'}


def _models():
    for _section, models in SECTIONS:
        for key, only in models:
            yield key, only


def offered_q():
    """Filter for Permission: every right the Roles screen offers."""
    q = Q(pk__in=[])
    for key, only in _models():
        app_label, model = key.split('.')
        part = Q(content_type__app_label=app_label, content_type__model=model)
        if only is not ALL:
            part &= Q(codename__in=only)
        q |= part
    return q


def offered():
    return Permission.objects.select_related('content_type').filter(offered_q())


def offered_names():
    """{'app.codename'} of every right offered."""
    return {f'{app}.{code}' for app, code in offered().values_list('content_type__app_label', 'codename')}


def name_of(permission):
    return f'{permission.content_type.app_label}.{permission.codename}'


def _model_key(permission):
    return f'{permission.content_type.app_label}.{permission.content_type.model}'


def section_of(permission):
    key = _model_key(permission)
    for section, models in SECTIONS:
        if any(model == key for model, _only in models):
            return section
    return ''


def title_of(permission):
    key = _model_key(permission)
    if key in TITLES:
        return TITLES[key]
    model = permission.content_type.model_class()
    name = str(model._meta.verbose_name) if model else permission.content_type.model
    return name[:1].upper() + name[1:]


def label_of(permission):
    """(label, description) for the Roles screen."""
    name = name_of(permission)
    if name in LABELS:
        return LABELS[name]
    verb, _, rest = permission.codename.partition('_')
    if verb in VERBS and rest == permission.content_type.model:
        return VERBS[verb], ''
    words = permission.name[4:] if permission.name.startswith('Can ') else permission.name
    return words[:1].upper() + words[1:], ''


def _order(permission):
    verb = permission.codename.partition('_')[0]
    return ['view', 'add', 'change', 'delete'].index(verb) if verb in VERBS else 4


def grouped():
    """The Roles screen: sections, each with its groups (one per kind of record) and their rights."""
    by_model = {}
    for permission in offered():
        by_model.setdefault(_model_key(permission), []).append(permission)
    result = []
    for section, models in SECTIONS:
        groups = []
        for key, _only in models:
            rights = sorted(by_model.get(key, []), key=lambda p: (_order(p), p.id))
            if not rights:
                continue
            groups.append({
                'key': key,
                'title': title_of(rights[0]),
                'rights': [
                    {'id': p.id, 'perm': name_of(p), 'codename': p.codename,
                     'label': label_of(p)[0], 'description': label_of(p)[1]}
                    for p in rights
                ],
            })
        if groups:
            result.append({'section': section, 'groups': groups})
    return result


def missing_rights(user, permissions):
    """Names of the rights in `permissions` the user doesn't hold, '' when none.
    The super admin holds them all."""
    if is_super_admin(user):
        return ''
    mine = user.get_all_permissions()
    missing = sorted(f'{title_of(p)}: {label_of(p)[0]}' for p in permissions if name_of(p) not in mine)
    return ', '.join(missing)
