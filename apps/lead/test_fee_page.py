"""The student's fee page, the link to it in the emails, and payment reminders sent by hand or set up."""
from datetime import timedelta

from django.contrib.auth.models import Permission
from django.core import mail

from apps.global_config.models import EmailLog
from apps.invoices.models import Invoice
from apps.lead.fee_page import fee_code
from apps.lead.models import Enrollment, ReminderConfig
from apps.lead.test_flow_money import MoneyFlowBase, User


class FeePageTests(MoneyFlowBase):
    def page(self, code):
        self.client.force_authenticate(None)
        return self.client.get(f'/api/public/fees/{code}/')

    def test_anyone_with_the_link_sees_the_fees_as_they_are_now(self):
        enrollment = self.confirmed(paid='5000', due_dates=[
            {'due_on': self.day(0), 'amount': '10000'}, {'due_on': self.day(30), 'amount': '20000'},
        ])
        self.paid_id(enrollment, '3000')
        response = self.page(fee_code(enrollment))
        self.assertEqual(response.status_code, 200)
        data = response.data
        self.assertEqual(data['course'], 'Python')
        self.assertEqual(
            (data['amount_to_pay'], data['paid'], data['due']), ('30000.00', '8000.00', '22000.00'),
        )
        self.assertEqual(data['next_due']['amount'], '2000.00')
        self.assertEqual([row['left'] for row in data['schedule']], ['2000.00', '20000.00'])
        self.assertEqual([d['kind'] for d in data['documents']], ['invoice', 'receipt', 'receipt'])
        # Nothing to reach the student by.
        self.assertNotIn(enrollment.lead.email, str(data))
        self.assertNotIn(enrollment.lead.phone, str(data))

    def test_a_wrong_or_changed_code_finds_nothing(self):
        enrollment = self.confirmed()
        other = self.confirmed()
        code = fee_code(enrollment)
        signature = code.split('.', 1)[1]
        self.assertEqual(self.page('nonsense').status_code, 404)
        self.assertEqual(self.page(f'{other.pk}.{signature}').status_code, 404)

    def test_a_deleted_lead_has_no_fee_page(self):
        enrollment = self.confirmed()
        enrollment.lead.is_deleted = True
        enrollment.lead.save(update_fields=['is_deleted'])
        self.assertEqual(self.page(fee_code(enrollment)).status_code, 404)

    def test_the_invoices_download_only_from_their_own_page(self):
        enrollment = self.confirmed()
        other = self.confirmed()
        own = Invoice.objects.filter(enrollment=enrollment).first()
        theirs = Invoice.objects.filter(enrollment=other).first()
        code = fee_code(enrollment)
        self.client.force_authenticate(None)
        response = self.client.get(f'/api/public/fees/{code}/documents/{own.invoice_number}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertEqual(
            self.client.get(f'/api/public/fees/{code}/documents/{theirs.invoice_number}/').status_code, 404,
        )
        own.status = Invoice.Status.CANCELLED
        own.save(update_fields=['status'])
        self.assertEqual(
            self.client.get(f'/api/public/fees/{code}/documents/{own.invoice_number}/').status_code, 404,
        )
        self.assertNotIn(own.invoice_number, [d['number'] for d in self.page(code).data['documents']])

    def test_staff_get_the_link_once_the_enrollment_is_confirmed(self):
        pending = self.enroll()
        self.assertEqual(self.client.get(self.url(pending)).data['fee_link'], '')
        enrollment = self.confirmed()
        link = self.client.get(self.url(enrollment)).data['fee_link']
        self.assertTrue(link.endswith(f'/fees/{fee_code(enrollment)}'))

    def test_the_invoice_and_receipt_emails_link_to_the_page(self):
        enrollment = self.confirmed(paid='5000')
        code = fee_code(enrollment)
        invoice = EmailLog.objects.get(kind=EmailLog.Kind.ENROLLMENT_CONFIRMED, enrollment=enrollment)
        receipt = EmailLog.objects.get(kind=EmailLog.Kind.PAYMENT_RECEIVED, enrollment=enrollment)
        for log in (invoice, receipt):
            self.assertIn(f'/fees/{code}', log.body_html)
            self.assertIn('View fees and invoices', log.body_text)
        self.assertIn('Amount to Pay NPR 30,000', receipt.body_text)


class SendReminderTests(MoneyFlowBase):
    def test_a_reminder_by_hand_lists_what_is_due_and_logs_the_email(self):
        enrollment = self.confirmed(paid='4000', due_dates=[
            {'due_on': self.day(-3), 'amount': '10000'}, {'due_on': self.day(30), 'amount': '20000'},
        ])
        response = self.client.post(self.url(enrollment, 'send-reminder/'))
        self.assertEqual(response.status_code, 200, response.data)
        email = mail.outbox[-1]
        self.assertEqual(email.subject, 'Payment overdue: Python - Skill Shikshya')
        self.assertIn('(3 days late) NPR 6,000', email.body)
        log = EmailLog.objects.get(kind=EmailLog.Kind.PAYMENT_REMINDER)
        self.assertEqual((log.status, log.created_by), (EmailLog.Status.SENT, self.admin))

    def test_before_anything_is_due_it_names_the_next_due_date(self):
        enrollment = self.confirmed(paid='5000', due_dates=[
            {'due_on': self.day(0), 'amount': '5000'}, {'due_on': self.day(10), 'amount': '25000'},
        ])
        self.assertEqual(self.client.post(self.url(enrollment, 'send-reminder/')).status_code, 200)
        self.assertIn('(in 10 days) NPR 25,000', mail.outbox[-1].body)
        self.assertIn('Payment reminder: Python', mail.outbox[-1].subject)

    def test_nothing_to_pay_sends_nothing(self):
        enrollment = self.confirmed(paid='30000')
        sent = len(mail.outbox)
        response = self.client.post(self.url(enrollment, 'send-reminder/'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(mail.outbox), sent)

    def test_it_needs_the_right_to_change_enrollments(self):
        enrollment = self.confirmed()
        user = User.objects.create_user(email='viewer@test.com', name='Viewer', password='pass', branch=self.ktm)
        user.user_permissions.add(
            Permission.objects.get(codename='view_enrollment'), Permission.objects.get(codename='view_lead'),
        )
        self.client.force_authenticate(User.objects.get(pk=user.pk))
        self.assertEqual(self.client.post(self.url(enrollment, 'send-reminder/')).status_code, 403)


class ReminderSettingsTests(MoneyFlowBase):
    URL = '/api/emails/automatic/'

    def reminder(self):
        return next(e for e in self.client.get(self.URL).data if e['kind'] == 'payment_reminder')

    def test_the_switch_and_days_are_the_reminder_settings(self):
        shown = self.reminder()
        self.assertFalse(shown['enabled'])
        self.assertEqual(shown['reminder'], {'days_before': 3, 'late_days': 7, 'call_days': 15})
        response = self.client.put(
            f'{self.URL}payment_reminder/',
            {'enabled': True, 'days_before': 5, 'late_days': 10, 'call_days': 20, 'cc': ['accounts@example.com']},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        config = ReminderConfig.load()
        self.assertEqual(
            (config.is_active, config.days_before, config.late_days, config.call_days), (True, 5, 10, 20),
        )
        self.assertTrue(self.reminder()['enabled'])

    def test_the_call_comes_after_the_overdue_email(self):
        response = self.client.put(f'{self.URL}payment_reminder/', {'late_days': 15}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ReminderConfig.load().late_days, 7)

    def test_the_preview_shows_the_reminder(self):
        response = self.client.post('/api/emails/preview/', {'kind': 'payment_reminder'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('View fees and invoices', response.data['html'])
        self.assertIn('Payment due today', response.data['subject'])

    def test_reminders_cc_the_addresses_set_here(self):
        self.client.put(
            f'{self.URL}payment_reminder/', {'enabled': True, 'cc': ['accounts@example.com']}, format='json',
        )
        enrollment = self.confirmed(paid='5000', due_dates=[
            {'due_on': self.day(0), 'amount': '10000'}, {'due_on': self.day(30), 'amount': '20000'},
        ])
        from apps.lead.reminders import send_payment_reminders

        send_payment_reminders(today=self.today + timedelta(days=0))
        self.assertEqual(mail.outbox[-1].cc, ['accounts@example.com'])
        self.assertEqual(Enrollment.objects.get(pk=enrollment.pk).reminders.get().status, 'sent')
