"""Remove the test data before the CRM is used for real.

Kept:
- users, roles and permissions, and each user's call-minute balance and history;
- setup: branches, courses and categories, shifts (Morning, Day, Evening),
  lead sources, statuses, priorities, tags, campaigns, institutions,
  provinces and cities, learning modes, and the Settings pages;
- leads from the website (source "Website", or an enquiry from the website
  added to a lead with the same phone) and everything that belongs to them:
  enquiries, calls, follow-ups, activity, documents, voice notes, enrollments
  with their payments and invoices, and their students.

Removed: every other lead (deleted ones too) with everything that belongs to
it, students without a kept lead, every notification, and the sent-email log
except for kept leads. --batches also removes course batches and
--teams-accounts Teams accounts, except those a kept enrollment uses.

Without --confirm nothing is removed: it shows what would be. With it,
everything goes in one transaction, so it is all or nothing. Uploaded
document files stay in storage; voice-note recordings are deleted with their
rows.

    python manage.py clear_test_data
    python manage.py clear_test_data --confirm
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from apps.course.models import BatchClosing, BatchCost, CourseBatch
from apps.global_config.models import EmailLog
from apps.invoices.models import Invoice
from apps.lead.models import (
    Adjustment, Enrollment, EnrollmentHistory, FollowUp, Installment, Lead,
    LeadCourseInterest, LeadSource, Notification, Payment, PaymentChangeRequest, PaymentPlan, Placement,
    ReminderLog, TeamsAccount, TeamsLicence,
)
from apps.orbitchat.models import OrbitChatSettings
from apps.student.models import BranchMove, Student

WEBSITE = 'Website'
SHOW_KEPT = 50


def kept_leads():
    """Ids of the leads that came from the website and aren't deleted."""
    website = LeadSource.objects.filter(name__iexact=WEBSITE)
    by_source = Lead.objects.filter(source__in=website).values_list('pk', flat=True)
    by_enquiry = LeadCourseInterest.objects.filter(source__in=website).values_list('lead_id', flat=True)
    return set(
        Lead.objects.filter(is_deleted=False)
        .filter(pk__in=set(by_source) | set(by_enquiry))
        .values_list('pk', flat=True)
    )


def plan(*, batches=False, teams_accounts=False):
    """[(label, queryset)] in the order they can be deleted, and the kept lead ids."""
    leads = kept_leads()
    enrollments = set(Enrollment.objects.filter(lead_id__in=leads).values_list('pk', flat=True))
    students = set(Student.objects.filter(lead_id__in=leads).values_list('pk', flat=True)) | {
        pk for pk in Enrollment.objects.filter(pk__in=enrollments).values_list('student_id', flat=True) if pk
    }
    gone = Enrollment.objects.exclude(pk__in=enrollments)

    steps = [
        ('Teams licences', TeamsLicence.objects.exclude(enrollment_id__in=enrollments)),
        ('Reminder log', ReminderLog.objects.exclude(enrollment_id__in=enrollments)),
        ('Invoices', Invoice.objects.exclude(enrollment_id__in=enrollments)),
        ('Follow-ups', FollowUp.objects.exclude(lead_id__in=leads)),
        ('Follow-ups on removed enrollments',
         FollowUp.objects.filter(lead_id__in=leads, enrollment__in=gone)),
        ('Due dates', Installment.objects.filter(plan__enrollment__in=gone)),
        ('Payment plans', PaymentPlan.objects.filter(enrollment__in=gone)),
        ('Payment corrections', PaymentChangeRequest.objects.filter(enrollment__in=gone)),
        ('Payments', Payment.objects.filter(enrollment__in=gone)),
        ('Adjustments', Adjustment.objects.filter(enrollment__in=gone)),
        ('Enrollment history', EnrollmentHistory.objects.filter(enrollment__in=gone)),
        ('Batch placements', Placement.objects.filter(enrollment__in=gone)),
        ('Sent-email log', EmailLog.objects.exclude(
            Q(lead_id__in=leads) | Q(enrollment_id__in=enrollments))),
        ('Enrollments', gone),
        ('Student branch moves', BranchMove.objects.exclude(student_id__in=students)),
        ('Students (with their documents)', Student.objects.exclude(pk__in=students)),
        ('Leads (with their enquiries, calls, follow-ups, activity, documents and voice notes)',
         Lead.objects.exclude(pk__in=leads)),
        ('Notifications', Notification.objects.all()),
    ]
    if batches:
        used = set()
        for e in Enrollment.objects.filter(pk__in=enrollments).values('batch_id', 'current_batch_id'):
            used |= {e['batch_id'], e['current_batch_id']}
        for p in Placement.objects.filter(enrollment_id__in=enrollments).values('course_batch_id', 'from_batch_id'):
            used |= {p['course_batch_id'], p['from_batch_id']}
        used.discard(None)
        course_batches = CourseBatch.objects.exclude(pk__in=used)
        steps += [
            ('Batch closings', BatchClosing.objects.filter(course_batch__in=course_batches)),
            ('Batch costs', BatchCost.objects.filter(course_batch__in=course_batches)),
            ('Course batches', course_batches),
        ]
    if teams_accounts:
        steps.append(('Teams accounts', TeamsAccount.objects.exclude(
            pk__in=TeamsLicence.objects.filter(enrollment_id__in=enrollments).values('teams_account_id'))))
    return steps, leads


class Command(BaseCommand):
    help = 'Remove all test data except users, setup and the leads from the website. Shows only, without --confirm.'

    def add_arguments(self, parser):
        parser.add_argument('--confirm', action='store_true', help='Remove the data. Without it, only show what would go.')
        parser.add_argument('--batches', action='store_true', help='Also remove course batches no kept enrollment uses. Shifts stay.')
        parser.add_argument('--teams-accounts', action='store_true',
                            help='Also remove Teams accounts no kept enrollment uses.')

    def handle(self, *args, confirm=False, batches=False, teams_accounts=False, **options):
        steps, leads = plan(batches=batches, teams_accounts=teams_accounts)
        self.show_kept(leads)

        self.stdout.write('\nWill remove:' if not confirm else '\nRemoving:')
        counts = [(label, qs.count()) for label, qs in steps]
        for label, count in counts:
            self.stdout.write(f'  {count:>7}  {label}')
        if OrbitChatSettings.objects.filter(is_enabled=True).exists():
            self.stdout.write('\nNote: Orbit chat leads are on; new chat contacts may bring in new leads.')

        if not confirm:
            self.stdout.write(self.style.WARNING('\nNothing was removed. Run again with --confirm to remove it.'))
            return
        with transaction.atomic():
            for label, qs in steps:
                qs.delete()
        self.stdout.write(self.style.SUCCESS(f'\nRemoved. {len(leads)} website leads kept.'))

    def show_kept(self, leads):
        rows = Lead.objects.filter(pk__in=leads).select_related('source').order_by('created_at')
        self.stdout.write(f'Keeping {len(leads)} website leads, plus users and setup:')
        for lead in rows[:SHOW_KEPT]:
            how = 'website' if lead.source and lead.source.name.lower() == WEBSITE.lower() else 'website enquiry'
            self.stdout.write(
                f'  {(lead.reference_number or "-"):<16} {lead.created_at:%Y-%m-%d %H:%M}  {how:<16} {lead.display_name}')
        if len(leads) > SHOW_KEPT:
            self.stdout.write(f'  ... and {len(leads) - SHOW_KEPT} more')
