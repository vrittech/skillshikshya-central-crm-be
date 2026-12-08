"""Paying fees online from the fee page with Fonepay, its settings, and keeping
leads with money out of the recycle bin."""
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import requests
from django.utils import timezone

from apps.global_config.fonepay import REQUEST_FIELDS, RETURN_FIELDS, sign
from apps.global_config.models import EmailLog, FonepaySettings
from apps.global_config.throttles import FeePayThrottle
from apps.invoices.models import Invoice
from apps.lead.fee_page import fee_code
from apps.lead.models import Lead, OnlinePayment, Payment, PaymentAccount
from apps.lead.online_pay import recheck_online_payments
from apps.lead.test_flow_money import MoneyFlowBase, User

SECRET = 'test-secret-key'
PID = 'TESTMERCHANT'


def answer(success=True, amount='5000.0', code='successful'):
    """Fonepay's verification answer."""
    response = mock.Mock(status_code=200)
    response.text = (
        f'<response><amount>{amount}</amount><bankCode>NIBL</bankCode><message>Done</message>'
        f'<response_code>{code}</response_code><success>{"true" if success else "false"}</success>'
        f'<txnAmount>{amount}</txnAmount><uniqueId>FP-1</uniqueId></response>'
    )
    return response


class OnlinePayBase(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        throttle = mock.patch.object(FeePayThrottle, 'allow_request', return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)
        self.account = PaymentAccount.objects.create(name='Fonepay account')
        self.settings_row = FonepaySettings(
            is_enabled=True, merchant_code=PID, account=self.account,
        )
        self.settings_row.secret_key = SECRET
        self.settings_row.save()

    def start(self, enrollment, amount='5000'):
        self.client.force_authenticate(None)
        response = self.client.post(
            f'/api/public/fees/{fee_code(enrollment)}/pay/', {'amount': amount}, format='json',
        )
        self.client.force_authenticate(self.admin)
        return response

    def started(self, enrollment, amount='5000'):
        response = self.start(enrollment, amount)
        self.assertEqual(response.status_code, 200, response.data)
        return OnlinePayment.objects.get(enrollment=enrollment)

    def reply(self, online, paid=True, signed=True, uid='FP-1', **extra):
        params = {
            'PRN': online.prn, 'PID': PID, 'PS': 'true' if paid else 'false',
            'RC': 'successful' if paid else 'failed', 'UID': uid, 'BC': 'NIBL', 'INI': '9800000000',
            'P_AMT': str(online.amount), 'R_AMT': '0', **extra,
        }
        params['DV'] = sign(SECRET if signed else 'not-the-secret', *(params[k] for k in RETURN_FIELDS))
        return params

    def come_back(self, params):
        self.client.force_authenticate(None)
        response = self.client.get('/api/public/fonepay/return/', params)
        self.client.force_authenticate(self.admin)
        return response


class StartPaymentTests(OnlinePayBase):
    def test_the_fee_page_offers_paying_online_only_while_fonepay_is_on(self):
        enrollment = self.confirmed(paid='5000')
        page = lambda: self.client.get(f'/api/public/fees/{fee_code(enrollment)}/').data['pay_online']
        self.assertTrue(page())
        self.settings_row.is_enabled = False
        self.settings_row.save()
        self.assertFalse(page())
        self.assertEqual(self.start(enrollment).status_code, 400)

    def test_nothing_left_to_pay_or_a_pending_enrollment_has_no_pay(self):
        paid_up = self.confirmed(paid='30000')
        pending = self.enroll()
        self.assertFalse(self.client.get(f'/api/public/fees/{fee_code(paid_up)}/').data['pay_online'])
        self.assertEqual(self.start(paid_up).status_code, 400)
        self.assertEqual(self.start(pending).status_code, 400)
        self.assertFalse(OnlinePayment.objects.exists())

    def test_it_sends_the_student_to_fonepay_with_a_signed_address(self):
        enrollment = self.confirmed(paid='5000')
        response = self.start(enrollment, '5000')
        self.assertEqual(response.status_code, 200, response.data)
        online = OnlinePayment.objects.get(enrollment=enrollment)
        self.assertEqual((online.amount, online.status, online.is_live), (5000, 'started', False))
        address = urlsplit(response.data['redirect_url'])
        self.assertEqual(f'{address.scheme}://{address.netloc}{address.path}',
                         'https://dev-clientapi.fonepay.com/api/merchantRequest')
        fields = {k: v[0] for k, v in parse_qs(address.query).items()}
        self.assertEqual(
            (fields['PID'], fields['MD'], fields['PRN'], fields['AMT'], fields['CRN']),
            (PID, 'P', online.prn, '5000', 'NPR'),
        )
        self.assertTrue(fields['RU'].endswith('/api/public/fonepay/return/'))
        self.assertEqual(fields['DT'], timezone.localdate().strftime('%m/%d/%Y'))
        self.assertEqual(fields['DV'], sign(SECRET, *(fields[k] for k in REQUEST_FIELDS)))

    def test_live_mode_uses_fonepays_live_site(self):
        self.settings_row.is_live = True
        self.settings_row.save()
        enrollment = self.confirmed(paid='5000')
        url = self.start(enrollment).data['redirect_url']
        self.assertTrue(url.startswith('https://clientapi.fonepay.com/api/merchantRequest?'))
        self.assertTrue(OnlinePayment.objects.get(enrollment=enrollment).is_live)

    def test_never_more_than_what_is_left(self):
        enrollment = self.confirmed(paid='5000')
        response = self.start(enrollment, '25000.01')
        self.assertEqual(response.status_code, 400)
        self.assertIn('amount', response.data)
        self.assertEqual(self.start(enrollment, '0').status_code, 400)
        self.assertEqual(self.start(enrollment, '25000').status_code, 200)

    def test_a_wrong_code_finds_nothing(self):
        self.client.force_authenticate(None)
        response = self.client.post('/api/public/fees/1.nonsense/pay/', {'amount': '10'}, format='json')
        self.assertEqual(response.status_code, 404)


@mock.patch('apps.global_config.fonepay.requests.get')
class ReturnTests(OnlinePayBase):
    def test_a_confirmed_payment_is_recorded_once_with_its_receipt(self, get):
        get.return_value = answer(amount='5000.0')
        enrollment = self.confirmed(paid='5000')
        online = self.started(enrollment)
        response = self.come_back(self.reply(online))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].endswith(f'/fees/{fee_code(enrollment)}?payment=paid'))

        payment = Payment.objects.get(enrollment=enrollment, payment_method='fonepay')
        self.assertEqual(
            (payment.amount, payment.status, payment.account, payment.transaction_reference, payment.received_by),
            (5000, 'successful', self.account, 'FP-1', None),
        )
        online.refresh_from_db()
        self.assertEqual((online.status, online.payment, online.fonepay_uid), ('paid', payment, 'FP-1'))
        self.assertNotIn('DV', online.reply)
        self.assertTrue(Invoice.objects.filter(payment=payment, type='payment', status='active').exists())
        self.assertTrue(EmailLog.objects.filter(
            kind=EmailLog.Kind.PAYMENT_RECEIVED, enrollment=enrollment, invoice__payment=payment,
        ).exists())
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.remaining_amount, 20000)

        # Opened again (refresh, back button): nothing more is recorded or asked.
        again = self.come_back(self.reply(online))
        self.assertTrue(again['Location'].endswith('?payment=paid'))
        self.assertEqual(Payment.objects.filter(enrollment=enrollment, payment_method='fonepay').count(), 1)
        self.assertEqual(get.call_count, 1)
        sent = get.call_args.kwargs['params']
        self.assertEqual((sent['PRN'], sent['AMT'], sent['UID']), (online.prn, '5000', 'FP-1'))
        self.assertEqual(sent['DV'], sign(SECRET, PID, '5000', online.prn, '', 'FP-1'))

    def test_a_made_up_return_records_nothing(self, get):
        get.return_value = answer(success=False)
        enrollment = self.confirmed(paid='5000')
        online = self.started(enrollment)
        response = self.come_back(self.reply(online, signed=False))
        self.assertTrue(response['Location'].endswith('?payment=failed'))
        online.refresh_from_db()
        self.assertEqual((online.status, online.reply), ('started', {}))
        self.assertFalse(Payment.objects.filter(payment_method='fonepay').exists())

    def test_a_signed_not_paid_return_is_not_paid_without_asking(self, get):
        enrollment = self.confirmed(paid='5000')
        online = self.started(enrollment)
        response = self.come_back(self.reply(online, paid=False))
        self.assertTrue(response['Location'].endswith('?payment=failed'))
        online.refresh_from_db()
        self.assertEqual(online.status, 'failed')
        get.assert_not_called()

    def test_a_different_amount_is_not_recorded(self, get):
        get.return_value = answer(amount='50.0')
        enrollment = self.confirmed(paid='5000')
        online = self.started(enrollment)
        response = self.come_back(self.reply(online))
        self.assertTrue(response['Location'].endswith('?payment=checking'))
        self.assertFalse(Payment.objects.filter(payment_method='fonepay').exists())

    def test_an_unknown_reference_is_not_found(self, get):
        self.assertEqual(self.come_back({'PRN': 'CRM-NOPE'}).status_code, 404)

    def test_fonepay_out_of_reach_waits_and_is_asked_again(self, get):
        get.side_effect = requests.ConnectionError('down')
        enrollment = self.confirmed(paid='5000')
        online = self.started(enrollment)
        response = self.come_back(self.reply(online))
        self.assertTrue(response['Location'].endswith('?payment=checking'))
        online.refresh_from_db()
        self.assertEqual((online.status, online.fonepay_uid), ('checking', 'FP-1'))
        self.assertFalse(Payment.objects.filter(payment_method='fonepay').exists())

        recheck_online_payments()  # still down
        online.refresh_from_db()
        self.assertEqual(online.status, 'checking')

        get.side_effect = None
        get.return_value = answer(amount='5000.0')
        self.assertEqual(recheck_online_payments(), 1)
        online.refresh_from_db()
        self.assertEqual(online.status, 'paid')
        self.assertEqual(Payment.objects.filter(enrollment=enrollment, payment_method='fonepay').count(), 1)

    def test_after_a_day_unconfirmed_counts_as_not_paid(self, get):
        get.return_value = answer(success=False, code='failed')
        enrollment = self.confirmed(paid='5000')
        online = self.started(enrollment)
        self.come_back(self.reply(online))
        online.refresh_from_db()
        self.assertEqual(online.status, 'checking')
        OnlinePayment.objects.filter(pk=online.pk).update(created_at=timezone.now() - timedelta(days=2))
        recheck_online_payments()
        online.refresh_from_db()
        self.assertEqual(online.status, 'failed')
        self.assertFalse(Payment.objects.filter(payment_method='fonepay').exists())


class FonepaySettingsTests(OnlinePayBase):
    URL = '/api/settings/fonepay/'

    def test_admins_save_it_and_the_secret_never_comes_back(self):
        data = self.client.get(self.URL).data
        self.assertEqual((data['enabled'], data['merchant_code'], data['account']), (True, PID, self.account.pk))
        self.assertTrue(data['secret_key_set'])
        self.assertNotIn(SECRET, str(data))
        self.assertTrue(data['return_url'].endswith('/api/public/fonepay/return/'))

        body = {'enabled': True, 'live': True, 'merchant_code': 'NEWPID', 'secret_key': '', 'account': self.account.pk}
        response = self.client.put(self.URL, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        row = FonepaySettings.objects.get()
        self.assertEqual((row.merchant_code, row.secret_key, row.is_live), ('NEWPID', SECRET, True))

        self.client.put(self.URL, {**body, 'secret_key': 'another'}, format='json')
        self.assertEqual(FonepaySettings.objects.get().secret_key, 'another')

    def test_it_needs_an_active_account_and_a_secret(self):
        closed = PaymentAccount.objects.create(name='Closed', is_active=False)
        body = {'enabled': True, 'live': False, 'merchant_code': PID, 'account': closed.pk}
        self.assertEqual(self.client.put(self.URL, body, format='json').status_code, 400)
        FonepaySettings.objects.all().delete()
        response = self.client.put(self.URL, {**body, 'account': self.account.pk}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('secret_key', response.data)

    def test_remove_turns_it_off(self):
        self.assertEqual(self.client.delete(self.URL).status_code, 200)
        row = FonepaySettings.objects.get()
        self.assertEqual((row.is_enabled, row.merchant_code, row.secret_key), (False, '', ''))

    def test_only_admins(self):
        user = User.objects.create_user(email='staffless@test.com', name='Clerk', password='pass', branch=self.ktm)
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(self.URL).status_code, 403)


class RecycleBinTests(MoneyFlowBase):
    def test_a_lead_with_a_confirmed_enrollment_stays_out_of_the_recycle_bin(self):
        enrollment = self.confirmed(paid='5000')
        response = self.client.delete(f'/api/leads/{enrollment.lead_id}/')
        self.assertEqual(response.status_code, 400)
        self.assertIn('recycle bin', response.data['detail'])
        self.assertFalse(Lead._base_manager.get(pk=enrollment.lead_id).is_deleted)

    def test_a_lead_without_money_can_still_go(self):
        pending = self.enroll()
        plain = self.lead()
        for lead_id in (pending.lead_id, plain.id):
            self.assertEqual(self.client.delete(f'/api/leads/{lead_id}/').status_code, 204)
            self.assertTrue(Lead._base_manager.get(pk=lead_id).is_deleted)
