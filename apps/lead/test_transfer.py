"""Moving a lead to another workspace keeps its history, adds a note and a tag."""
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth.models import Permission
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.branch.models import Branch
from apps.course.models import Course
from apps.global_config.models import EmailLog
from apps.lead.models import (
    Campaign, Enrollment, FollowUp, Lead, LeadAction, LeadActivity, LeadCall, LeadChange, LeadCourseInterest,
    LeadPriority, LeadSource, LeadStatus, LeadTag, Notification,
)
from apps.student.models import Student
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace


class TransferTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('apps.live.events._group_send')
        self.sent = patcher.start()
        self.addCleanup(patcher.stop)
        self.b2c = Workspace.objects.get(slug='b2c')
        self.mc = Workspace.objects.get(slug='masterclass')
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.admin = User.objects.create_user(email='admin@move.test', name='Admin', password='x', is_staff=True, is_superuser=True)
        self.mina = self._counselor('Mina', [self.b2c, self.mc])
        self.ram = self._counselor('Ram', [self.b2c])
        with use_workspace(self.b2c.id):
            self.interested = LeadStatus.objects.create(name='Interested')
            self.facebook = LeadSource.objects.create(name='Facebook')
            self.hot = LeadTag.objects.create(name='Hot', color='#ff0000')
            self.dashain = Campaign.objects.create(name='Dashain', source=self.facebook)
            self.high = LeadPriority.objects.create(name='High')
            self.seems = LeadAction.objects.create(name='Seems interested')
            self.python = Course.objects.create(name='Python', full_amount=30000)
            self.lead = Lead.objects.create(
                full_name='Hari Gurung', phone='9801112222', branch=self.branch, status=self.interested,
                source=self.facebook, campaign=self.dashain, priority=self.high, action=self.seems,
                assigned_counselor=self.mina, primary_course=self.python,
            )
            self.lead.tags.add(self.hot)
        with use_workspace(self.mc.id):
            self.mc_interested = LeadStatus.objects.create(name='interested')
            self.mc_high = LeadPriority.objects.create(name='High')
            self.mc_seems = LeadAction.objects.create(name='Seems interested')

    def _counselor(self, name, workspaces):
        user = User.objects.create_user(
            email=f'{name.lower()}@move.test', name=name, password='x', branch=self.branch,
        )
        user.workspaces.set(workspaces)
        user.user_permissions.add(*Permission.objects.filter(codename__in=['view_lead', 'change_lead']))
        return user

    def sign_in(self, user, workspace='b2c'):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = workspace

    def move(self, *leads, **body):
        body.setdefault('workspace', 'masterclass')
        body.setdefault('note', 'Wants the master class')
        return self.client.post(
            '/api/leads/transfer/', {'leads': [lead.pk for lead in leads] or [self.lead.pk], **body}, format='json',
        )

    def fresh(self, lead=None):
        return Lead._base_manager.get(pk=(lead or self.lead).pk)

    def test_the_lead_moves_with_its_history_a_note_and_a_tag(self):
        call = LeadCall.objects.create(
            lead=self.lead, call_timestamp=timezone.now(), direction='outbound', caller='Mina',
            phone_number=self.lead.phone, action=self.seems,
        )
        note = LeadActivity.objects.create(
            lead=self.lead, activity_type='note', title='Asked about fees', activity_at=timezone.now(),
        )
        enquiry = LeadCourseInterest.objects.create(lead=self.lead, course=self.python, source=self.facebook)
        with use_workspace(self.b2c.id):
            log = EmailLog.objects.create(
                kind='enrollment_pending', to_email='a@b.test', subject='s', body_html='', body_text='',
                lead=self.lead,
            )
        self.sign_in(self.admin)

        response = self.move()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['moved'], [self.lead.pk])
        lead = self.fresh()
        self.assertEqual(lead.workspace_id, self.mc.id)
        # Same name: Master class's own rows. Missing source and tag: made there.
        self.assertEqual(lead.status, self.mc_interested)
        self.assertEqual(lead.priority, self.mc_high)
        self.assertEqual(lead.action, self.mc_seems)
        self.assertEqual((lead.source.workspace_id, lead.source.name), (self.mc.id, 'Facebook'))
        self.assertIsNone(lead.campaign)
        self.assertIsNone(lead.primary_course)
        self.assertEqual(lead.assigned_counselor, self.mina)
        tags = {(t.name, t.workspace_id) for t in lead.tags.all()}
        self.assertEqual(tags, {('Hot', self.mc.id), ('Transferred from B2C', self.mc.id)})
        # The rows went with it.
        enquiry.refresh_from_db()
        self.assertEqual((enquiry.course, enquiry.course_name, enquiry.source), (None, 'Python', lead.source))
        self.assertEqual(LeadCall._base_manager.get(pk=call.pk).action, self.mc_seems)
        log.refresh_from_db()
        self.assertEqual(log.workspace_id, self.mc.id)
        change = LeadChange._base_manager.get(lead=lead, field='workspace')
        self.assertEqual(
            (change.from_value, change.to_value, change.note, change.changed_by),
            ('B2C', 'Master class', 'Wants the master class', self.admin),
        )
        # Interested and interested are the same status: no status row.
        self.assertFalse(LeadChange._base_manager.filter(lead=lead, field='status').exists())

        # B2C no longer lists it; Master class does, with its whole history.
        self.assertEqual(self.client.get('/api/leads/', {'search': 'Hari'}).data['results'], [])
        self.sign_in(self.admin, 'masterclass')
        rows = self.client.get('/api/leads/', {'search': 'Hari'}).data['results']
        self.assertEqual([r['id'] for r in rows], [lead.pk])
        self.assertEqual({t['name'] for t in rows[0]['tag_list']}, {'Hot', 'Transferred from B2C'})
        timeline = self.client.get(f'/api/leads/{lead.pk}/timeline/').data['results']
        titles = [item['title'] for item in timeline]
        self.assertIn('Moved from B2C to Master class', titles)
        moved = next(item for item in timeline if item['title'] == 'Moved from B2C to Master class')
        self.assertEqual(moved['detail'], 'Wants the master class')
        self.assertIn(note.title, titles)
        self.assertTrue(any(item['kind'] == 'call' for item in timeline))

    def test_the_old_workspace_is_told_it_left(self):
        self.sign_in(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.move().status_code, 200)
        told = [call.args for call in self.sent.call_args_list]
        groups = {args[0] for args in told}
        self.assertIn(f'live.ws.{self.b2c.id}', groups)
        self.assertIn(f'live.ws.{self.mc.id}', groups)

    def test_a_counselor_who_cannot_open_it_is_left_behind(self):
        with use_workspace(self.b2c.id):
            Lead._base_manager.filter(pk=self.lead.pk).update(assigned_counselor=self.ram)
        followup = FollowUp.objects.create(
            lead=self.lead, scheduled_at=timezone.now() + timedelta(days=1), assigned_to=self.ram,
        )
        done = FollowUp.objects.create(
            lead=self.lead, scheduled_at=timezone.now() - timedelta(days=1), assigned_to=self.ram,
            status=FollowUp.Status.COMPLETED,
        )
        self.sign_in(self.admin)

        preview = self.move(dry_run=True, note='')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertFalse(preview.data['leads'][0]['counselor_stays'])
        self.assertEqual(self.fresh().workspace_id, self.b2c.id)

        self.assertEqual(self.move().status_code, 200)
        self.assertIsNone(self.fresh().assigned_counselor)
        self.assertIsNone(FollowUp._base_manager.get(pk=followup.pk).assigned_to)
        # Past follow-ups keep who did them.
        self.assertEqual(FollowUp._base_manager.get(pk=done.pk).assigned_to, self.ram)
        counselor = LeadChange._base_manager.get(lead=self.lead, field='counselor')
        self.assertEqual((counselor.from_value, counselor.to_value), ('Ram', ''))

    def test_a_picked_counselor_gets_it_and_is_told_in_the_new_workspace(self):
        with use_workspace(self.b2c.id):
            Lead._base_manager.filter(pk=self.lead.pk).update(assigned_counselor=self.ram)
        self.sign_in(self.admin)

        response = self.move(counselor=self.mina.pk)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.fresh().assigned_counselor, self.mina)
        notices = Notification._base_manager.filter(
            recipient=self.mina, link=f'/leads/{self.lead.pk}', workspace=self.mc,
        )
        self.assertEqual(notices.count(), 1)

    def test_a_counselor_who_cannot_open_it_cannot_be_picked(self):
        self.sign_in(self.admin)
        response = self.move(counselor=self.ram.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn('counselor', response.data)
        self.assertEqual(self.fresh().workspace_id, self.b2c.id)

    def test_a_status_of_another_name_is_kept_in_history(self):
        with use_workspace(self.mc.id):
            LeadStatus._base_manager.filter(pk=self.mc_interested.pk).update(name='Warm')
            LeadStatus.objects.create(name='Done', is_final=True, sort_order=-1)
        self.sign_in(self.admin)

        self.assertEqual(self.move().status_code, 200)

        # No status of the same name: Master class's first open one.
        first = LeadStatus._base_manager.filter(workspace=self.mc, is_active=True, is_final=False).order_by(
            'sort_order', 'name', 'pk').first()
        self.assertEqual(self.fresh().status, first)
        change = LeadChange._base_manager.get(lead=self.lead, field='status')
        self.assertEqual((change.from_value, change.to_value), ('Interested', first.name))

    def test_a_student_moves_only_with_the_right_and_its_enrollments_stay(self):
        from apps.student.models import StudentDocument

        with use_workspace(self.b2c.id):
            enrolled = Lead.objects.create(full_name='Sita', phone='9803334444', branch=self.branch)
            enrollment = Enrollment.objects.create(
                lead=enrolled, course=self.python, enrollment_date=date.today(), listed_fee=100, agreed_amount=100,
            )
            student = Lead.objects.create(full_name='Gita', phone='9805556666', branch=self.branch)
            record = Student.objects.create(full_name='Gita', phone='9805556666', lead=student, source=self.facebook)
            document = StudentDocument.objects.create(
                student=record, document_type='Citizenship', file='https://files.test/c.pdf',
            )
            about_enrollment = EmailLog.objects.create(
                kind='enrollment_pending', to_email='s@b.test', subject='s', body_html='', body_text='',
                lead=enrolled, enrollment=enrollment,
            )
            to_the_lead = EmailLog.objects.create(
                kind='lead_email', to_email='s@b.test', subject='s', body_html='', body_text='', lead=enrolled,
            )
            dues = FollowUp.objects.create(
                lead=enrolled, enrollment=enrollment, scheduled_at=timezone.now() + timedelta(days=1),
                assigned_to=self.mina, purpose='Collect the balance',
            )

        # Moving leads isn't moving students.
        self.mina.user_permissions.add(Permission.objects.get(codename='transfer_lead'))
        self.sign_in(User.objects.get(pk=self.mina.pk))
        preview = self.move(self.lead, enrolled, student, dry_run=True, note='')
        rows = {row['id']: row for row in preview.data['leads']}
        self.assertIsNone(rows[self.lead.pk]['reason'])
        self.assertFalse(rows[self.lead.pk]['is_student'])
        for lead in (enrolled, student):
            self.assertIn('Move students to another workspace', rows[lead.pk]['reason'])
        response = self.move(self.lead, enrolled, student)
        self.assertEqual(response.data['moved'], [self.lead.pk])
        self.assertEqual({row['id'] for row in response.data['skipped']}, {enrolled.pk, student.pk})
        self.assertEqual(self.fresh(enrolled).workspace_id, self.b2c.id)

        self.sign_in(self.admin)
        preview = self.move(enrolled, student, dry_run=True, note='')
        rows = {row['id']: row for row in preview.data['leads']}
        self.assertIsNone(rows[enrolled.pk]['reason'])
        self.assertTrue(rows[enrolled.pk]['is_student'])
        self.assertEqual(rows[enrolled.pk]['stays_behind'], {
            'enrollments': 1, 'payments': 0, 'invoices': 0, 'certificates': 0, 'dues_followups_moving': 1,
        })
        response = self.move(enrolled, student)
        self.assertEqual(sorted(response.data['moved']), sorted([enrolled.pk, student.pk]))

        # The student and the lead are in Master class now...
        self.assertEqual(self.fresh(enrolled).workspace_id, self.mc.id)
        record = Student._base_manager.get(pk=record.pk)
        self.assertEqual(record.workspace_id, self.mc.id)
        self.assertEqual(record.source.workspace_id, self.mc.id)
        self.assertEqual(record.source.name, 'Facebook')
        with use_workspace(self.mc.id):
            self.assertTrue(StudentDocument.objects.filter(pk=document.pk).exists())
            self.assertFalse(Enrollment.objects.filter(pk=enrollment.pk).exists())
            self.assertTrue(FollowUp.objects.filter(pk=dues.pk).exists())
        # ...the enrollment stays in B2C, still the student's.
        with use_workspace(self.b2c.id):
            self.assertTrue(Enrollment.objects.filter(pk=enrollment.pk, lead=enrolled).exists())
        self.assertEqual(EmailLog._base_manager.get(pk=about_enrollment.pk).workspace_id, self.b2c.id)
        self.assertEqual(EmailLog._base_manager.get(pk=to_the_lead.pk).workspace_id, self.mc.id)

    def test_students_can_be_picked_by_student_id(self):
        with use_workspace(self.b2c.id):
            lead = Lead.objects.create(full_name='Gita', phone='9805556666', branch=self.branch)
            record = Student.objects.create(full_name='Gita', phone='9805556666', lead=lead)
            loose = Student.objects.create(full_name='No lead', phone='9805550000')
        self.sign_in(self.admin)
        body = {'workspace': 'masterclass', 'note': 'Moved'}
        response = self.client.post('/api/leads/transfer/', {**body, 'students': [record.pk]}, format='json')
        self.assertEqual(response.data['moved'], [lead.pk], response.data)
        response = self.client.post('/api/leads/transfer/', {**body, 'students': [loose.pk]}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.post('/api/leads/transfer/', body, format='json').status_code, 400)

    def test_moving_students_needs_only_the_student_right(self):
        with use_workspace(self.b2c.id):
            lead = Lead.objects.create(full_name='Gita', phone='9805556666', branch=self.branch)
            Student.objects.create(full_name='Gita', phone='9805556666', lead=lead)
        self.ram.workspaces.add(self.mc)
        self.ram.user_permissions.add(Permission.objects.get(codename='transfer_student'))
        self.sign_in(User.objects.get(pk=self.ram.pk))
        response = self.move(self.lead, lead)
        self.assertEqual(response.data['moved'], [lead.pk], response.data)
        self.assertIn('Move leads to another workspace', response.data['skipped'][0]['reason'])

    def test_a_lead_with_the_same_phone_there_is_shown(self):
        with use_workspace(self.mc.id):
            twin = Lead.objects.create(full_name='Hari G', phone='+977 980-111-2222', branch=self.branch)
        self.sign_in(self.admin)
        preview = self.move(dry_run=True, note='')
        self.assertEqual(preview.data['leads'][0]['same_phone'], {'id': twin.pk, 'name': 'Hari G'})

    def test_a_note_is_needed_and_the_workspace_must_be_another_one(self):
        self.sign_in(self.admin)
        self.assertIn('note', self.move(note='  ').data)
        self.assertIn('workspace', self.move(workspace='b2c').data)
        self.assertEqual(self.fresh().workspace_id, self.b2c.id)

    def test_it_takes_the_right_and_the_other_workspace(self):
        self.sign_in(self.mina)
        self.assertEqual(self.move().status_code, 403)
        self.mina.user_permissions.add(Permission.objects.get(codename='transfer_lead'))
        self.ram.user_permissions.add(Permission.objects.get(codename='transfer_lead'))
        self.sign_in(self.ram)
        response = self.move()
        self.assertEqual(response.status_code, 400)
        self.assertIn('workspace', response.data)
        self.sign_in(self.mina)
        self.assertEqual(self.move().status_code, 200)
        self.assertEqual(self.fresh().workspace_id, self.mc.id)

    def test_editing_a_lead_does_not_move_it(self):
        self.sign_in(self.admin)
        response = self.client.patch(
            f'/api/leads/{self.lead.pk}/', {'workspace': self.mc.pk, 'full_name': 'Hari'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        lead = self.fresh()
        self.assertEqual((lead.full_name, lead.workspace_id), ('Hari', self.b2c.id))

    def test_people_who_can_open_a_workspace(self):
        self.sign_in(self.admin)
        rows = self.client.get('/api/users/', {'can_open': 'masterclass', 'page_size': 50}).data['results']
        names = {row['name'] for row in rows}
        self.assertIn('Mina', names)
        self.assertNotIn('Ram', names)
