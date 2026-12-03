"""A logged call's recording: uploaded, played, replaced and removed like a voice note."""
import shutil
import tempfile
from unittest import mock

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.lead.models import LeadCall, VoiceNote
from apps.lead.tasks import delete_voice_note_file_task
from apps.lead.test_flow_leads import FlowTestCase


class CallRecordingTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        local = override_settings(MEDIA_ROOT=media, R2_BUCKET_NAME='', R2_ACCESS_KEY_ID='')
        local.enable()
        self.addCleanup(local.disable)
        run_now = mock.patch.object(
            delete_voice_note_file_task, 'delay',
            side_effect=lambda key: delete_voice_note_file_task.apply(args=[key]),
        )
        run_now.start()
        self.addCleanup(run_now.stop)

        self.me = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.me)
        response = self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': self.lead.phone,
            'outcome': 'Interested',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.call = LeadCall.objects.get(pk=response.data['id'])
        self.url = f'/api/leads/{self.lead.id}/calls/{self.call.id}/recording/'

    def _upload(self, expect=201, name='call.m4a', content_type='audio/x-m4a', body=b'call-audio', **extra):
        response = self.client.post(self.url, {
            'file': SimpleUploadedFile(name, body, content_type=content_type), **extra,
        }, format='multipart')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def test_upload_and_play(self):
        data = self._upload(duration_seconds=125)
        self.assertEqual(data['id'], self.call.id)
        self.assertEqual(
            (data['recording']['content_type'], data['recording']['size_bytes'],
             data['recording']['duration_seconds']),
            ('audio/x-m4a', 10, 125),
        )
        audio = self.client.get(self.url)
        self.assertEqual(audio.status_code, 200)
        self.assertEqual((audio['Content-Type'], audio.content), ('audio/x-m4a', b'call-audio'))
        listed = self.client.get(f'/api/leads/{self.lead.id}/calls/').data['results']
        self.assertEqual(listed[0]['recording']['id'], data['recording']['id'])

    def test_a_recording_sent_without_its_length_has_none(self):
        self.assertEqual(self._upload()['recording']['duration_seconds'], 0)

    def test_a_file_with_no_type_is_known_by_its_name(self):
        data = self._upload(name='Call 9800.mp3', content_type='application/octet-stream')
        self.assertEqual(data['recording']['content_type'], 'audio/mpeg')

    def test_only_sound_files_up_to_25_mb(self):
        refused = self._upload(expect=400, name='notes.pdf', content_type='application/pdf')
        self.assertIn('Only a sound recording', str(refused['file'][0]))
        refused = self._upload(expect=400, name='call.amr', content_type='audio/amr')
        self.assertIn('Only a sound recording', str(refused['file'][0]))
        with mock.patch('apps.lead.voice_notes.CALL_MAX_BYTES', 5):
            refused = self._upload(expect=400)
        self.assertEqual(str(refused['file'][0]), 'The recording is too large (25 MB at most).')
        self.assertFalse(VoiceNote.objects.exists())

    def test_a_new_upload_replaces_the_old_file(self):
        self._upload(body=b'first')
        old_key = VoiceNote.objects.get().file_key
        with self.captureOnCommitCallbacks(execute=True):
            self._upload(body=b'second take')
        self.assertEqual(VoiceNote.objects.count(), 1)
        self.assertFalse(default_storage.exists(old_key))
        self.assertEqual(self.client.get(self.url).content, b'second take')

    def test_it_stays_out_of_the_voice_notes_and_shows_on_the_call_in_the_history(self):
        self._upload()
        self._as(self.admin)
        self.assertEqual(self.client.get(f'/api/leads/{self.lead.id}/voice-notes/').data['results'], [])
        items = self.client.get(f'/api/leads/{self.lead.id}/timeline/').data['results']
        self.assertEqual([i['kind'] for i in items if i['kind'] in ('call', 'voice_note')], ['call'])
        call_item = next(i for i in items if i['kind'] == 'call')
        self.assertEqual(call_item['call_recording'], self.call.id)

    def test_only_the_uploader_or_an_admin_removes_it(self):
        self._upload()
        key = VoiceNote.objects.get().file_key
        self._as(self._user('Counselor', name='Sita'))
        self.assertEqual(self.client.delete(self.url).status_code, 403)
        self._as(self.me)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(VoiceNote.objects.exists())
        self.assertFalse(default_storage.exists(key))
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_a_counselor_of_another_branch_hears_it(self):
        self._upload()
        self._as(self._user('Counselor', branch='pkr'))
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_uploading_needs_the_right_to_log_calls(self):
        self._as(self._user(name='No rights'))
        self._upload(expect=403)
