"""Giving certificates like the website admin: a date, Save only or Save and send,
Google Chat cards, the admin's email, and numbers the website doesn't have."""
from datetime import timedelta
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from apps.course import certificates
from apps.course.closing import nepal_today
from apps.course.models import Certificate
from apps.course.test_flow_batches import FlowBase
from apps.global_config.models import CertificateSettings, EmailLog

WEBHOOK = 'https://chat.googleapis.com/v1/spaces/AAA/messages?key=k&token=t'


class CertificateIssueTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.batch = self._batch('Python 14', seats=5)
        self.student = self._enroll(self.batch)
        self._ok(self._confirm(self.student))

    def give(self, **extra):
        body = {'course_batch': self.batch.id, 'enrollments': [self.student.id], **extra}
        return self.client.post('/api/certificates/give/', body, format='json')

    def save_webhook(self):
        row = CertificateSettings.load() or CertificateSettings()
        row.chat_webhook = WEBHOOK
        row.save()

    def cards(self, response_maker):
        """The Chat cards a step posts (titles), the worker's post faked."""
        with mock.patch('apps.course.tasks.post_certificate_card.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = response_maker()
        return response, [call.args[0]['text'] for call in delay.call_args_list]

    def test_save_only_then_send_then_send_again(self):
        given = self._ok(self.give(send=False), 201)['given'][0]
        self.assertIsNone(given['email_sent_at'])
        self.assertFalse(EmailLog.objects.filter(kind=EmailLog.Kind.CERTIFICATE).exists())
        sent = self._ok(self.client.post(f"/api/certificates/{given['id']}/send/"))
        self.assertEqual(sent['certificate']['email_attempts'], 1)
        self.assertIsNotNone(sent['certificate']['email_sent_at'])
        again = self._ok(self.client.post(f"/api/certificates/{given['id']}/send/"))
        self.assertEqual(again['certificate']['email_attempts'], 2)
        self.assertEqual(EmailLog.objects.filter(kind=EmailLog.Kind.CERTIFICATE).count(), 2)

    def test_save_and_send_emails_the_admins_email(self):
        given = self._ok(self.give(), 201)['given'][0]
        self.assertEqual(given['email_attempts'], 1)
        log = EmailLog.objects.get(kind=EmailLog.Kind.CERTIFICATE)
        self.assertEqual(log.subject, 'Mission Accomplished! Your Python Certificate is Ready - Skill Shikshya')
        self.assertIn('Access your certificate', log.body_html)
        self.assertIn(f"https://skillshikshya.com/verify-certificates/{given['number']}", log.body_html)
        self.assertEqual(log.certificate_id, given['id'])

    def test_a_future_date_is_kept_and_warns_the_chat_space(self):
        self.save_webhook()
        later = nepal_today() + timedelta(days=3)
        with mock.patch('apps.course.tasks.post_certificate_card.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.give(completed_on=str(later), send=False, early_reason='Job application')
        given = self._ok(response, 201)['given'][0]
        cert = Certificate.objects.get()
        self.assertEqual((cert.completed_on, cert.early_reason), (later, 'Job application'))
        self.assertTrue(given['issued_early'])
        cards = [call.args[0] for call in delay.call_args_list]
        self.assertEqual([c['text'] for c in cards], ['⚠️ Future completion date', 'Certificate saved'])
        self.assertIn('Job application', str(cards[0]))

    # ------------------------------------------------------------ issuing early

    def early_giver(self, *, may_issue_early):
        from django.contrib.auth.models import Group, Permission

        from apps.account.models import User

        group = Group.objects.create(name=f'Gives certificates {may_issue_early}')
        names = ['view_enrollment', 'change_enrollment'] + (['issue_early'] if may_issue_early else [])
        group.permissions.add(*Permission.objects.filter(codename__in=names))
        user = User.objects.create_user(email=f'giver{may_issue_early}@test.com', name='Giver', password='x')
        user.groups.add(group)
        return User.objects.get(pk=user.pk)

    def test_issuing_early_needs_the_right_and_a_reason(self):
        later = str(nepal_today() + timedelta(days=30))
        self._as(self.early_giver(may_issue_early=False))
        self._refused(self.give(completed_on=later, send=False, early_reason='Job'), "can't issue certificates early")
        self._ok(self.give(send=False), 201)  # today is fine
        Certificate.objects.all().delete()
        self._as(self.early_giver(may_issue_early=True))
        self._refused(self.give(completed_on=later, send=False), 'Say why')
        self._refused(self.give(completed_on=later, send=False, early_reason='   '), 'Say why')
        given = self._ok(self.give(completed_on=later, send=False, early_reason=' Visa '), 201)['given'][0]
        self.assertEqual((given['early_reason'], given['issued_early']), ('Visa', True))

    def test_a_reason_is_dropped_when_the_date_is_not_early(self):
        given = self._ok(self.give(send=False, early_reason='Job'), 201)['given'][0]
        self.assertEqual((given['early_reason'], given['issued_early']), ('', False))

    def test_no_date_before_the_batch_started(self):
        before = str(self.batch.start_date - timedelta(days=1))
        self._refused(self.give(completed_on=before, send=False), "can't be before the batch started")

    def test_issued_early_filter(self):
        later = str(nepal_today() + timedelta(days=5))
        self._ok(self.give(completed_on=later, send=False, early_reason='Job'), 201)
        other = self._enroll(self.batch)
        self._ok(self._confirm(other))
        self._ok(self.client.post('/api/certificates/give/', {
            'course_batch': self.batch.id, 'enrollments': [other.id], 'send': False,
        }, format='json'), 201)
        rows = self._ok(self.client.get('/api/certificates/', {'early': 'true'}))['results']
        self.assertEqual([r['enrollment'] for r in rows], [self.student.id])

    def test_a_student_who_leaves_before_the_date_warns_once(self):
        from apps.lead.models import Notification

        self.save_webhook()
        later = nepal_today() + timedelta(days=20)
        self._ok(self.give(completed_on=str(later), send=False, early_reason='Job'), 201)
        cancel = lambda: self.client.post(self._url(self.student, 'cancel/'), {'reason': 'Moved abroad'}, format='json')
        with mock.patch('apps.course.tasks.post_certificate_card.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                self._ok(cancel())
        cards = [call.args[0] for call in delay.call_args_list]
        self.assertEqual([c['text'] for c in cards], ['⚠️ Student left before the completion date'])
        self.assertIn('is now cancelled', str(cards[0]))
        cert = Certificate.objects.get()
        self.assertIsNotNone(cert.left_early_noticed_at)
        notice = Notification.objects.get(recipient=self.admin, title='Certificate issued early: student left')
        self.assertIn(cert.number, notice.message)
        self.assertEqual(notice.link, f'/certificates?search={cert.number}')
        # once: another change to the enrollment says nothing more
        from apps.course.certificates import notice_left_early

        with mock.patch('apps.course.tasks.post_certificate_card.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                notice_left_early(self.student.id)
        self.assertEqual(delay.call_count, 0)

    def test_a_paused_student_left_the_batch(self):
        self.save_webhook()
        self._ok(self.give(completed_on=str(nepal_today() + timedelta(days=20)), send=False, early_reason='Job'), 201)
        with mock.patch('apps.course.tasks.post_certificate_card.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                self._ok(self.client.post(self._url(self.student, 'pause/'), {'reason': 'Exams'}, format='json'))
        self.assertIn('left the batch', str(delay.call_args_list[0].args[0]))

    def test_a_student_still_in_the_batch_says_nothing(self):
        from apps.course.certificates import notice_left_early

        self.save_webhook()
        self._ok(self.give(completed_on=str(nepal_today() + timedelta(days=20)), send=False, early_reason='Job'), 201)
        with mock.patch('apps.course.tasks.post_certificate_card.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                notice_left_early(self.student.id)
        self.assertEqual(delay.call_count, 0)
        self.assertIsNone(Certificate.objects.get().left_early_noticed_at)

    # ------------------------------------------------------------ the website's copy

    def test_the_public_check_gives_the_website_the_certificate_page(self):
        given = self._ok(self.give(send=False), 201)['given'][0]
        self.client.force_authenticate(None)
        url = f"/api/public/certificates/{given['number']}/"
        plain = self._ok(self.client.get(url))
        self.assertNotIn('html', plain)
        page = self._ok(self.client.get(url, {'html': 1}))['html']
        self.assertIn('class="ssc-page"', page)
        self.assertIn(given['number'], page)
        self.assertIn('fonts.googleapis.com/css2?family=Outfit', page)
        self.assertIn('data:image/jpeg;base64,', page)
        self.assertNotIn('file://', page)
        Certificate.objects.filter(pk=given['id']).update(cancelled_at=timezone.now())
        gone = self._ok(self.client.get(url, {'html': 1}))
        self.assertEqual(gone['status'], 'cancelled')
        self.assertNotIn('html', gone)

    def test_chat_cards_for_send_resend_and_cancel(self):
        self.save_webhook()
        response, titles = self.cards(lambda: self.give())
        cert = self._ok(response, 201)['given'][0]
        self.assertEqual(titles, ['Certificate issued and emailed'])
        _, titles = self.cards(lambda: self.client.post(f"/api/certificates/{cert['id']}/send/"))
        self.assertEqual(titles, ['Certificate re-sent'])
        _, titles = self.cards(
            lambda: self.client.post(f"/api/certificates/{cert['id']}/cancel/", {'reason': 'Wrong name'}, format='json')
        )
        self.assertEqual(titles, ['Certificate cancelled'])

    def test_no_chat_space_posts_nothing(self):
        response, titles = self.cards(lambda: self.give())
        self._ok(response, 201)
        self.assertEqual(titles, [])

    def test_chat_webhook_setting_is_checked_and_never_sent_back(self):
        url = '/api/settings/certificate/'
        bad = self.client.put(url, {'chat_webhook': 'https://example.com/hook'}, format='json')
        self.assertEqual(bad.status_code, 400)
        saved = self._ok(self.client.put(url, {'chat_webhook': WEBHOOK}, format='json'))
        self.assertTrue(saved['chat_webhook_set'])
        self.assertNotIn(WEBHOOK, str(saved))
        kept = self._ok(self.client.put(url, {'signer_name': 'Ashok Thapa'}, format='json'))
        self.assertTrue(kept['chat_webhook_set'])
        cleared = self._ok(self.client.put(url, {'chat_webhook_clear': True}, format='json'))
        self.assertFalse(cleared['chat_webhook_set'])

    @override_settings(CERTIFICATE_WEBSITE_API='https://base.example.com/api/')
    def test_a_number_the_website_has_is_skipped(self):
        def website(url, params, timeout):
            reply = mock.Mock()
            reply.json.return_value = {'results': (
                [{'certificate_number': params['certificate_number']}]
                if params['certificate_number'] == 'P260001' else []
            )}
            return reply

        with mock.patch('requests.get', side_effect=website):
            self.assertEqual(certificates.next_number('Python', 2026), 'P260002')
        with mock.patch('requests.get', side_effect=OSError('down')):
            self.assertEqual(certificates.next_number('Python', 2026), 'P260001')

    def test_certificates_given_before_are_not_shown_as_not_sent(self):
        import importlib

        from django.apps import apps as django_apps

        cert = Certificate.objects.get(pk=self._ok(self.give(send=False), 201)['given'][0]['id'])
        for status in (EmailLog.Status.SENT, EmailLog.Status.FAILED, EmailLog.Status.SKIPPED):
            EmailLog.objects.create(
                kind=EmailLog.Kind.CERTIFICATE, status=status, to_email='a@b.c', subject='s',
                body_html='', body_text='', certificate=cert,
            )
        migration = importlib.import_module('apps.course.migrations.0022_certificate_email_sent_backfill')
        migration.backfill(django_apps, None)
        cert.refresh_from_db()
        self.assertIsNotNone(cert.email_sent_at)
        self.assertEqual(cert.email_attempts, 2)
