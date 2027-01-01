"""The Calls page: the summary, the CSV export and the branch wall (GET /api/calls/...)."""
import csv
import io
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, APITestCase

from apps.branch.models import Branch
from apps.callminutes.utils import format_hours
from apps.global_config.testing import give_rights, give_view_rights
from apps.lead.call_export import BOM, HEADERS, Lines, plain
from apps.lead.followup_time import NEPAL
from apps.lead.models import Lead, LeadCall, VoiceNote
from apps.workspace.models import Workspace

User = get_user_model()


def nepal(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=NEPAL)


class CallsCase(APITestCase):
    """An admin, two counselors and a lead; `call()` adds a call."""

    def setUp(self):
        self.admin = User.objects.create_user(
            email='admin@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.shikhar = User.objects.create_user(email='shikhar@test.com', name='Shikhar', password='pass')
        self.sita = User.objects.create_user(email='sita@test.com', name='Sita', password='pass')
        self.lead = Lead.objects.create(full_name='Ram Bahadur', phone='9811111111')
        self.client.force_authenticate(self.admin)

    def call(self, when, seconds=60, by=None, direction='outbound', lead=None, **fields):
        by = by if by is not None or 'created_by' in fields else self.shikhar
        fields.setdefault('created_by', by)
        fields.setdefault('caller', by.name if by else 'Someone')
        fields.setdefault('phone_number', '9811111111')
        return LeadCall.objects.create(
            lead=lead or self.lead, call_timestamp=when, direction=direction,
            duration_seconds=seconds, **fields,
        )

    def export(self, params=None):
        """The export's status, headers and rows (the header row first)."""
        response = self.client.get('/api/calls/export/', params or {})
        text = b''.join(response.streaming_content).decode('utf-8')
        return response, list(csv.reader(io.StringIO(text.removeprefix(BOM))))


class CallsSummaryTests(CallsCase):
    def setUp(self):
        super().setUp()
        self.call(nepal(2026, 10, 27, 10), seconds=300)
        self.call(nepal(2026, 10, 27, 15), seconds=0)
        self.call(nepal(2026, 10, 28, 9), seconds=90, by=self.sita, direction='inbound')
        self.call(nepal(2026, 10, 28, 11), seconds=45, direction='whatsapp')

    def test_totals_average_and_connect_rate(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['total_calls'], 4)
        self.assertEqual((data['outbound'], data['inbound'], data['whatsapp']), (2, 1, 1))
        self.assertEqual(data['total_seconds'], 435)
        self.assertEqual(data['total_formatted'], '00:07:15')
        self.assertEqual(data['avg_seconds'], 109)  # 435 / 4 = 108.75
        # Three of the four lasted more than 0 seconds.
        self.assertEqual(data['connected_calls'], 3)
        self.assertEqual(data['connect_rate'], 0.75)
        self.assertEqual(data['leads'], 1)

    def test_calls_per_day_oldest_first(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['by_day'], [
            {'date': '2026-10-27', 'calls': 2, 'seconds': 300},
            {'date': '2026-10-28', 'calls': 2, 'seconds': 135},
        ])

    def test_days_are_nepal_days(self):
        LeadCall.objects.all().delete()
        # 23:00 in Nepal on the 27th is 17:15 UTC that day; 00:00 UTC on the 28th is 05:45 in Nepal.
        self.call(nepal(2026, 10, 27, 23))
        self.call(datetime(2026, 10, 28, 0, 0, tzinfo=dt_timezone.utc))
        # 20:00 UTC on the 28th is already 01:45 on the 29th in Nepal.
        self.call(datetime(2026, 10, 28, 20, 0, tzinfo=dt_timezone.utc))
        days = {row['date']: row['calls'] for row in self.client.get('/api/calls/summary/').data['by_day']}
        self.assertEqual(days, {'2026-10-27': 1, '2026-10-28': 1, '2026-10-29': 1})
        # The date filters cut at the same Nepal midnights.
        one_day = {'date_from': '2026-10-28', 'date_to': '2026-10-28'}
        self.assertEqual(self.client.get('/api/calls/summary/', one_day).data['total_calls'], 1)
        self.assertEqual(self.client.get('/api/calls/', one_day).data['count'], 1)

    def test_a_day_runs_to_its_last_second(self):
        LeadCall.objects.all().delete()
        last = self.call(datetime(2026, 10, 28, 23, 59, 59, tzinfo=NEPAL))
        self.call(datetime(2026, 10, 29, 0, 0, 0, tzinfo=NEPAL))
        rows = self.client.get('/api/calls/', {'date_to': '2026-10-28'}).data['results']
        self.assertEqual([r['id'] for r in rows], [last.id])

    def test_top_callers_by_number_of_calls(self):
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual(data['by_user'], [
            {'user_id': self.shikhar.id, 'name': 'Shikhar', 'calls': 3, 'seconds': 345},
            {'user_id': self.sita.id, 'name': 'Sita', 'calls': 1, 'seconds': 90},
        ])

    def test_a_call_logged_by_nobody_is_unknown(self):
        self.call(nepal(2026, 10, 29), seconds=10, created_by=None)
        by_user = self.client.get('/api/calls/summary/').data['by_user']
        self.assertEqual(by_user[-1], {'user_id': None, 'name': 'Unknown', 'calls': 1, 'seconds': 10})

    def test_only_the_top_ten_callers(self):
        for n in range(11):
            user = User.objects.create_user(email=f'u{n}@test.com', name=f'User {n}', password='pass')
            self.call(nepal(2026, 10, 29), by=user)
        by_user = self.client.get('/api/calls/summary/').data['by_user']
        self.assertEqual(len(by_user), 10)
        self.assertEqual(by_user[0]['name'], 'Shikhar')

    def test_follows_the_lists_filters_and_search(self):
        inbound = self.client.get('/api/calls/summary/', {'direction': 'inbound'}).data
        self.assertEqual((inbound['total_calls'], inbound['total_seconds']), (1, 90))
        self.assertEqual([row['name'] for row in inbound['by_user']], ['Sita'])
        by_sita = self.client.get('/api/calls/summary/', {'created_by': self.sita.id}).data
        self.assertEqual(by_sita['total_calls'], 1)
        for params in ({}, {'direction': 'outbound'}, {'search': 'Ram'}, {'date_from': '2026-10-28'}):
            self.assertEqual(
                self.client.get('/api/calls/summary/', params).data['total_calls'],
                self.client.get('/api/calls/', params).data['count'], params,
            )

    def test_no_calls_is_all_zeros(self):
        data = self.client.get('/api/calls/summary/', {'search': 'nobody at all'}).data
        self.assertEqual(data, {
            'total_calls': 0, 'inbound': 0, 'outbound': 0, 'whatsapp': 0, 'total_seconds': 0,
            'connected_calls': 0, 'leads': 0, 'total_formatted': '00:00:00', 'avg_seconds': 0,
            'connect_rate': 0, 'by_day': [], 'by_user': [],
        })

    def test_the_same_queries_however_many_calls(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.client.get('/api/calls/summary/')
            return len(seen)

        before = queries()
        for n in range(30):
            self.call(nepal(2026, 11, 1 + n % 20), by=self.sita if n % 2 else self.shikhar)
        self.assertEqual(queries(), before)

    def test_hours_format(self):
        self.assertEqual(format_hours(30210), '08:23:30')
        self.assertEqual(format_hours(0), '00:00:00')
        self.assertEqual(format_hours(360000), '100:00:00')
        self.assertEqual(format_hours(None), '00:00:00')


class CallsListTests(CallsCase):
    def test_rows_carry_the_formatted_duration_and_the_callers_name(self):
        # The Log call form saves the user's id as the caller.
        self.call(nepal(2026, 10, 28), seconds=259, caller=str(self.shikhar.id))
        self.call(nepal(2026, 10, 27), seconds=5, caller='Front desk')
        rows = self.client.get('/api/calls/').data['results']
        self.assertEqual([r['duration_formatted'] for r in rows], ['04:19', '00:05'])
        self.assertEqual([r['caller_name'] for r in rows], ['Shikhar', 'Front desk'])

    def test_search_finds_a_caller_by_name(self):
        # Saved the way the Log call form saves it: the caller is the user's id.
        by_sita = self.call(nepal(2026, 10, 28), by=self.sita, caller=str(self.sita.id))
        self.call(nepal(2026, 10, 27), caller=str(self.shikhar.id))
        rows = self.client.get('/api/calls/', {'search': 'sita'}).data['results']
        self.assertEqual([r['id'] for r in rows], [by_sita.id])
        self.assertEqual(self.client.get('/api/calls/summary/', {'search': 'sita'}).data['total_calls'], 1)

    def test_sorts_by_time_and_by_duration(self):
        short = self.call(nepal(2026, 10, 28), seconds=5)
        long = self.call(nepal(2026, 10, 27), seconds=500)

        def ids(ordering):
            return [r['id'] for r in self.client.get('/api/calls/', {'ordering': ordering}).data['results']]

        self.assertEqual(ids('-call_timestamp'), [short.id, long.id])
        self.assertEqual(ids('call_timestamp'), [long.id, short.id])
        self.assertEqual(ids('-duration_seconds'), [long.id, short.id])
        self.assertEqual(ids('duration_seconds'), [short.id, long.id])

    def test_the_same_queries_however_many_calls(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.client.get('/api/calls/', {'page_size': 100})
            return len(seen)

        self.call(nepal(2026, 10, 28))
        before = queries()
        for n in range(30):
            lead = Lead.objects.create(full_name=f'Lead {n}', phone=f'98000000{n:02d}')
            self.call(nepal(2026, 10, 28, 1 + n % 20), lead=lead, by=self.sita if n % 2 else self.shikhar)
        self.assertEqual(queries(), before)


class CallsExportTests(CallsCase):
    def setUp(self):
        super().setUp()
        self.newer = self.call(
            nepal(2026, 10, 28, 23, 15), seconds=259, outcome='Interested', notes='Will visit on Sunday',
            caller=str(self.shikhar.id), recording_url='https://example.com/rec.mp3',
        )
        self.older = self.call(nepal(2026, 10, 27, 9), seconds=0, by=self.sita, direction='inbound')

    def test_is_a_csv_download_named_by_the_day(self):
        response, _ = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        today = timezone.now().astimezone(NEPAL).strftime('%Y-%m-%d')
        self.assertEqual(response['Content-Disposition'], f'attachment; filename="calls-{today}.csv"')

    def test_starts_with_the_byte_order_mark_for_excel(self):
        response = self.client.get('/api/calls/export/')
        self.assertTrue(b''.join(response.streaming_content).startswith(b'\xef\xbb\xbf'))

    def test_header_row_and_columns(self):
        _, rows = self.export()
        self.assertEqual(rows[0], HEADERS)
        self.assertEqual(rows[0], [
            'Date & time (NPT)', 'Direction', 'Lead', 'Reference', 'Phone', 'Caller', 'Logged by',
            'Duration (MM:SS)', 'Seconds', 'Outcome', 'Notes', 'Recording',
        ])
        self.assertEqual(rows[1], [
            '2026-10-28 23:15:00', 'Outbound', 'Ram Bahadur', self.lead.reference_number, '9811111111',
            'Shikhar', 'Shikhar', '04:19', '259', 'Interested', 'Will visit on Sunday',
            'https://example.com/rec.mp3',
        ])
        self.assertEqual(rows[2][:2] + rows[2][5:10], ['2026-10-27 09:00:00', 'Inbound', 'Sita', 'Sita', '00:00', '0', ''])

    def test_every_matching_call_not_one_page(self):
        for n in range(120):
            self.call(nepal(2026, 10, 1) + timedelta(minutes=n))
        _, rows = self.export()
        self.assertEqual(len(rows) - 1, 122)
        self.assertEqual(len(rows) - 1, self.client.get('/api/calls/summary/').data['total_calls'])

    def test_respects_the_filters_search_and_order(self):
        _, rows = self.export({'direction': 'inbound'})
        self.assertEqual([r[1] for r in rows[1:]], ['Inbound'])
        _, rows = self.export({'created_by': self.shikhar.id})
        self.assertEqual([r[6] for r in rows[1:]], ['Shikhar'])
        _, rows = self.export({'date_from': '2026-10-28', 'date_to': '2026-10-28'})
        self.assertEqual([r[0] for r in rows[1:]], ['2026-10-28 23:15:00'])
        _, rows = self.export({'search': 'Sunday'})
        self.assertEqual(len(rows) - 1, 1)
        _, rows = self.export({'ordering': 'call_timestamp'})
        self.assertEqual([r[0] for r in rows[1:]], ['2026-10-27 09:00:00', '2026-10-28 23:15:00'])

    def test_no_calls_is_just_the_header(self):
        _, rows = self.export({'search': 'nobody at all'})
        self.assertEqual(rows, [HEADERS])

    def test_a_formula_is_written_as_text(self):
        self.call(nepal(2026, 10, 29), notes='=HYPERLINK("http://evil.example","Click")', outcome='+1 later')
        self.call(nepal(2026, 10, 29, 13), notes='@SUM(A1)', phone_number='-977', caller='\tcmd')
        _, rows = self.export({'date_from': '2026-10-29'})
        by_notes = {r[10]: r for r in rows[1:]}
        self.assertIn('\'=HYPERLINK("http://evil.example","Click")', by_notes)
        self.assertEqual(by_notes['\'=HYPERLINK("http://evil.example","Click")'][9], "'+1 later")
        risky = by_notes["'@SUM(A1)"]
        self.assertEqual((risky[4], risky[5]), ("'-977", "'\tcmd"))
        for cells in rows[1:]:
            for cell in cells:
                self.assertFalse(cell.startswith(('=', '+', '-', '@', '\t', '\r')), cell)

    def test_plain_leaves_ordinary_text_alone(self):
        self.assertEqual(plain('Call back at 5-6 pm'), 'Call back at 5-6 pm')
        self.assertEqual(plain(None), '')
        self.assertEqual(plain('=1+1'), "'=1+1")

    def test_nepali_names_and_commas_survive(self):
        lead = Lead.objects.create(full_name='सीता कुमारी', phone='9822222222')
        self.call(nepal(2026, 10, 29), lead=lead, notes='Said "call later", busy\nSecond line')
        _, rows = self.export({'date_from': '2026-10-29'})
        self.assertEqual(rows[1][2], 'सीता कुमारी')
        self.assertEqual(rows[1][10], 'Said "call later", busy\nSecond line')

    def test_an_uploaded_recording_gives_its_address(self):
        VoiceNote.objects.create(
            lead=self.lead, call=self.older, file_key='calls/x.webm', content_type='audio/webm',
            size_bytes=10, duration_seconds=3, created_by=self.sita,
        )
        _, rows = self.export({'direction': 'inbound'})
        self.assertEqual(
            rows[1][11], f'http://testserver/api/leads/{self.lead.id}/calls/{self.older.id}/recording/',
        )

    def test_one_query_for_the_rows_however_many(self):
        def queries():
            with CaptureQueriesContext(connection) as seen:
                self.export()
            return len(seen)

        before = queries()
        for n in range(40):
            lead = Lead.objects.create(full_name=f'Lead {n}', phone=f'98000001{n:02d}')
            self.call(nepal(2026, 10, 1, 1 + n % 20), lead=lead, by=self.sita if n % 2 else self.shikhar)
        self.assertEqual(queries(), before)

    def test_needs_the_right_to_see_calls(self):
        self.client.force_authenticate(self.sita)
        self.assertEqual(self.client.get('/api/calls/export/').status_code, 403)
        self.assertEqual(self.client.get('/api/calls/summary/').status_code, 403)
        give_rights(self.sita, 'lead.view_leadcall')
        self.client.force_authenticate(User.objects.get(pk=self.sita.pk))
        self.assertEqual(self.export()[0].status_code, 200)

    def test_a_dropped_download_closes_its_cursor(self):
        # A download that ends before any line is read must not leave its cursor open.
        calls = LeadCall.objects.select_related('lead', 'created_by', 'recording')
        lines = Lines(calls, APIRequestFactory().get('/api/calls/export/'))
        lines.close()
        self.assertEqual(list(lines.rows), [])
        self.assertEqual(self.client.get('/api/calls/').data['count'], 2)

    def test_keeps_to_the_open_workspace_while_streaming(self):
        """The file is written after the view returns, when no workspace is set any more."""
        other = Workspace.objects.create(name='Master class', slug='master-class-test')
        elsewhere = Lead.objects.create(full_name='Other Workspace Lead', phone='9833333333')
        Lead._base_manager.filter(pk=elsewhere.pk).update(workspace=other)
        LeadCall.objects.create(
            lead=elsewhere, call_timestamp=nepal(2026, 10, 29), caller='X', phone_number='9833333333',
        )
        _, rows = self.export()
        self.assertEqual({r[2] for r in rows[1:]}, {'Ram Bahadur'})
        self.assertEqual(len(rows) - 1, self.client.get('/api/calls/').data['count'])


class CallsBranchTests(CallsCase):
    """A branch user sees their branch's calls only, in the list, the summary and the export."""

    def setUp(self):
        super().setUp()
        self.biratnagar = Branch.objects.create(name='Biratnagar', code='BRT')
        self.dharan = Branch.objects.create(name='Dharan', code='DHR')
        self.dharan_user = User.objects.create_user(
            email='dharan@test.com', name='Dharan Counselor', password='pass', branch=self.dharan,
        )
        give_view_rights(self.dharan_user)
        self.dharan_user = User.objects.get(pk=self.dharan_user.pk)
        self.theirs = self.call(
            nepal(2026, 10, 28), seconds=100, branch=self.biratnagar, phone_number='9800000001',
            notes='Biratnagar secret',
        )
        self.ours = self.call(
            nepal(2026, 10, 27), seconds=40, branch=self.dharan, by=self.dharan_user, phone_number='9800000002',
        )
        self.unfiled = self.call(nepal(2026, 10, 26), seconds=7, phone_number='9800000003')

    def test_list_shows_only_the_users_branch(self):
        self.client.force_authenticate(self.dharan_user)
        rows = self.client.get('/api/calls/').data['results']
        self.assertEqual([r['id'] for r in rows], [self.ours.id])

    def test_one_call_of_another_branch_is_not_found(self):
        self.client.force_authenticate(self.dharan_user)
        self.assertEqual(self.client.get(f'/api/calls/{self.theirs.id}/').status_code, 404)
        self.assertEqual(self.client.get(f'/api/calls/{self.ours.id}/').status_code, 200)

    def test_summary_counts_only_the_users_branch(self):
        self.client.force_authenticate(self.dharan_user)
        data = self.client.get('/api/calls/summary/').data
        self.assertEqual((data['total_calls'], data['total_seconds']), (1, 40))
        self.assertEqual(data['by_day'], [{'date': '2026-10-27', 'calls': 1, 'seconds': 40}])
        self.assertEqual([row['name'] for row in data['by_user']], ['Dharan Counselor'])

    def test_export_holds_only_the_users_branch(self):
        self.client.force_authenticate(self.dharan_user)
        response, rows = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r[4] for r in rows[1:]], ['9800000002'])
        self.assertNotIn('Biratnagar secret', str(rows))

    def test_asking_for_another_branch_changes_nothing(self):
        self.client.force_authenticate(self.dharan_user)
        params = {'branch_id': self.biratnagar.id}
        self.assertEqual([r['id'] for r in self.client.get('/api/calls/', params).data['results']], [self.ours.id])
        self.assertEqual(self.client.get('/api/calls/summary/', params).data['total_calls'], 1)
        self.assertEqual([r[4] for r in self.export(params)[1][1:]], ['9800000002'])
        # Nor does a search or a filter reach over the wall.
        self.assertEqual(self.client.get('/api/calls/', {'search': 'secret'}).data['count'], 0)
        self.assertEqual(self.client.get('/api/calls/', {'created_by': self.shikhar.id}).data['count'], 0)

    def test_the_admin_sees_every_branch_and_can_pick_one(self):
        self.assertEqual(self.client.get('/api/calls/').data['count'], 3)
        self.assertEqual(self.client.get('/api/calls/summary/').data['total_calls'], 3)
        self.assertEqual(len(self.export()[1]) - 1, 3)
        params = {'branch_id': self.biratnagar.id}
        self.assertEqual([r['id'] for r in self.client.get('/api/calls/', params).data['results']], [self.theirs.id])
        self.assertEqual(self.client.get('/api/calls/summary/', params).data['total_seconds'], 100)
        self.assertEqual([r[4] for r in self.export(params)[1][1:]], ['9800000001'])

    def test_branch_pick_list(self):
        Branch.objects.create(name='Closed', code='CLS', is_active=False)
        self.assertEqual(self.client.get('/api/calls/branches/').data, [
            {'id': self.biratnagar.id, 'name': 'Biratnagar'}, {'id': self.dharan.id, 'name': 'Dharan'},
        ])
        self.client.force_authenticate(self.dharan_user)
        self.assertEqual(self.client.get('/api/calls/branches/').data, [])

    def test_a_logged_call_takes_its_branch(self):
        from apps.callminutes.services import add_minutes

        give_rights(self.dharan_user, 'lead.add_leadcall')
        user = User.objects.get(pk=self.dharan_user.pk)
        add_minutes(user.id, 10, created_by=self.admin)
        self.lead.assigned_counselor = user
        self.lead.save(update_fields=['assigned_counselor'])
        self.client.force_authenticate(user)
        response = self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': nepal(2026, 10, 29).isoformat(), 'caller': str(user.id), 'duration_input': '4:19',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        call = LeadCall.objects.get(pk=response.data['id'])
        self.assertEqual((call.branch, call.duration_seconds), (self.dharan, 259))
        self.assertIn(call.id, [r['id'] for r in self.client.get('/api/calls/').data['results']])

    def test_known_gap_a_user_with_no_branch_is_not_walled(self):
        """Kept as it was on purpose; the pull request describes the risk and the fix."""
        nobody = User.objects.create_user(email='nobranch@test.com', name='No Branch', password='pass')
        give_view_rights(nobody)
        self.client.force_authenticate(User.objects.get(pk=nobody.pk))
        self.assertEqual(self.client.get('/api/calls/').data['count'], 3)
