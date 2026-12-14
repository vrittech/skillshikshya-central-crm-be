"""Bringing the B2B team's four old Google Sheets into the B2B workspace: reading
the cells, matching names, the Government tab's ward tables, and the
import_b2b_sheets command (dry run, commit, undo)."""
import shutil
import tempfile
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import openpyxl
from django.core import mail
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from apps.global_config.models import EmailLog
from apps.lead import b2b_sheets as sheets
from apps.lead.models import (
    Lead, LeadCall, LeadContact, Mentor, MentorCost, Notification, Training, TrainingPayment, Visit,
)
from apps.lead.test_b2b_organizations import B2BBase
from apps.workspace.context import use_workspace


class CellTests(SimpleTestCase):
    def test_phone_numbers(self):
        self.assertEqual(sheets.phones('14794142'), ['01-4794142'])
        self.assertEqual(sheets.phones(9851061521.0), ['9851061521'])
        self.assertEqual(sheets.phones('९८४१२३४५६७'), ['9841234567'])
        self.assertEqual(sheets.phones('9841568515\n01-4514171'), ['9841568515', '01-4514171'])

    def test_dates(self):
        self.assertEqual(sheets.day('19 July, 2026'), date(2026, 7, 19))
        self.assertEqual(sheets.day(datetime(2025, 11, 6)), date(2025, 11, 6))
        self.assertIsNone(sheets.day('soon'))
        self.assertIsNone(sheets.day(datetime(2019, 1, 1)))

    def test_call_outcome_is_the_latest_part(self):
        self.assertEqual(sheets.outcome_of('Call not received | asked to share the proposal'), 'Wants proposal')
        self.assertEqual(sheets.outcome_of('call lagena'), 'Call not received')
        self.assertEqual(sheets.outcome_of('Subscriber not available'), 'Switched off')

    def test_similar_organization_names(self):
        key = sheets.name_key
        self.assertTrue(sheets.alike(key('Phoenix College'), key('Phoenix College of Management')))
        self.assertTrue(sheets.alike(key('Mid Valley College'), key('Mid Valley International College')))
        self.assertFalse(sheets.alike(key('Padma Kanya College'), key('Padma College')))
        self.assertFalse(sheets.alike(key('Global College'), key('Global College of Management')))

    def test_what_is_not_a_person(self):
        self.assertEqual(sheets.not_a_person('Bijay Mishra'), '')
        self.assertEqual(sheets.not_a_person('Campus Chief'), '')
        for stray in ('only wp number', 'Students', '13', 'mmamc.tu.edu.np', 'Ward No.'):
            self.assertEqual(sheets.not_a_person(stray), 'drop', stray)
        for note in ('PU affiliated', 'TU-affiliated college', 'Call not received',
                     'Sachib gave the number adkashya told to call him later as he is in meeting'):
            self.assertEqual(sheets.not_a_person(note), 'note', note)

    def test_one_person_by_first_name(self):
        org = sheets.Org(key='x', name='X')
        first = org.person(sheets.Person(name='Bijay', phones=['9801878116']))
        org.person(sheets.Person(name='Bijay Sir', emails=['bijay@pcm.edu.np']))
        org.person(sheets.Person(name='Bijay Mishra', designation='Principal'))
        org.person(sheets.Person(name='Sudip Karki'))
        org.person(sheets.Person(name='Sudip Bajgain'))
        self.assertEqual([p.name for p in org.people.values()], ['Bijay Mishra', 'Sudip Karki', 'Sudip Bajgain'])
        self.assertEqual((first.phones, first.emails, first.designation),
                         (['9801878116'], ['bijay@pcm.edu.np'], 'Principal'))

    def test_a_note_in_the_person_cell_goes_on_the_organization(self):
        org = sheets.Org(key='x', name='X')
        self.assertIsNone(org.person(sheets.Person(name='only wp number', phones=['9841695609'])))
        self.assertIsNone(org.person(sheets.Person(name='PU affiliated', designation='Edusanjal')))
        moved = org.person(sheets.Person(name='Himalayan darshan college', designation='Jiwan Niraoul'))
        nepali = org.person(sheets.Person(name='रमा देवकाेटा | IT Department'))
        self.assertEqual((moved.name, moved.designation), ('Jiwan Niraoul', ''))
        self.assertEqual((nepali.name, nepali.designation), ('रमा देवकाेटा', 'IT Department'))
        self.assertEqual((org.phones, org.notes), (['9841695609'], ['PU affiliated, Edusanjal']))


class GovernmentTabTests(SimpleTestCase):
    """Kathmandu's ward table: the second half has its own ward column, one row off,
    but each row is one ward ("Nirajan Basnet" is "Nirajan Bikram Basnet-Sachib")."""

    def test_kathmandu_wards_are_read_row_by_row(self):
        called = datetime(2025, 11, 6)
        rows = [
            ('Kathamndu',),
            ('Ward No.', 'IT Officer Name', 'Contact Number'),
            (1.0, 'Er. Bijeta Maharjan', 'Ward No.', 'Contact Number', 'Remarks ', 'Call date '),
            (2.0, 'Er. Sarbhoghi paudel ', 1.0, 9851061521.0, 'Khaja khadai chu ali pachi call garnu bhannu bhayo .',
             called),
            (5.0, 'Nirajan Basnet', 4.0, '9851234115-Shyam Basnet -Retiered \n9841793448 -Nirajan Bikram Basnet-Sachib',
             'Woda adkashya jui busy hunu huncha', called),
            (8.0, None, 7.0, '9861154155-Padam Keshari-Sachib', 'Sachib gave the number', called),
            (),
            ('Tarkeshowr Nagarpalika',),
            ('Nawaraj Phuyal ', 'Advocate/Mediator ', 'advnawarajphuyal@gmail.com', 9851070529.0),
            ('SUDIN', 'Shikshya Sakha', None, 9849000237.0, 'Meeting ko lagi Follow up on monday'),
            ('Sindhuli',),
            ('Kamalamai Municipality', 'https://kamalamaimun.gov.np', 'रमा देवकाेटा | IT Department',
             'ito.kamalamaimun@gmail.com', 9845668521.0, 'call lagena', datetime(2026, 6, 29)),
        ]
        book = sheets.Book()
        sheets.read_government(book, rows)
        self.assertEqual(set(book.orgs), {
            'kathmandu metropolitan city', 'tarkeshowr nagarpalika', 'kamalamai municipality'})

        city = book.orgs['kathmandu metropolitan city']
        self.assertEqual([(p.name, p.designation, p.phones) for p in city.people.values()], [
            ('Er. Bijeta Maharjan', 'Ward 1 IT officer', []),
            ('Er. Sarbhoghi paudel', 'Ward 2 IT officer', ['9851061521']),
            ('Nirajan Bikram Basnet', 'Ward 5 IT officer', ['9841793448']),
            ('Shyam Basnet', 'Ward 5 Retiered', ['9851234115']),
            ('Padam Keshari', 'Ward 8 Sachib', ['9861154155']),
        ])
        self.assertEqual([(c.notes[:7], c.outcome, c.phone) for c in city.calls], [
            ('Ward 2:', 'Call later', '9851061521'), ('Ward 5:', 'Busy', '9851234115'),
            ('Ward 8:', '', '9861154155'),
        ])

        town = book.orgs['tarkeshowr nagarpalika']
        self.assertEqual([(p.name, p.designation, p.phones, p.emails) for p in town.people.values()], [
            ('Nawaraj Phuyal', 'Advocate/Mediator', ['9851070529'], ['advnawarajphuyal@gmail.com']),
            ('SUDIN', 'Shikshya Sakha', ['9849000237'], []),
        ])
        self.assertEqual(town.notes, ['SUDIN: Meeting ko lagi Follow up on monday'])

        office = book.orgs['kamalamai municipality']
        person = next(iter(office.people.values()))
        self.assertEqual((person.name, person.designation, person.phones, person.emails),
                         ('रमा देवकाेटा', 'IT Department', ['9845668521'], ['ito.kamalamaimun@gmail.com']))
        self.assertEqual([(c.day, c.outcome, c.phone) for c in office.calls],
                         [(date(2026, 6, 29), 'Call not received', '9845668521')])


def workbook(folder, name, tabs):
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title, rows in tabs.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(list(row))
    path = Path(folder) / f'{name}.xlsx'
    book.save(path)
    return str(path)


class ImportCommandTests(B2BBase):
    def setUp(self):
        super().setUp()
        self.karisha = self.user('Karisha', 'view_lead')
        self.umanga = self.user('Umanga', 'view_lead')
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=Path(self.folder) / 'media')
        media.enable()
        self.addCleanup(media.disable)
        self.files = {
            'calls': workbook(self.folder, 'calls', {'Colleges': [
                ('College', 'Number', 'Contact person', 'Email', 'Remarks', 'Mailed?', 'Date', 'Follow up'),
                ('Kathmandu',),
                ('Kathmandu Model College', '14794142', 'Bijay Mishra, Principal / only wp number', 'info@kmc.edu.np',
                 'Call not received | asked to share the proposal', 'Yes', '19 July, 2026', datetime(2026, 7, 25)),
                ('Phoenix College of Management', '9801878116', 'Bijay Sir'),
                ('College', 'Number'),
            ]}),
            'mail': workbook(self.folder, 'mail', {
                'COLLEGES': [
                    ('Name', 'First', 'Last', '', 'Company', 'Email', 'Phone', 'Designation', 'Sent', 'Flag'),
                    ('Bijay Mishra', None, None, None, 'Pheonix college', 'bijay@pcm.edu.np', '9802351647',
                     'Principal', datetime(2026, 5, 20)),
                ],
                'LIVE STUDENTS': [('Name', 'Phone'), ('A student', '9800000000')],
            }),
            'money': workbook(self.folder, 'money', {
                'College corporate': [
                    ('S.N', 'Organization', 'Training', 'Hours', 'Amount', 'VAT', 'Total', 'TDS', 'Received',
                     'Completed on', 'Contact', 'Phone', 'Status'),
                    (1, 'Phoenix College', 'Advance MS Office', '35 hrs', 60000, 'Excluded', 67800, 900, 59100,
                     datetime(2026, 1, 4), 'Bijay Mishra', None, 'Completed'),
                ],
                'mentor payment': [
                    ('S.N', 'Organization', 'Topic', 'Hours', 'Total Payment', 'Assumed', 'Mentor', 'Paid on'),
                    (1, 'Phoenix College of Management', 'Advance MS Office', 35, 28000, None, 'Nitesh Raj Pokharel',
                     datetime(2026, 1, 10)),
                    ('CCMC-1', 'Master class', 'CapCut', 10, 5000, None, 'Someone', datetime(2026, 2, 1)),
                ],
            }),
            'visits': workbook(self.folder, 'visits', {'july 2026': [
                ('Date', 'Organization', 'Met', 'Notes', 'Kind', 'Mode', 'Team', 'Rider'),
                (datetime(2026, 7, 26), 'Kathmandu Model College', 'Bijay Mishra', 'Talked about UI/UX', 'Meeting',
                 'Physical', 'Karisha & Umanga', 'Karisha'),
                (datetime(2026, 1, 2), 'Phoenix college', 'Students', 'Advance MS Office day 1', 'Workshop',
                 'Physical', 'Pranav & Somraj'),
            ]}),
        }

    def command(self, *extra):
        out = StringIO()
        args = [f'--{kind}={path}' for kind, path in self.files.items()]
        call_command('import_b2b_sheets', *args, '--by=admin@b2b.test', *extra, stdout=out)
        return out.getvalue()

    def made(self):
        ws = self.ws
        return {
            'lead': Lead._base_manager.filter(workspace=ws).count(),
            'contact': LeadContact._base_manager.filter(lead__workspace=ws).count(),
            'call': LeadCall._base_manager.filter(lead__workspace=ws).count(),
            'visit': Visit._base_manager.filter(lead__workspace=ws).count(),
            'training': Training._base_manager.filter(lead__workspace=ws).count(),
            'payment': TrainingPayment._base_manager.filter(training__lead__workspace=ws).count(),
            'cost': MentorCost._base_manager.filter(training__lead__workspace=ws).count(),
            'mentor': Mentor._base_manager.filter(workspace=ws).count(),
        }

    def test_a_dry_run_keeps_nothing(self):
        before = self.made()
        out = self.command()
        self.assertIn('Dry run: nothing was kept.', out)
        self.assertIn('1 organizations added, 2 contacts, 2 calls, 2 visits, 1 trainings, 1 training payments, '
                      '1 mentor costs, 1 mentors added', out)
        self.assertIn("'Pheonix college' -> 'Phoenix College of Management'", out)
        self.assertIn('Somraj x1', out)
        self.assertIn('Mail: LIVE STUDENTS (left out): 1', out)
        self.assertIn('Mentor payments: Master Class: 1', out)
        self.assertEqual(self.made(), before)
        self.assertFalse((Path(self.folder) / 'media' / 'imports').exists())

    def test_commit_brings_the_sheets_in_and_undo_takes_them_out(self):
        out = self.command('--commit')
        self.assertIn('Saved.', out)
        self.assertEqual(self.made(), {'lead': 2, 'contact': 2, 'call': 2, 'visit': 2, 'training': 1,
                                       'payment': 1, 'cost': 1, 'mentor': 1})

        # The organization already in B2B is matched, not added again; blank fields are filled.
        self.org.refresh_from_db()
        self.assertEqual((self.org.phone, self.org.email, self.org.sector.name, self.org.address),
                         ('01-4794142', 'info@kmc.edu.np', 'College', 'Kathmandu'))
        self.assertIn('From the old sheets: Colleges, Visits: july 2026', self.org.notes)
        kmc_contact = LeadContact._base_manager.get(lead=self.org)
        self.assertEqual((kmc_contact.name, kmc_contact.designation), ('Bijay Mishra', 'Principal'))

        calls = list(LeadCall._base_manager.filter(lead=self.org).order_by('call_timestamp'))
        self.assertEqual([(c.caller, c.action.name, c.created_by) for c in calls],
                         [('Old sheets', 'Call not received', None), ('Old sheets', 'Wants proposal', None)])
        self.assertEqual(sheets.at(date(2026, 7, 19)), calls[0].call_timestamp)
        self.assertEqual(self.org.action.name, 'Wants proposal')
        self.assertEqual(self.org.last_contact_at, sheets.at(date(2026, 7, 26)))

        visit = Visit._base_manager.get(lead=self.org)
        self.assertEqual((visit.kind, visit.mode, visit.contact, visit.created_by), (
            'meeting', 'physical', kmc_contact, self.admin))
        self.assertEqual(set(visit.team.all()), {self.karisha, self.umanga})
        self.assertEqual(list(visit.riders.all()), [self.karisha])

        # A new organization from three spellings, with its first sheet date as its added date.
        phoenix = Lead._base_manager.get(workspace=self.ws, full_name='Phoenix College of Management')
        self.assertEqual((phoenix.status.name, phoenix.sector.name, phoenix.phone, phoenix.created_at),
                         ('Completed', 'College', '9801878116', sheets.at(date(2026, 1, 2))))
        person = LeadContact._base_manager.get(lead=phoenix)
        self.assertEqual((person.name, person.phone, person.email, person.notes),
                         ('Bijay Mishra', '9802351647', 'bijay@pcm.edu.np',
                          'Mail merge email sent on 20 May 2026'))
        training = Training._base_manager.get(lead=phoenix)
        self.assertEqual((training.title, training.hours, training.amount, training.vat, training.status,
                          training.contact), ('Advance MS Office', Decimal('35'), Decimal('60000'), 'excluded',
                                              'completed', person))
        payment = TrainingPayment._base_manager.get(training=training)
        self.assertEqual((payment.date, payment.amount, payment.tds), (date(2026, 1, 4), Decimal('59100'),
                                                                       Decimal('900')))
        cost = MentorCost._base_manager.get(training=training)
        self.assertEqual((cost.mentor.name, cost.amount, cost.status, cost.paid_on),
                         ('Nitesh Raj Pokharel', Decimal('28000'), 'paid', date(2026, 1, 10)))
        workshop = Visit._base_manager.get(lead=phoenix)
        self.assertEqual((workshop.kind, workshop.training, workshop.contact), ('workshop', training, None))
        self.assertEqual(list(workshop.team.all()), [self.pranav])
        self.assertIn('Team: Pranav & Somraj', workshop.notes)

        # Nothing is sent.
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(EmailLog.objects.exists())
        self.assertFalse(Notification.objects.exists())

        manifest = out.split('Manifest (for --undo): ')[1].split()[0]
        call_command('import_b2b_sheets', f'--undo={manifest}', stdout=StringIO())
        self.assertEqual(self.made(), {'lead': 1, 'contact': 0, 'call': 0, 'visit': 0, 'training': 0,
                                       'payment': 0, 'cost': 0, 'mentor': 0})
        self.assertTrue(Lead._base_manager.filter(pk=self.org.pk).exists())

    def test_a_second_commit_is_refused(self):
        from django.core.management.base import CommandError

        self.command('--commit')
        out = self.command()
        self.assertIn('0 organizations added', out)
        self.assertIn('2 organizations were already in B2B', out)
        self.assertIn('--commit would be refused', out)
        with self.assertRaisesMessage(CommandError, 'The old sheets are already in this workspace.'):
            self.command('--commit')
        self.assertEqual(self.made()['call'], 2)

    def test_needs_all_four_sheets(self):
        from django.core.management.base import CommandError

        with self.assertRaisesMessage(CommandError, 'Give --visits or --download.'):
            call_command('import_b2b_sheets', f'--calls={self.files["calls"]}', f'--mail={self.files["mail"]}',
                         f'--money={self.files["money"]}', stdout=StringIO())
