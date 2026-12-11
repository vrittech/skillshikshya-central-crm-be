"""Giving certificates like the website admin: a date, Save only or Save and send,
Google Chat cards, the admin's email, and numbers the website doesn't have."""
from datetime import timedelta
from unittest import mock

from django.test import override_settings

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
        response, titles = self.cards(lambda: self.give(completed_on=str(later), send=False))
        self._ok(response, 201)
        self.assertEqual(Certificate.objects.get().completed_on, later)
        self.assertEqual(titles, ['⚠️ Future completion date', 'Certificate saved'])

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
