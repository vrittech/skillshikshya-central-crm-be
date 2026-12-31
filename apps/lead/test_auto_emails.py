"""Email templates › Automatic and Design: the switches, words, CC and look of the CRM's emails."""
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework import status

from apps.global_config.models import AutoEmail, EmailDesign, EmailLog
from apps.lead.tests import SeatTestBase

User = get_user_model()


class AutoEmailTests(SeatTestBase):
    def setUp(self):
        super().setUp()
        no_logo = override_settings(INVOICE_LOGO_URL='')
        no_logo.enable()
        self.addCleanup(no_logo.disable)

    def _logs(self, kind):
        return list(EmailLog.objects.filter(kind=kind).order_by('id'))

    def _send(self, log):
        from apps.global_config.tasks import send_email_task

        send_email_task.apply(args=(log.id,))
        log.refresh_from_db()
        return log

    def _student_lead(self):
        lead = self._lead()
        lead.email = 'ram@student.com'
        lead.save(update_fields=['email'])
        return lead

    def _pay(self, enrollment, amount='10000'):
        return self.client.post(self._url(enrollment, 'confirm/'), {'first_payment': {
            'amount': amount, 'payment_method': 'esewa', 'transaction_reference': 'ES-1',
        }}, format='json')

    # The list ----------------------------------------------------------------------

    def test_list_shows_every_email_with_built_in_words(self):
        res = self.client.get('/api/emails/automatic/')
        self.assertEqual(res.status_code, 200)
        by_kind = {row['kind']: row for row in res.data}
        self.assertEqual(
            list(by_kind),
            ['enrollment_pending', 'enrollment_confirmed', 'payment_received', 'payment_reminder',
             'teams_account', 'teams_pending', 'course_syllabus', 'enquiry_received', 'certificate', 'lead_assigned'],
        )
        payment = by_kind['payment_received']
        self.assertEqual(payment['subject'], 'Payment Received - Thank You for Your Payment - Skill Shikshya')
        self.assertTrue(payment['enabled'] and payment['has_cc'] and payment['can_turn_off'])
        self.assertIn('amount', [v['key'] for v in payment['variables']])
        self.assertFalse(by_kind['enquiry_received']['enabled'])
        self.assertFalse(by_kind['payment_reminder']['enabled'])
        self.assertFalse(by_kind['teams_account']['can_turn_off'])
        self.assertFalse(by_kind['lead_assigned']['words'])

    def test_admins_only(self):
        counselor = User.objects.create_user(email='c@test.com', name='C', password='x')
        self.client.force_authenticate(counselor)
        self.assertEqual(self.client.get('/api/emails/automatic/').status_code, 403)
        self.assertEqual(self.client.get('/api/emails/design/').status_code, 403)

    # Words, switch and CC --------------------------------------------------------------

    def test_changed_words_go_out_and_reset_brings_back_the_built_in_ones(self):
        url = '/api/emails/automatic/payment_received/'
        res = self.client.put(url, {
            'subject': 'Got your {{amount}}, {{first_name}}!',
            'message': '<p>Hi {{first_name}}, thanks for paying for <b>{{course}}</b>.</p><script>x</script>',
            'cc': ['Accounts@Test.com', 'accounts@test.com'],
        }, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['changed'])
        self.assertEqual(res.data['cc'], ['accounts@test.com'])

        lead = self._student_lead()
        enrollment = self._enroll(self.batch, lead=lead)
        self.assertEqual(self._pay(enrollment).status_code, 200)
        [log] = self._logs('payment_received')
        self.assertEqual(log.subject, 'Got your NPR 10,000, Student!')
        self.assertIn('Hi Student, thanks for paying for <strong', log.body_html)
        self.assertNotIn('<script', log.body_html)
        self.assertEqual(log.cc, ['accounts@test.com'])
        self.assertIn('Thank you for choosing Skill Shikshya', log.body_html)  # built-in closing kept

        res = self.client.post('/api/emails/automatic/payment_received/reset/')
        self.assertEqual(res.data['subject'], 'Payment Received - Thank You for Your Payment - Skill Shikshya')
        self.assertEqual(res.data['cc'], ['accounts@test.com'])  # the CC stays
        self.assertFalse(res.data['changed'])

    def test_words_equal_to_the_built_in_ones_stay_built_in(self):
        built_in = self.client.get('/api/emails/automatic/').data[2]
        self.client.put('/api/emails/automatic/payment_received/', {
            'subject': built_in['subject'], 'message': built_in['message'],
        }, format='json')
        row = AutoEmail.objects.get(kind='payment_received')
        self.assertEqual((row.subject, row.message), ('', ''))

    def test_unknown_variable_is_refused(self):
        res = self.client.put('/api/emails/automatic/enrollment_pending/', {
            'subject': 'Hi {{nickname}} {{amount}}',
        }, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('{{nickname}}, {{amount}}', str(res.data))

    def test_turned_off_email_is_not_sent(self):
        self.client.put('/api/emails/automatic/payment_received/', {'enabled': False}, format='json')
        self.client.put('/api/emails/automatic/enrollment_confirmed/', {'enabled': False}, format='json')
        enrollment = self._enroll(self.batch, lead=self._student_lead())
        self.assertEqual(self._pay(enrollment).status_code, 200)
        self.assertEqual(self._logs('payment_received'), [])
        self.assertEqual(self._logs('enrollment_confirmed'), [])

    def test_teams_email_cannot_be_turned_off(self):
        self.client.put('/api/emails/automatic/teams_account/', {'enabled': False}, format='json')
        self.assertFalse(AutoEmail.objects.get(kind='teams_account').enabled is False)

    # New emails ------------------------------------------------------------------------

    def test_enquiry_received_goes_only_when_turned_on(self):
        self.client.post('/api/leads/', {'full_name': 'Hari Bahadur', 'phone': '9800077101',
                                         'email': 'hari@example.com'}, format='json')
        self.assertEqual(self._logs('enquiry_received'), [])

        self.client.put('/api/emails/automatic/enquiry_received/', {'enabled': True}, format='json')
        res = self.client.post('/api/leads/', {'full_name': 'Sita Sharma', 'phone': '9800077102',
                                               'email': 'sita@example.com'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.client.post('/api/leads/', {'full_name': 'No Email', 'phone': '9800077103'}, format='json')
        [log] = self._logs('enquiry_received')
        self.assertEqual((log.to_email, log.lead_id), ('sita@example.com', res.data['id']))
        self.assertIn('Thank You for Contacting Skill Shikshya', log.subject)
        self.assertIn('Dear Sita Sharma', log.body_text)

    def test_send_syllabus_from_the_lead(self):
        counselor = User.objects.create_user(
            email='gita@test.com', name='Gita', password='x', is_staff=True, is_superuser=True,
        )
        lead = self._student_lead()
        url = f'/api/leads/{lead.id}/send-syllabus/'
        res = self.client.post(url)
        self.assertEqual(res.status_code, 400)
        self.assertIn('no course', str(res.data))

        lead.primary_course = self.course
        lead.save(update_fields=['primary_course'])
        res = self.client.post(url)
        self.assertIn('no syllabus link', str(res.data))

        self.course.syllabus = 'https://example.com/python.pdf'
        self.course.save(update_fields=['syllabus'])
        self.client.force_authenticate(counselor)
        res = self.client.post(url)
        self.assertEqual(res.status_code, 201, res.data)
        [log] = self._logs('course_syllabus')
        self.assertEqual((log.to_email, log.reply_to), ('ram@student.com', 'gita@test.com'))
        self.assertEqual(log.subject, 'Your Requested Course Syllabus – Python 📘')
        self.assertIn('https://example.com/python.pdf', log.body_html)
        self._send(log)
        self.assertEqual(mail.outbox[-1].reply_to, ['gita@test.com'])

    # Design ----------------------------------------------------------------------------

    def _design_form(self, **changes):
        form = dict(self.client.get('/api/emails/design/').data)
        for key in ('networks', 'saved', 'shared_from', 'updated_at', 'updated_by_name'):
            form.pop(key)
        form.update(changes)
        return form

    def test_design_shows_the_built_in_look_until_saved(self):
        res = self.client.get('/api/emails/design/')
        self.assertFalse(res.data['saved'])
        self.assertEqual(res.data['brand_color'], '#1da077')
        self.assertEqual([s['network'] for s in res.data['socials']][:2], ['facebook', 'instagram'])
        self.assertEqual(res.data['socials'][0]['icon'], '')  # built-in icon
        self.assertIn('tiktok', [n['network'] for n in res.data['networks']])

    def test_saved_design_changes_every_email(self):
        form = self._design_form(
            logo_url='https://cdn.test/logo.png', brand_color='#123456',
            socials=[{'network': 'tiktok', 'url': 'https://tiktok.com/@ss', 'icon': 'https://cdn.test/tt.png'}],
            help_phones=['9800000001', ' '], help_email='help@test.com',
            credit_name='', signature_on=True, signature_name='Pranav Regmi',
            signature_title='Organizational Relationship Manager', signature_photo_url='https://cdn.test/p.png',
            teams_setup_url='https://cdn.test/teams',
        )
        res = self.client.put('/api/emails/design/', form, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['saved'])
        self.assertEqual(res.data['help_phones'], ['9800000001'])

        enrollment = self._enroll(self.batch, lead=self._student_lead())
        self._pay(enrollment)
        [log] = self._logs('payment_received')
        html = log.body_html
        for expected in ('https://cdn.test/logo.png', '#123456', 'https://cdn.test/tt.png', 'help@test.com',
                         'tel:9800000001', 'Pranav Regmi', 'Organizational Relationship Manager'):
            self.assertIn(expected, html)
        for gone in ('pub-c598c3efc3aa431ea9c675a7a27196a7', 'fb.png', '9868730959', 'Vrit Tech'):
            self.assertNotIn(gone, html)

    def test_signature_needs_a_name(self):
        res = self.client.put('/api/emails/design/', self._design_form(signature_on=True, signature_name=''),
                              format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('signature_name', res.data)

    def test_other_workspace_uses_the_default_design_until_it_saves_its_own(self):
        from apps.workspace.context import use_workspace
        from apps.workspace.models import Workspace

        self.client.put('/api/emails/design/', self._design_form(brand_color='#123456'), format='json')
        with use_workspace(Workspace.objects.get(slug='masterclass').id):
            from apps.global_config.email_design import design

            self.assertEqual(design().brand_color, '#123456')
            EmailDesign.objects.create(logo_url='https://cdn.test/mc.png', brand_color='#654321')
            self.assertEqual(design().brand_color, '#654321')
        self.assertEqual(design().brand_color, '#123456')

    # Preview and test ------------------------------------------------------------------

    def test_preview_uses_unsaved_words_and_design(self):
        res = self.client.post('/api/emails/preview/', {
            'kind': 'teams_account',
            'words': {'subject': 'Hello {{first_name}}', 'message': '<p>Your account: {{teams_account}}</p>'},
            'design': {'brand_color': '#abcdef', 'code_of_conduct_url': ''},
        }, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['subject'], 'Hello Sita')
        html = res.data['html']
        self.assertIn('Your account: student1782@vrittechnologies.edu.np', html)
        self.assertIn('#abcdef', html)
        self.assertNotIn('View Code of Conduct', html)
        self.assertNotIn('Welcome#2027', html)  # no password in a preview
        self.assertFalse(EmailDesign.objects.exists())

    def test_send_a_test_to_me(self):
        res = self.client.post('/api/emails/automatic/course_syllabus/test/', {}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['ok'], res.data)
        sent = mail.outbox[-1]
        self.assertEqual(sent.to, [self.admin.email])
        self.assertTrue(sent.subject.startswith('[Test] Your Requested Course Syllabus'))
        self.assertEqual(EmailLog.objects.count(), 0)  # a test is not logged

    def test_every_email_renders(self):
        for row in self.client.get('/api/emails/automatic/').data:
            res = self.client.post('/api/emails/preview/', {'kind': row['kind']}, format='json')
            self.assertEqual(res.status_code, status.HTTP_200_OK, row['kind'])
            self.assertNotIn('{{', res.data['html'], row['kind'])


class TeamsEmailRowsTests(TestCase):
    """The two Teams emails leave out the class time and start date; the others keep them."""

    def test_sample_teams_emails_have_no_class_time_or_start(self):
        from apps.global_config.models import EmailLog
        from apps.lead.email_setup import sample_email

        for kind in (EmailLog.Kind.TEAMS_ACCOUNT, EmailLog.Kind.TEAMS_PENDING):
            _, html, text = sample_email(kind)
            self.assertNotIn('Class time', html, kind)
            self.assertNotIn('Starts on', html, kind)
            self.assertIn('Batch', html, kind)
        for kind in (EmailLog.Kind.ENROLLMENT_CONFIRMED, EmailLog.Kind.ENROLLMENT_PENDING):
            _, html, _ = sample_email(kind)
            self.assertIn('Class time', html, kind)
            self.assertNotIn('Starts on', html, kind)
        _, html, _ = sample_email(EmailLog.Kind.ENROLLMENT_CONFIRMED)
        self.assertIn('https://skillshikshya.com/terms-of-service', html)
