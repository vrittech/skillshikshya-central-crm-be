"""Ledger: enquiries from the old Google Sheet, and how they move to Responded or New."""
import csv
import io
from datetime import datetime
from io import StringIO
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.test import override_settings

from apps.course import matching
from apps.lead.ledger import import_rows, read_rows
from apps.lead.models import Lead, LeadSheetRow
from apps.lead.test_flow_leads import FlowTestCase
from apps.workspace.context import use_workspace

NEPAL = ZoneInfo('Asia/Kathmandu')

HEADERS = [
    'Date', 'Email address', 'Interested Course', 'Name', 'Phone', 'Address: ',
    'How do you wish to take this course?', 'Please choose your preferred Shift',
    'Please select the most feasible timing option for you\n(Note: If your batch does not fall under the selected time slot, we may not be able to accommodate this preference.)',
    'Do you have a laptop?', 'College / Institution Name\n', 'In which Grade do you study?',
    'How did you find about us?', 'Call Status', 'Skill Shikshya team Remarks', 'Highlight Status',
    'Batch', 'Enrollment Status', 'Sent Automatic App Script email', 'Emailed time stamp',
]


def row(date, name, phone, course='Python', email='', call='', highlight='', enrolled='Not Enrolled', **more):
    cells = {
        'Date': date, 'Email address': email, 'Interested Course': course, 'Name': name, 'Phone': phone,
        'Address: ': 'Lalitpur', 'How do you wish to take this course?': 'Online Live',
        'Please choose your preferred Shift': 'Evening', 'Do you have a laptop?': 'Yes',
        'In which Grade do you study?': 'Bachelors', 'How did you find about us?': 'Facebook',
        'Call Status': call, 'Highlight Status': highlight, 'Enrollment Status': enrolled,
        'Sent Automatic App Script email': 'Sent', 'Emailed time stamp': '17/11/2024', **more,
    }
    return [cells.get(h, '') for h in HEADERS]


def sheet(*rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(HEADERS)
    writer.writerows(rows)
    return out.getvalue()


class LedgerTestCase(FlowTestCase):
    def setUp(self):
        super().setUp()
        before = matching._CACHE.get('public', 'unset')
        matching._CACHE['public'] = []  # no public course catalog (and no network) in tests
        self.addCleanup(lambda: matching._CACHE.pop('public', None) if before == 'unset'
                        else matching._CACHE.__setitem__('public', before))
        self.counselor = self._as(self._user('Counselor', name='Mina'))

    def bring_in(self, *rows, dry_run=False):
        rows_, missing = read_rows(sheet(*rows), 'AllCourses')
        self.assertEqual(missing, [])
        with use_workspace(self.ktm_workspace()):
            return import_rows(rows_, sheet='AllCourses', dry_run=dry_run)

    def ktm_workspace(self):
        from apps.workspace.context import default_workspace_id

        return default_workspace_id()

    def ids(self, path='/api/leads/', **params):
        response = self.client.get(path, params)
        self.assertEqual(response.status_code, 200, response.data)
        return [r['id'] for r in response.data['results']]

    def ledger_ids(self, **params):
        return self.ids('/api/leads/ledger/', **params)


class ReadingTheSheetTests(LedgerTestCase):
    def test_columns_keep_the_sheet_order_without_blanks_notes_or_automation(self):
        rows, _ = read_rows(sheet(row('06/03/2023 18:05:48', 'Bipin', '9847966917', call='Called')), 'AllCourses')
        labels = [c[0] for c in rows[0].columns]
        self.assertEqual(labels[:5], ['Date', 'Interested Course', 'Name', 'Phone', 'Address:'])
        self.assertIn('Call Status', labels)
        self.assertNotIn('Email address', labels)  # blank
        self.assertNotIn('Sent Automatic App Script email', labels)
        self.assertNotIn('Emailed time stamp', labels)
        self.assertNotIn('Please select the most feasible timing option for you', labels)  # blank
        self.assertEqual(rows[0].submitted_at, datetime(2023, 3, 6, 18, 5, 48, tzinfo=NEPAL))

    def test_dates_are_day_first(self):
        rows, _ = read_rows(sheet(row('13/02/2024 09:00:00', 'A', '9800000001')), 'AllCourses')
        self.assertEqual(rows[0].submitted_at.date().isoformat(), '2024-02-13')

    def test_a_file_without_a_phone_column_is_refused(self):
        _, missing = read_rows('Date,Name\n01/01/2024,A\n', 'AllCourses')
        self.assertEqual(missing, ['phone'])


class ImportTests(LedgerTestCase):
    def test_a_new_person_lands_on_ledger_not_new(self):
        counts = self.bring_in(row('06/03/2023 18:05:48', 'Bipin', '9847966917', course='Python', email='b@x.test'))
        self.assertEqual((counts['new_leads'], counts['rows_added']), (1, 1))
        lead = Lead.objects.get(phone='9847966917')
        self.assertEqual(lead.full_name, 'Bipin')
        self.assertEqual(lead.email, 'b@x.test')
        self.assertEqual(lead.primary_course, self.python)
        self.assertEqual(lead.heard_from, 'Facebook')
        self.assertEqual(lead.custom_data, {
            'preferred_learning_mode': 'Online Live', 'has_laptop': True, 'education_level': 'Bachelors',
        })
        self.assertEqual(lead.created_at, datetime(2023, 3, 6, 18, 5, 48, tzinfo=NEPAL))
        self.assertIn(lead.id, self.ledger_ids())
        self.assertNotIn(lead.id, self.ids(responded='false'))
        self.assertNotIn(lead.id, self.ids(responded='true'))

    def test_one_person_who_filled_it_twice_is_one_lead_with_two_rows(self):
        self.bring_in(
            row('06/03/2023 10:00:00', 'Old name', '9800000001', course='Python'),
            row('01/02/2025 10:00:00', 'New name', '+977 980-000-0001', course='Java'),
        )
        lead = Lead.objects.get()
        self.assertEqual(lead.full_name, 'New name')
        self.assertEqual(lead.primary_course, self.java)
        self.assertEqual(lead.sheet_rows.count(), 2)
        self.assertEqual(lead.created_at.year, 2023)
        self.assertEqual(lead.ledger_at.year, 2025)

    def test_a_number_already_in_the_crm_gets_the_rows_and_stays_put(self):
        lead = self._lead(self.ktm, phone='9800000002', full_name='Known')
        counts = self.bring_in(row('06/03/2023 10:00:00', 'Known', '9800000002', call='Called'))
        self.assertEqual((counts['new_leads'], counts['added_to_existing']), (0, 1))
        lead.refresh_from_db()
        self.assertIsNone(lead.ledger_at)
        self.assertEqual(lead.sheet_rows.get().call_status, 'Called')
        self.assertIn(lead.id, self.ids(responded='false'))
        self.assertEqual(Lead.objects.count(), 1)

    def test_bringing_the_same_file_in_again_adds_nothing(self):
        rows = [row('06/03/2023 10:00:00', 'A', '9800000003'), row('07/03/2023 10:00:00', 'B', '9800000004')]
        self.bring_in(*rows)
        counts = self.bring_in(*rows, row('08/03/2023 10:00:00', 'A again', '9800000003'))
        self.assertEqual((counts['already_in'], counts['new_leads'], counts['added_to_existing']), (2, 0, 1))
        self.assertEqual(Lead.objects.count(), 2)
        self.assertEqual(LeadSheetRow.objects.count(), 3)
        self.assertEqual(Lead.objects.get(phone='9800000003').ledger_at.day, 8)

    def test_a_dry_run_saves_nothing(self):
        counts = self.bring_in(row('06/03/2023 10:00:00', 'A', '9800000005'), dry_run=True)
        self.assertEqual((counts['new_leads'], counts['rows_added']), (1, 1))
        self.assertEqual((Lead.objects.count(), LeadSheetRow.objects.count()), (0, 0))

    def test_a_cell_with_two_numbers_gives_a_second_phone(self):
        self.bring_in(row('06/03/2023 10:00:00', 'A', '9800000006 / 9800000007'))
        lead = Lead.objects.get()
        self.assertEqual((lead.phone, lead.secondary_phone), ('9800000006', '9800000007'))

    def test_the_command_reads_a_csv_file(self):
        path = self.tmp_csv(sheet(row('06/03/2023 10:00:00', 'A', '9800000008')))
        out = StringIO()
        call_command('import_sheet_ledger', path, '--sheet', 'AllCourses', stdout=out)
        self.assertIn('1 new leads on Ledger', out.getvalue())
        self.assertEqual(Lead.objects.get().ledger_at.year, 2023)

    def tmp_csv(self, text):
        import os
        import tempfile

        fd, path = tempfile.mkstemp(suffix='.csv')
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        self.addCleanup(os.remove, path)
        return path


class LeavingLedgerTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.bring_in(row('06/03/2023 10:00:00', 'Bipin', '9800000010'))
        self.lead = Lead.objects.get()
        self._as(self.admin)

    def test_a_logged_call_moves_it_to_responded(self):
        # Only the lead's counselor logs its calls: take it first, as the app asks.
        self.assertEqual(self.client.post(f'/api/leads/{self.lead.id}/assign-me/').status_code, 200)
        self.assertIn(self.lead.id, self.ledger_ids())  # taking it is not an answer
        response = self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': self.lead.phone,
            'outcome': 'no answer',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn(self.lead.id, self.ledger_ids())
        self.assertIn(self.lead.id, self.ids(responded='true'))

    def test_an_enquiry_added_by_staff_moves_it_to_responded(self):
        response = self.client.post(f'/api/leads/{self.lead.id}/course-interests/', {
            'course': self.java.id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn(self.lead.id, self.ledger_ids())
        self.assertIn(self.lead.id, self.ids(responded='true'))

    @override_settings(LEAD_INTAKE_TOKEN='t')
    def test_asking_again_on_the_website_moves_it_to_new(self):
        self.client.credentials(HTTP_X_INTAKE_TOKEN='t')
        response = self.client.post('/api/public/lead-intake/', {
            'name': 'Bipin', 'phone_number': '9800000010', 'course_interests': 'Java',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.lead.refresh_from_db()
        self.assertIsNone(self.lead.ledger_at)
        self.assertEqual(self.lead.created_at.date(), self._now().date())
        self.assertNotIn(self.lead.id, self.ledger_ids())
        self.assertEqual(self.ids(responded='false')[0], self.lead.id)

    def test_the_summary_leaves_ledger_leads_out(self):
        self.bring_in(row('05/12/2026 10:00:00', 'Recent', '9800000011'))  # this week, but on Ledger
        response = self.client.get('/api/leads/summary/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['new_this_week'], 0)
        self.assertEqual(sum(o['new'] for o in response.data['by_origin'].values()), 0)


class LedgerListTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.bring_in(
            row('06/03/2023 10:00:00', 'Old', '9800000020', call='Direct Visit', highlight='Enrolled', enrolled='Enrolled'),
            row('06/03/2025 10:00:00', 'Mid', '9800000021', call='Direct visit', highlight='Not interested'),
            row('06/03/2026 10:00:00', 'New', '9800000022', call='Called', course='Digital Marketing'),
        )
        self.old, self.mid, self.new = (Lead.objects.get(full_name=n) for n in ('Old', 'Mid', 'New'))

    def test_newest_sheet_date_first_with_the_newest_row(self):
        response = self.client.get('/api/leads/ledger/')
        self.assertEqual([r['id'] for r in response.data['results']], [self.new.id, self.mid.id, self.old.id])
        first = response.data['results'][0]
        self.assertEqual((first['sheet']['course_name'], first['sheet']['call_status']), ('Digital Marketing', 'Called'))
        self.assertEqual(first['sheet_rows_count'], 1)

    def test_filters(self):
        self.assertEqual(self.ledger_ids(sheet_enrolled='true'), [self.old.id])
        self.assertEqual(self.ledger_ids(sheet_enrolled='false'), [self.new.id, self.mid.id])
        self.assertEqual(self.ledger_ids(sheet_call_status='direct visit'), [self.mid.id, self.old.id])
        self.assertEqual(self.ledger_ids(sheet_highlight='Not interested'), [self.mid.id])
        self.assertEqual(self.ledger_ids(sheet_course='digital marketing'), [self.new.id])
        self.assertEqual(self.ledger_ids(ledger_year=2025), [self.mid.id])
        self.assertEqual(self.ledger_ids(search='Mid'), [self.mid.id])

    def test_options_merge_the_same_value_written_two_ways(self):
        response = self.client.get('/api/leads/ledger-options/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['total'], 3)
        self.assertEqual(response.data['enrolled'], 1)
        calls = {o['value'].lower(): o['leads'] for o in response.data['call_status']}
        self.assertEqual(calls, {'direct visit': 2, 'called': 1})
        self.assertEqual(response.data['years'], [2026, 2025, 2023])

    def test_the_lead_shows_every_sheet_column(self):
        response = self.client.get(f'/api/leads/{self.old.id}/sheet-rows/')
        self.assertEqual(response.status_code, 200, response.data)
        columns = dict(response.data[0]['columns'])
        self.assertEqual(columns['Highlight Status'], 'Enrolled')
        self.assertEqual(columns['Please choose your preferred Shift'], 'Evening')
        detail = self.client.get(f'/api/leads/{self.old.id}/').data
        self.assertEqual((detail['on_ledger'], detail['sheet_rows_count']), (True, 1))

    def test_ledger_needs_the_right_to_see_leads(self):
        self._as(self._user(None, name='Nobody'))
        self.assertEqual(self.client.get('/api/leads/ledger/').status_code, 403)


class LedgerExportTests(LedgerListTests):
    """Export gives the leads Ledger shows, after its filters, as Excel."""

    def _export(self, **params):
        from openpyxl import load_workbook

        response = self.client.get('/api/leads/ledger/export/', params)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.assertIn('ledger-', response['Content-Disposition'])
        book = load_workbook(io.BytesIO(response.content))
        return [list(r) for r in book['Ledger'].iter_rows(values_only=True)]

    def setUp(self):
        super().setUp()
        from apps.global_config.testing import give_rights

        self.counselor = self._as(give_rights(self.counselor, 'lead.export_lead'))

    def test_needs_the_export_right(self):
        self._as(self._user('Counselor', name='No export'))
        self.assertEqual(self.client.get('/api/leads/ledger/export/').status_code, 403)

    def test_only_the_filtered_leads_newest_first(self):
        rows = self._export()
        self.assertEqual(rows[0][:8], [
            'Date', 'Name', 'Phone', 'Email', 'Course', 'Call status', 'Remarks', 'Enrollment',
        ])
        self.assertEqual([r[1] for r in rows[1:]], ['New', 'Mid', 'Old'])
        self.assertEqual([r[1] for r in self._export(sheet_call_status='direct visit')[1:]], ['Mid', 'Old'])
        self.assertEqual([r[1] for r in self._export(sheet_enrolled='true', ledger_year=2023)[1:]], ['Old'])
        self.assertEqual(self._export(search='nobody'), [rows[0]])
        old = self._export(sheet_enrolled='true')[1]
        self.assertEqual((old[4], old[5], old[7], old[12]), ('Python', 'Direct Visit', 'Enrolled', 1))

    def test_each_export_is_logged(self):
        from apps.lead.exports import filters_text
        from apps.lead.models import LeadExport

        self._export(sheet_call_status='Called', ledger_year=2026)
        export = LeadExport.objects.get()
        self.assertEqual((export.rows, export.file_type, export.exported_by), (1, 'xlsx', self.counselor))
        self.assertEqual(filters_text(export), 'Tab: Ledger · Call status: Called · Year: 2026')

    def test_sheet_text_is_never_a_formula(self):
        from openpyxl import load_workbook

        self.bring_in(row('07/03/2026 10:00:00', '=HYPERLINK("x")', '9800000023'))
        response = self.client.get('/api/leads/ledger/export/', {'search': '9800000023'})
        cell = load_workbook(io.BytesIO(response.content))['Ledger']['B2']
        self.assertEqual((cell.value, cell.data_type), ('=HYPERLINK("x")', 's'))


class CourseMatchTests(LedgerTestCase):
    def test_a_sheet_course_matches_a_crm_course_but_never_adds_one(self):
        from apps.course.models import Course

        matching._CACHE['public'] = [{'title': 'Digital Marketing Course In Nepal', 'amount': '25000'}]
        before = Course.objects.count()
        self.bring_in(row('06/03/2023 10:00:00', 'A', '9800000030', course='Digital Marketing Diploma Course'))
        self.assertIsNone(Lead.objects.get().primary_course)
        self.assertEqual(Course.objects.count(), before)

        marketing = Course.objects.create(name='Digital Marketing Course In Nepal', full_amount=25000)
        self.bring_in(row('06/03/2023 10:00:00', 'B', '9800000031', course='Digital Marketing Diploma Course'))
        self.assertEqual(Lead.objects.get(full_name='B').primary_course, marketing)


class EditSheetRowTests(LedgerTestCase):
    """Ledger › Edit changes a lead's sheet row: PATCH leads/{lead}/sheet-rows/{row}/."""

    def setUp(self):
        super().setUp()
        self.bring_in(
            row('06/03/2023 10:00:00', 'Old', '9800000020', call='Direct Visit', highlight='Enrolled', enrolled='Enrolled'),
            row('06/03/2026 10:00:00', 'New', '9800000022', call='Called', course='Digital Marketing',
                **{'Skill Shikshya team Remarks': 'Asked about fees'}),
        )
        self.old, self.new = (Lead.objects.get(full_name=n) for n in ('Old', 'New'))
        self.row = self.new.sheet_rows.get()

    def patch(self, body, expect=200, lead=None, row_=None):
        lead, row_ = lead or self.new, row_ or self.row
        response = self.client.patch(f'/api/leads/{lead.id}/sheet-rows/{row_.id}/', body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def test_edit_sets_the_fields_and_columns_and_the_ledger_follows(self):
        self.assertFalse(self.client.get('/api/leads/ledger/', {'search': 'New'}).data['results'][0]['can_repeat'])
        data = self.patch({
            'course_name': 'Demo Java', 'call_status': 'Called twice', 'enrollment_status': 'enrolled',
            'remarks': 'Joined in 2024',
        })
        self.assertEqual((data['course_name'], data['call_status'], data['enrollment_status']),
                         ('Demo Java', 'Called twice', 'Enrolled'))
        columns = dict(data['columns'])
        self.assertEqual(columns['Interested Course'], 'Demo Java')
        self.assertEqual(columns['Call Status'], 'Called twice')
        self.assertEqual(columns['Enrollment Status'], 'Enrolled')
        self.assertEqual(columns['Skill Shikshya team Remarks'], 'Joined in 2024')
        self.assertEqual(data['edited_by_name'], 'Mina')
        self.assertEqual(data['edits'][0]['changes']['remarks'], ['Asked about fees', 'Joined in 2024'])
        self.assertEqual(data['edits'][0]['changes']['enrollment_status'], ['Not Enrolled', 'Enrolled'])

        # Repeat batch, the Enrolled filter and the counts follow.
        listed = self.client.get('/api/leads/ledger/', {'search': 'New'}).data['results'][0]
        self.assertTrue(listed['can_repeat'])
        self.assertEqual(listed['sheet']['course_name'], 'Demo Java')
        self.assertEqual(self.ledger_ids(sheet_enrolled='true'), [self.new.id, self.old.id])
        self.assertEqual(self.client.get('/api/leads/ledger-options/').data['enrolled'], 2)

        # Clearing it takes the column out, as the import leaves blanks out.
        data = self.patch({'enrollment_status': '', 'call_status': 'Called twice'})
        self.assertEqual(data['enrollment_status'], '')
        self.assertNotIn('Enrollment Status', dict(data['columns']))
        self.assertEqual(len(data['edits']), 2)
        self.assertEqual(self.ledger_ids(sheet_enrolled='true'), [self.old.id])

    def test_a_missing_remarks_column_is_added(self):
        old_row = self.old.sheet_rows.get()
        data = self.patch({'remarks': 'Came back in 2026'}, lead=self.old, row_=old_row)
        self.assertEqual(data['columns'][-1], ['Remarks', 'Came back in 2026'])

    def test_refusals(self):
        self.assertIn('Pick Enrolled', str(self.patch({'enrollment_status': 'Maybe'}, 400)['enrollment_status']))
        # The row must be the lead's.
        self.patch({'remarks': 'x'}, 404, lead=self.old)
        # Nothing changed: no edit is noted.
        self.assertEqual(self.patch({'call_status': 'Called'})['edits'], [])
        from apps.global_config.testing import give_rights

        viewer = give_rights(self._user(None, name='Viewer'), 'lead.view_lead')
        self._as(viewer)
        self.patch({'remarks': 'x'}, 403)
