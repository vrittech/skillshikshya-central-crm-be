"""Settings › SMS and WhatsApp: saved values, .env fallback field by field,
encrypted API keys that never come back, and the Test button.

Nothing here reaches a provider: requests.post is replaced in every test that sends.
"""
from unittest import mock

from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.global_config.integrations import sms_config, whatsapp_config
from apps.global_config.models import MessagingSettings
from apps.lead import messaging
from apps.lead.test_messaging import PROVIDERS, reply

URL = '/api/settings/messaging/'
TEST_URL = '/api/settings/messaging/test/'
NO_PROVIDERS = dict(
    EASY_SERVICE_SMS_ENDPOINT='', EASY_SERVICE_SMS_X_API_KEY='', NT_SENDER_ID='', NCELL_SENDER_ID='',
    BRANDING_BEAM_ENDPOINT='', BRANDING_BEAM_X_API_KEY='', BRANDING_BEAM_DELAY_MS=1500,
)
SMS_SENT = {'cost': 0.6, 'pages': 1, 'batch_id': 'sbat_1', 'failed_numbers': []}


class Base(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email='admin@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True)
        self.client.force_authenticate(self.admin)

    def put(self, data):
        return self.client.put(URL, data, format='json')


@override_settings(**NO_PROVIDERS)
class MessagingSettingsTests(Base):
    def test_only_admins(self):
        user = User.objects.create_user(email='c@test.com', name='Counselor', password='pass')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(URL).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.put({'sms': {'endpoint': 'https://x.test'}}).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post(TEST_URL, {'channel': 'sms', 'to': '9800000001'}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_nothing_set(self):
        res = self.client.get(URL)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data['sms']['ready'])
        self.assertEqual(res.data['sms']['source'], 'none')
        self.assertEqual(res.data['sms']['endpoint'], {'saved': '', 'in_use': '', 'source': 'none'})
        self.assertEqual(res.data['sms']['api_key'], {'saved': False, 'set': False, 'source': 'none'})
        self.assertEqual(res.data['whatsapp']['delay_ms'], {'saved': None, 'in_use': 1500, 'source': 'server'})
        self.assertIsNone(res.data['updated_at'])
        self.assertFalse(messaging.ready(messaging.SMS))

    @override_settings(**PROVIDERS)
    def test_server_values_show_without_the_keys(self):
        res = self.client.get(URL)
        self.assertTrue(res.data['sms']['ready'])
        self.assertEqual(res.data['sms']['source'], 'server')
        self.assertEqual(res.data['sms']['endpoint'], {'saved': '', 'in_use': 'https://sms.test/send', 'source': 'server'})
        self.assertEqual(res.data['sms']['api_key'], {'saved': False, 'set': True, 'source': 'server'})
        self.assertEqual(res.data['sms']['nt_sender_id']['in_use'], 'NT_ID')
        self.assertTrue(res.data['whatsapp']['ready'])
        self.assertNotIn('sms-key', str(res.data))
        self.assertNotIn('wa-key', str(res.data))

    def test_save_encrypts_the_keys_and_hides_them(self):
        res = self.put({
            'sms': {
                'endpoint': 'https://sms.saved/send', 'api_key': 'saved-sms-key-1',
                'nt_sender_id': 'SKILL_NT', 'ncell_sender_id': 'SKILL_NCELL',
            },
            'whatsapp': {'endpoint': 'https://wa.saved/send', 'api_key': 'saved-wa-key-1', 'delay_ms': 800},
        })
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertTrue(res.data['sms']['ready'])
        self.assertEqual(res.data['sms']['source'], 'saved')
        self.assertEqual(res.data['sms']['api_key'], {'saved': True, 'set': True, 'source': 'saved'})
        self.assertEqual(res.data['whatsapp']['delay_ms'], {'saved': 800, 'in_use': 800, 'source': 'saved'})
        self.assertEqual(res.data['updated_by_name'], 'Admin')
        self.assertNotIn('saved-sms-key-1', str(res.data))
        self.assertNotIn('saved-wa-key-1', str(res.data))
        row = MessagingSettings.objects.get()
        self.assertNotIn('saved-sms-key-1', row.sms_api_key_encrypted)
        self.assertNotIn('saved-wa-key-1', row.whatsapp_api_key_encrypted)
        self.assertEqual(row.sms_api_key, 'saved-sms-key-1')
        self.assertEqual(row.whatsapp_api_key, 'saved-wa-key-1')

    @override_settings(**PROVIDERS)
    def test_blank_values_fall_back_to_the_server_field_by_field(self):
        self.put({'sms': {'api_key': 'saved-sms-key-1', 'nt_sender_id': 'SKILL_NT'}})
        cfg = sms_config()
        self.assertEqual(cfg.endpoint, 'https://sms.test/send')
        self.assertEqual(cfg.api_key, 'saved-sms-key-1')
        self.assertEqual(cfg.nt_sender_id, 'SKILL_NT')
        self.assertEqual(cfg.ncell_sender_id, 'NCELL_ID')
        self.assertEqual(cfg.sources, {
            'endpoint': 'server', 'api_key': 'saved', 'nt_sender_id': 'saved', 'ncell_sender_id': 'server',
        })
        self.assertEqual(cfg.source, 'saved')
        # Emptying a saved value goes back to the server's.
        self.put({'sms': {'nt_sender_id': ''}})
        self.assertEqual(sms_config().nt_sender_id, 'NT_ID')

    def test_keys_left_out_keep_their_value(self):
        self.put({'sms': {'endpoint': 'https://sms.saved/send', 'api_key': 'saved-sms-key-1', 'nt_sender_id': 'A'}})
        res = self.put({'sms': {'api_key': ''}, 'whatsapp': {'delay_ms': 0}})
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        row = MessagingSettings.objects.get()
        self.assertEqual(row.sms_endpoint, 'https://sms.saved/send')
        self.assertEqual(row.nt_sender_id, 'A')
        self.assertEqual(row.sms_api_key, 'saved-sms-key-1')
        self.assertEqual(row.whatsapp_delay_ms, 0)
        self.assertEqual(whatsapp_config().delay_ms, 0)

    @override_settings(**PROVIDERS)
    def test_clearing_a_key_goes_back_to_the_server_one(self):
        self.put({'whatsapp': {'api_key': 'saved-wa-key-1', 'delay_ms': 900}})
        self.assertEqual(whatsapp_config().api_key, 'saved-wa-key-1')
        res = self.put({'whatsapp': {'api_key_clear': True, 'delay_ms': None}})
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertEqual(res.data['whatsapp']['api_key'], {'saved': False, 'set': True, 'source': 'server'})
        self.assertEqual(res.data['whatsapp']['delay_ms'], {'saved': None, 'in_use': 1500, 'source': 'server'})
        self.assertEqual(MessagingSettings.objects.get().whatsapp_api_key_encrypted, '')
        self.assertEqual(whatsapp_config().api_key, 'wa-key')

    def test_bad_values_are_refused(self):
        cases = [
            ({'sms': {'endpoint': 'http://sms.test/send'}}, 'endpoint'),
            ({'sms': {'endpoint': 'not a link'}}, 'endpoint'),
            ({'sms': {'nt_sender_id': 'bad<id>'}}, 'nt_sender_id'),
            ({'sms': {'ncell_sender_id': 'x' * 31}}, 'ncell_sender_id'),
            ({'sms': {'api_key': 'has a space'}}, 'api_key'),
            ({'whatsapp': {'delay_ms': -1}}, 'delay_ms'),
            ({'whatsapp': {'delay_ms': 60001}}, 'delay_ms'),
            ({'whatsapp': {'api_key': 'new-key', 'api_key_clear': True}}, 'api_key_clear'),
        ]
        for data, name in cases:
            res = self.put(data)
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, data)
            section = 'sms' if 'sms' in data else 'whatsapp'
            self.assertIn(name, res.data[section], data)
        self.assertEqual(self.put({}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(MessagingSettings.objects.exists())

    @override_settings(**PROVIDERS)
    @mock.patch('apps.lead.messaging.requests.post', return_value=reply())
    def test_saved_values_are_what_messages_use(self, post):
        self.put({
            'sms': {'endpoint': 'https://sms.saved/send', 'api_key': 'saved-sms-key-1', 'ncell_sender_id': 'SKILL_NCELL'},
            'whatsapp': {'endpoint': 'https://wa.saved/send', 'api_key': 'saved-wa-key-1', 'delay_ms': 800},
        })
        messaging.send_sms('9800000001', 'Hi')
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://sms.saved/send')
        self.assertEqual(kwargs['headers']['X-API-KEY'], 'saved-sms-key-1')
        self.assertEqual(kwargs['json']['sender_id'], {'NT': 'NT_ID', 'Ncell': 'SKILL_NCELL'})
        messaging.send_whatsapp('+9779800000001', 'Hi')
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://wa.saved/send')
        self.assertEqual(kwargs['headers']['X-API-KEY'], 'saved-wa-key-1')
        self.assertEqual(kwargs['json']['delay'], 800)

    def test_saving_sets_a_channel_up(self):
        self.assertFalse(messaging.ready(messaging.WHATSAPP))
        self.put({'whatsapp': {'endpoint': 'https://wa.saved/send'}})
        self.assertFalse(messaging.ready(messaging.WHATSAPP))
        self.put({'whatsapp': {'api_key': 'saved-wa-key-1'}})
        self.assertTrue(messaging.ready(messaging.WHATSAPP))
        self.assertTrue(messaging.channels_info(self.admin)[messaging.WHATSAPP]['ready'])

    def test_a_key_that_cant_be_read_counts_as_missing(self):
        MessagingSettings.objects.create(
            sms_endpoint='https://sms.saved/send', sms_api_key_encrypted='not-a-fernet-token',
        )
        res = self.client.get(URL)
        self.assertEqual(res.data['sms']['api_key'], {'saved': False, 'set': False, 'source': 'none'})
        self.assertFalse(res.data['sms']['ready'])


@override_settings(**NO_PROVIDERS)
class MessagingTestButtonTests(Base):
    def test_needs_an_endpoint_and_key(self):
        res = self.client.post(TEST_URL, {'channel': 'sms', 'to': '9800000001'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch('apps.lead.messaging.requests.post', return_value=reply(data=SMS_SENT))
    def test_sends_with_the_form_without_saving_it(self, post):
        res = self.client.post(TEST_URL, {
            'channel': 'sms', 'to': '+977 980-0000001',
            'sms': {'endpoint': 'https://sms.form/send', 'api_key': 'form-key', 'nt_sender_id': 'FORM_NT'},
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertTrue(res.data['ok'])
        self.assertEqual(res.data['provider_id'], 'sbat_1')
        self.assertEqual(res.data['parts'], 1)
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://sms.form/send')
        self.assertEqual(kwargs['headers']['X-API-KEY'], 'form-key')
        self.assertEqual(kwargs['json']['to'], ['9800000001'])
        self.assertEqual(kwargs['json']['sender_id']['NT'], 'FORM_NT')
        self.assertIn('test message', kwargs['json']['text'])
        self.assertFalse(MessagingSettings.objects.exists())

    @override_settings(**PROVIDERS)
    @mock.patch('apps.lead.messaging.requests.post', return_value=reply(401, {'message': 'Invalid API key'}))
    def test_a_refusal_is_shown(self, post):
        res = self.client.post(
            TEST_URL, {'channel': 'whatsapp', 'to': '9800000001', 'text': 'Hello'}, format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertFalse(res.data['ok'])
        self.assertIn('Invalid API key', res.data['error'])
        self.assertEqual(post.call_args[1]['json'], {'to': '+9779800000001', 'text': 'Hello', 'delay': 1500})

    @override_settings(**PROVIDERS)
    def test_a_bad_number_is_refused(self):
        res = self.client.post(TEST_URL, {'channel': 'sms', 'to': '01-4412345'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('to', res.data)
