"""The website's master class leads move from B2C to Master class (migration 0048)."""
from datetime import date
from importlib import import_module

from django.apps import apps

from apps.course.models import Course, CourseCategory
from apps.global_config.models import EmailLog
from apps.lead.models import Enrollment, Lead, LeadCourseInterest, LeadSource, LeadStatus, LeadTag
from apps.lead.test_flow_leads import FlowTestCase
from apps.student.models import Student
from apps.workspace.models import Workspace

NOTE = 'Profession: Working Professional\nType: Masterclass'


class MoveMasterclassLeadsTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.b2c = Workspace.objects.get(slug='b2c')
        self.mc = Workspace.objects.get(slug='masterclass')
        self.website = LeadSource.objects.create(name='Website', is_protected=True)
        self.speaking = Course.objects.create(name='Public Speaking Masterclass', full_amount=5000, course_type='master_class')
        self.speaking.categories.add(CourseCategory.objects.create(name='Soft skills'))

    def _run(self):
        import_module('apps.lead.migrations.0048_move_website_masterclass_leads').move(apps, None)

    def _website_lead(self, notes=NOTE, **fields):
        lead = self._lead(self.ktm, source=self.website, primary_course=self.speaking, notes=notes, **fields)
        LeadCourseInterest.objects.create(lead=lead, course=self.speaking, source=self.website, is_primary=True)
        return lead

    def _in(self, lead):
        return Lead._base_manager.get(pk=lead.pk).workspace_id

    def test_a_master_class_lead_moves_with_its_rows(self):
        lead = self._website_lead(status=LeadStatus.objects.create(name='New'))
        lead.tags.add(LeadTag.objects.create(name='VIP'))
        enrollment = Enrollment.objects.create(
            lead=lead, course=self.speaking, enrollment_date=date.today(), listed_fee=5000, agreed_amount=5000,
        )
        log = EmailLog.objects.create(
            kind='enrollment_pending', to_email='a@b.test', subject='s', body_html='', body_text='', error='',
            lead=lead, enrollment=enrollment,
        )
        self._run()

        lead = Lead._base_manager.get(pk=lead.pk)
        self.assertEqual(lead.workspace_id, self.mc.id)
        course = lead.primary_course
        self.assertEqual((course.workspace_id, course.name, course.full_amount, course.course_type),
                         (self.mc.id, self.speaking.name, self.speaking.full_amount, 'master_class'))
        self.assertEqual([(c.name, c.workspace_id) for c in course.categories.all()], [('Soft skills', self.mc.id)])
        self.assertEqual((lead.source.workspace_id, lead.source.name, lead.source.is_protected), (self.mc.id, 'Website', True))
        self.assertIsNone(lead.status)
        self.assertFalse(lead.tags.exists())
        enquiry = LeadCourseInterest._base_manager.get(lead=lead)
        self.assertEqual((enquiry.course_id, enquiry.source_id), (course.id, lead.source_id))
        self.assertEqual(Enrollment._base_manager.get(pk=enrollment.pk).course_id, course.id)
        self.assertEqual(EmailLog._base_manager.get(pk=log.pk).workspace_id, self.mc.id)
        # B2C keeps its course and source for its own leads.
        self.assertEqual((self.speaking.workspace_id, self.website.workspace_id), (self.b2c.id, self.b2c.id))

    def test_master_class_lookups_of_the_same_name_are_used(self):
        status = LeadStatus.objects.create(name='New', workspace=self.mc)
        course = Course.objects.create(name='public speaking masterclass', workspace=self.mc)
        lead = self._website_lead(status=LeadStatus.objects.create(name='new'))
        self._run()
        lead = Lead._base_manager.get(pk=lead.pk)
        self.assertEqual((lead.status_id, lead.primary_course_id), (status.id, course.id))

    def test_a_student_type_with_master_class_moves(self):
        lead = self._website_lead(notes='Type: Student, Masterclass\nGiveaway code: X')
        self._run()
        self.assertEqual(self._in(lead), self.mc.id)

    def test_other_leads_stay(self):
        plain = self._website_lead(notes='Type: Student')
        mentioned = self._website_lead(notes='Asked about the Masterclass')
        walk_in = self._lead(self.ktm, notes=NOTE)
        self._run()
        for lead in (plain, mentioned, walk_in):
            self.assertEqual(self._in(lead), self.b2c.id)

    def test_a_lead_with_a_student_stays(self):
        lead = self._website_lead()
        Student.objects.create(lead=lead, full_name='Sita', phone=lead.phone, branch=self.ktm)
        self._run()
        self.assertEqual(self._in(lead), self.b2c.id)

    def test_running_twice_copies_once(self):
        first = self._website_lead()
        self._run()
        second = self._website_lead()
        self._run()
        self.assertEqual(self._in(second), self.mc.id)
        self.assertEqual(Course._base_manager.filter(workspace=self.mc).count(), 1)
        self.assertEqual(
            LeadSource._base_manager.filter(workspace=self.mc).exclude(name='Online counseling').count(), 1,
        )
        self.assertEqual(Lead._base_manager.get(pk=first.pk).primary_course_id,
                         Lead._base_manager.get(pk=second.pk).primary_course_id)
