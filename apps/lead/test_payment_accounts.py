"""Payment accounts: set on Settings, picked when money is received."""
import importlib

from django.apps import apps as django_apps
from django.utils import timezone

from apps.account.models import User
from apps.global_config.models import EmailLog
from apps.global_config.testing import give_rights
from apps.lead.models import EnrollmentHistory, Payment, PaymentAccount
from apps.lead.test_flow_money import MoneyFlowBase, money
from apps.lead.timeline import lead_timeline
from apps.workspace.models import Workspace

fill_migration = importlib.import_module('apps.lead.migrations.0052_fill_payment_accounts')


class PaymentAccountTests(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        self.b2c = Workspace.objects.get(slug='b2c')
        self.kumari = PaymentAccount.objects.create(workspace=self.b2c, name='Kumari Bank')

    def confirm_into(self, enrollment, account, paid='5000'):
        body = {'first_payment': {'amount': paid, 'account': account.id if account else None}}
        if account is None:
            body['first_payment'].pop('account')
        return self.client.post(self.url(enrollment, 'confirm/'), body, format='json')

    # ---- Settings list

    def test_every_workspace_starts_with_cash_and_esewa(self):
        for workspace in Workspace.objects.all():
            names = set(PaymentAccount._base_manager.filter(workspace=workspace).values_list('name', flat=True))
            self.assertTrue({'Cash', 'eSewa'} <= names, (workspace.slug, names))

    def test_add_rename_and_switch_off(self):
        response = self.client.post('/api/payment-accounts/', {'name': ' Laxmi Bank '}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['name'], 'Laxmi Bank')
        self.assertTrue(response.data['is_active'])
        response = self.client.patch(
            f"/api/payment-accounts/{response.data['id']}/", {'is_active': False}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['is_active'])

    def test_the_same_name_twice_is_refused(self):
        response = self.client.post('/api/payment-accounts/', {'name': 'kumari bank'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('name', response.data)

    def test_an_account_with_payments_cannot_be_deleted(self):
        self.assertEqual(self.confirm_into(self.enroll(), self.kumari).status_code, 200)
        response = self.client.delete(f'/api/payment-accounts/{self.kumari.id}/')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(PaymentAccount.objects.filter(pk=self.kumari.pk).exists())

    def test_an_unused_account_can_be_deleted(self):
        response = self.client.delete(f'/api/payment-accounts/{self.kumari.id}/')
        self.assertEqual(response.status_code, 204)

    # ---- Receiving money

    def test_confirm_records_the_account(self):
        enrollment = self.enroll()
        response = self.confirm_into(enrollment, self.kumari)
        self.assertEqual(response.status_code, 200, response.data)
        payment = Payment.objects.get(enrollment=enrollment)
        self.assertEqual((payment.account_id, payment.payment_method), (self.kumari.id, None))
        self.assertEqual(payment.account_name, 'Kumari Bank')

    def test_a_payment_needs_an_account(self):
        enrollment = self.enroll()
        response = self.confirm_into(enrollment, None)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Payment.objects.filter(enrollment=enrollment).exists())

    def test_a_switched_off_account_is_refused(self):
        self.kumari.is_active = False
        self.kumari.save()
        response = self.confirm_into(self.enroll(), self.kumari)
        self.assertEqual(response.status_code, 400)

    def test_record_payment_into_an_account(self):
        enrollment = self.confirmed()
        response = self.client.post(self.url(enrollment, 'payments/'), {
            'amount': '2000', 'payment_date': timezone.now().isoformat(),
            'account': self.kumari.id, 'status': 'successful',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['account_name'], 'Kumari Bank')

    def test_record_payment_without_an_account_is_refused(self):
        enrollment = self.confirmed()
        response = self.client.post(self.url(enrollment, 'payments/'), {
            'amount': '2000', 'payment_date': timezone.now().isoformat(), 'status': 'successful',
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('account', response.data)

    def test_payments_list_shows_and_filters_by_account(self):
        enrollment = self.enroll()
        self.confirm_into(enrollment, self.kumari)
        self.client.post(self.url(enrollment, 'payments/'), {
            'amount': '1000', 'payment_date': timezone.now().isoformat(),
            'payment_method': 'cash', 'status': 'successful',
        }, format='json')
        response = self.client.get('/api/payments/', {'account': self.kumari.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(r['amount'], r['account_name']) for r in response.data['results']],
            [('5000.00', 'Kumari Bank')],
        )

    def test_receipt_email_and_history_name_the_account(self):
        enrollment = self.confirmed()
        response = self.client.post(self.url(enrollment, 'payments/'), {
            'amount': '2000', 'payment_date': timezone.now().isoformat(),
            'account': self.kumari.id, 'status': 'successful',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item = next(i for i in lead_timeline(enrollment.lead) if i['id'] == f"money-payment-{response.data['id']}")
        self.assertIn('Kumari Bank', item['detail'])
        email = EmailLog.objects.filter(kind=EmailLog.Kind.PAYMENT_RECEIVED).latest('id')
        self.assertIn('Kumari Bank', email.body_text)

    def test_revenue_by_account(self):
        from apps.leadreport import services as report
        from rest_framework.test import APIRequestFactory
        enrollment = self.enroll()
        self.confirm_into(enrollment, self.kumari, paid='5000')
        Payment.objects.create(
            enrollment=enrollment, amount=money(1000), payment_date=timezone.now(),
            payment_method='khalti', status='successful',
        )
        request = APIRequestFactory().get('/api/reports/revenue/')
        request.user = self.admin
        rows = report.revenue_report(request)['by_payment_method']
        self.assertEqual(
            [(r['account_name'], r['amount'], r['count']) for r in rows],
            [('Kumari Bank', money(5000), 1), ('Khalti', money(1000), 1)],
        )


class FillPaymentAccountsTests(MoneyFlowBase):
    """The migration that moves payments from before accounts onto accounts."""

    def test_old_methods_become_accounts_and_only_cash_and_esewa_stay_on(self):
        b2c = Workspace.objects.get(slug='b2c')
        enrollment = self.confirmed()
        old = [
            Payment.objects.create(
                enrollment=enrollment, amount=money(100), payment_date=timezone.now(),
                payment_method=method, status='successful',
            )
            for method in ('cash', 'esewa', 'khalti', 'bank_transfer')
        ]
        fill_migration.fill(django_apps, None)
        accounts = {
            a.name: a for a in PaymentAccount._base_manager.filter(workspace=b2c)
        }
        for payment, name in zip(old, ('Cash', 'eSewa', 'Khalti', 'Bank Transfer')):
            payment.refresh_from_db()
            self.assertEqual(payment.account_id, accounts[name].id)
        self.assertTrue(accounts['Cash'].is_active and accounts['eSewa'].is_active)
        self.assertFalse(accounts['Khalti'].is_active or accounts['Bank Transfer'].is_active)


class ChangePaymentAccountTests(MoneyFlowBase):
    """A payment put in the wrong account is moved once someone else approves it."""

    def setUp(self):
        super().setUp()
        b2c = Workspace.objects.get(slug='b2c')
        self.old = PaymentAccount.objects.create(workspace=b2c, name='Bank Transfer', is_active=False)
        self.laxmi = PaymentAccount.objects.create(workspace=b2c, name='Laxmi Bank')
        self.enrollment = self.confirmed()
        self.payment = Payment.objects.get(enrollment=self.enrollment)
        Payment.objects.filter(pk=self.payment.pk).update(account=self.old)

    def change(self, account, reason='Wrong account picked', payment=None):
        payment = payment or self.payment
        return self.client.post(
            self.url(self.enrollment, f'payments/{payment.id}/account/'),
            {'account': account.id, 'reason': reason}, format='json',
        )

    def approve(self, correction):
        """By another person: nobody approves their own, the super admin included."""
        other = User.objects.create_user(email='other@test.com', name='Other', password='x')
        self.client.force_authenticate(give_rights(other, 'lead.approve_paymentchangerequest'))
        response = self.client.post(f'/api/payment-corrections/{correction}/approve/')
        self.client.force_authenticate(self.admin)
        self.assertEqual(response.status_code, 200, response.data)
        return other

    def test_change_moves_the_payment_once_approved_and_logs_it(self):
        response = self.change(self.laxmi)
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data['account_name'], 'Bank Transfer')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.account_id, self.old.id)

        other = self.approve(response.data['waiting_correction']['id'])
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.account_id, self.payment.amount), (self.laxmi.id, money(5000)))
        row = EnrollmentHistory.objects.filter(
            enrollment=self.enrollment, action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        ).get()
        self.assertIn('Account: Bank Transfer → Laxmi Bank. Wrong account picked', row.reason)
        self.assertEqual(
            (row.before['account_name'], row.after['account_name']), ('Bank Transfer', 'Laxmi Bank'),
        )
        self.assertEqual(row.performed_by, other)

    def test_a_reason_is_needed(self):
        self.assertEqual(self.change(self.laxmi, reason='  ').status_code, 400)

    def test_only_an_active_other_account(self):
        self.assertEqual(self.change(self.old).status_code, 400)
        self.approve(self.change(self.laxmi).data['waiting_correction']['id'])
        self.assertEqual(self.change(self.laxmi).status_code, 400)

    def test_move_and_delete_an_account(self):
        second = Payment.objects.create(
            enrollment=self.enrollment, amount=money(1000), payment_date=timezone.now(),
            account=self.old, status='voided',
        )
        response = self.client.post(
            f'/api/payment-accounts/{self.old.id}/move-and-delete/', {'move_to': self.laxmi.id}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['moved'], 2)
        self.assertFalse(PaymentAccount._base_manager.filter(pk=self.old.pk).exists())
        for payment in (self.payment, second):
            payment.refresh_from_db()
            self.assertEqual(payment.account_id, self.laxmi.id)
        self.assertEqual(
            EnrollmentHistory.objects.filter(action=EnrollmentHistory.Action.CHANGE_ACCOUNT).count(), 2,
        )

    def test_move_and_delete_needs_another_account(self):
        self.old.is_active = True
        self.old.save()
        response = self.client.post(
            f'/api/payment-accounts/{self.old.id}/move-and-delete/', {'move_to': self.old.id}, format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(PaymentAccount._base_manager.filter(pk=self.old.pk).exists())

    def test_call_outcome_shows_as_words_in_history(self):
        from apps.lead.models import LeadCall
        lead = self.enrollment.lead
        LeadCall.objects.create(
            lead=lead, call_timestamp=timezone.now(), direction='outbound',
            outcome='no_answer', notes='Call not received',
        )
        item = next(i for i in lead_timeline(lead) if i['kind'] == 'call')
        self.assertEqual(item['detail'], 'No answer · Call not received')
