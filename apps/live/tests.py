"""Live updates: what is announced to open browsers, and the live connection."""
from datetime import date
from types import SimpleNamespace
from unittest import mock

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.db import transaction
from django.test import SimpleTestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.lead.models import Enrollment, Payment
from apps.lead.test_flow_leads import FlowTestCase
from apps.live import consumers, events
from apps.live.consumers import LiveConsumer, sign_in
from apps.workspace.models import Workspace


class AnnounceTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.b2c = Workspace.objects.get(slug='b2c')
        self.sent = []
        patcher = mock.patch.object(
            events, '_group_send', side_effect=lambda group, kind, data: self.sent.append((group, kind, data)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sign_in_as(self, user):
        self.client.cookies['access_token'] = str(AccessToken.for_user(user))

    def _changes(self):
        return [(group, data) for group, kind, data in self.sent if kind == 'live.changes']

    def test_assigning_a_counselor_is_live_for_the_workspace_and_the_counselor(self):
        lead = self._lead(self.ktm, full_name='Hari Gurung')
        mina = self._user('Counselor', name='Mina')
        self.sent.clear()
        self._sign_in_as(self.admin)
        # Outside tests a request saves without a transaction around it, so
        # what it saves is committed (and collected) while it runs.
        with mock.patch.object(events.transaction, 'on_commit', side_effect=lambda f, *a, **k: f()):
            response = self.client.patch(
                f'/api/leads/{lead.pk}/', {'assigned_counselor': mina.pk}, format='json',
                HTTP_X_LIVE_TAB='tab-1', HTTP_X_WORKSPACE='b2c',
            )
        self.assertEqual(response.status_code, 200, response.content)

        changes = self._changes()
        self.assertEqual(len(changes), 1)  # One message for the whole request.
        group, data = changes[0]
        self.assertEqual(group, f'live.ws.{self.b2c.id}')
        self.assertEqual(data['by'], {'id': self.admin.pk, 'name': 'Admin'})
        self.assertEqual(data['tab'], 'tab-1')
        self.assertIn({'kind': 'lead', 'id': lead.pk, 'lead': lead.pk, 'action': 'updated'}, data['items'])

        notes = [(group, data) for group, kind, data in self.sent if kind == 'live.notify']
        self.assertEqual(len(notes), 1)
        group, data = notes[0]
        self.assertEqual(group, f'live.user.{mina.pk}.ws.{self.b2c.id}')
        self.assertEqual(data['title'], 'New Lead Assigned')
        self.assertEqual(data['link'], f'/leads/{lead.pk}')

    def test_a_change_that_is_rolled_back_is_not_announced(self):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    self._lead(self.ktm)
                    raise RuntimeError
            except RuntimeError:
                pass
        self.assertEqual(self._changes(), [])

    def test_a_change_outside_a_request_is_announced_at_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            lead = self._lead(self.ktm)
        group, data = self._changes()[0]
        self.assertEqual(group, f'live.ws.{self.b2c.id}')
        self.assertIsNone(data['by'])
        self.assertEqual(data['items'], [{'kind': 'lead', 'id': lead.pk, 'lead': lead.pk, 'action': 'created'}])

    def test_a_payment_names_its_lead(self):
        lead = self._lead(self.ktm)
        enrollment = Enrollment.objects.create(
            lead=lead, course=self.python, enrollment_date=date.today(), listed_fee=30000,
            agreed_amount=30000, branch=self.ktm,
        )
        self.sent.clear()
        with self.captureOnCommitCallbacks(execute=True):
            payment = Payment.objects.create(
                enrollment=enrollment, amount=5000, payment_date=date.today(), branch=self.ktm,
            )
        group, data = self._changes()[-1]
        self.assertEqual(group, f'live.ws.{self.b2c.id}')
        self.assertIn({'kind': 'money', 'id': payment.pk, 'lead': lead.pk, 'action': 'created'}, data['items'])

    def test_many_changes_are_sent_as_kinds(self):
        token = events.start_batch(None)
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(events.MAX_ITEMS + 1):
                self._lead(self.ktm)
        events.flush_batch(token)
        group, data = self._changes()[-1]
        self.assertEqual(data['items'], [])
        self.assertEqual(data['kinds'], ['lead'])

    def test_a_bad_tab_name_is_dropped(self):
        token = events.start_batch('<script>')
        with self.captureOnCommitCallbacks(execute=True):
            self._lead(self.ktm)
        events.flush_batch(token)
        self.assertIsNone(self._changes()[-1][1]['tab'])


class SignInTests(FlowTestCase):
    def test_the_cookie_signs_in_to_a_workspace_the_user_may_open(self):
        mina = self._user('Counselor', name='Mina')
        token = str(AccessToken.for_user(mina))
        b2c = Workspace.objects.get(slug='b2c')
        user, expires, workspace_id = sign_in(token, 'b2c')
        self.assertEqual((user.pk, workspace_id), (mina.pk, b2c.id))
        self.assertGreater(expires, 0)
        # Not one of theirs: signed in, but no workspace.
        Workspace.objects.create(slug='closed', name='Closed')
        self.assertIsNone(sign_in(token, 'closed')[2])
        self.assertIsNone(sign_in('not-a-token', 'b2c'))

    def test_an_inactive_user_cannot_connect(self):
        mina = self._user('Counselor', name='Mina', is_active=False)
        self.assertIsNone(sign_in(str(AccessToken.for_user(mina)), 'b2c'))


def _person(pk, name):
    return SimpleNamespace(pk=pk, name=name, email=f'{pk}@live.test', is_active=True)


class ConnectionTests(SimpleTestCase):
    """The live connection, with the sign in replaced (no database here)."""

    def setUp(self):
        consumers._presence.clear()
        self.expires = 4102444800
        self.people = {'asha': _person(1, 'Asha'), 'ram': _person(2, 'Ram')}
        patcher = mock.patch.object(consumers, 'sign_in', side_effect=self._sign_in)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sign_in(self, raw, slug):
        user = self.people.get(raw)
        if user is None:
            return None
        return (user, self.expires, 5 if slug == 'b2c' else None)

    def _open(self, who, slug='b2c'):
        headers = [(b'cookie', f'access_token={who}'.encode())] if who else []
        return WebsocketCommunicator(LiveConsumer.as_asgi(), f'/ws/live/?ws={slug}', headers=headers)

    async def test_signed_out_and_wrong_workspace_are_closed(self):
        connected, code = await self._open(None).connect()
        self.assertEqual((connected, code), (False, consumers.CLOSE_SIGNED_OUT))
        connected, code = await self._open('asha', slug='other').connect()
        self.assertEqual((connected, code), (False, consumers.CLOSE_NO_WORKSPACE))

    async def test_others_see_who_has_a_lead_open_and_changes_arrive(self):
        asha, ram = self._open('asha'), self._open('ram')
        self.assertTrue((await asha.connect())[0])
        self.assertEqual(await asha.receive_json_from(), {'t': 'hello', 'me': 1})
        self.assertEqual(await asha.receive_json_from(), {'t': 'presence', 'people': []})
        self.assertTrue((await ram.connect())[0])
        await ram.receive_json_from()
        await ram.receive_json_from()

        await asha.send_json_to({'t': 'presence', 'lead': 42, 'state': 'editing'})
        expected = {'t': 'presence', 'people': [{'lead': 42, 'user': 1, 'name': 'Asha', 'state': 'editing'}]}
        self.assertEqual(await ram.receive_json_from(), expected)
        self.assertEqual(await asha.receive_json_from(), expected)

        # The same again changes nothing; nothing more is sent.
        await asha.send_json_to({'t': 'presence', 'lead': 42, 'state': 'editing'})
        await asha.send_json_to({'t': 'ping'})
        self.assertEqual(await asha.receive_json_from(), {'t': 'pong'})

        # A change saved elsewhere reaches both.
        from channels.layers import get_channel_layer

        await get_channel_layer().group_send(
            events.workspace_group(5), {'type': 'live.changes', 'data': {'t': 'changes', 'items': []}},
        )
        self.assertEqual(await ram.receive_json_from(), {'t': 'changes', 'items': []})

        # Asha leaves: Ram sees the lead is free.
        await asha.disconnect()
        self.assertEqual(await ram.receive_json_from(), {'t': 'presence', 'people': []})
        await ram.disconnect()

    async def test_a_signed_in_time_that_ran_out_closes_the_connection(self):
        self.expires = 1
        conn = self._open('asha')
        self.assertTrue((await conn.connect())[0])
        await conn.receive_json_from()
        await conn.receive_json_from()
        await conn.send_json_to({'t': 'ping'})
        self.assertEqual(await conn.receive_output(), {'type': 'websocket.close', 'code': consumers.CLOSE_SIGNED_OUT})

    async def test_a_connection_that_fails_still_leaves_the_lead(self):
        asha, ram = self._open('asha'), self._open('ram')
        for conn in (asha, ram):
            self.assertTrue((await conn.connect())[0])
            await conn.receive_json_from()
            await conn.receive_json_from()
        await asha.send_json_to({'t': 'presence', 'lead': 7, 'state': 'viewing'})
        await asha.receive_json_from()
        await ram.receive_json_from()
        with mock.patch.object(LiveConsumer, 'receive_json', side_effect=RuntimeError('broken')):
            await asha.send_json_to({'t': 'ping'})
            # Asha's connection ends with the error.
            with self.assertRaises(RuntimeError):
                await asha.receive_output(timeout=3)
        self.assertEqual(await ram.receive_json_from(timeout=3), {'t': 'presence', 'people': []})
        await ram.disconnect()
