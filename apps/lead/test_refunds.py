"""Requirement 22: refund cases. Opened for a student's enrollment, given to a
counselor who calls the student or a parent, then approved (with the amount
refunded) or rejected, each with a reason. Approved students show in the batch's
Refund section; the report counts cases by month, counselor and batch."""
from decimal import Decimal

from apps.account.models import User
from apps.callminutes.services import add_minutes
from apps.course.test_flow_batches import FlowBase
from apps.global_config.testing import give_rights
from apps.lead.models import Adjustment, Enrollment, LeadCall, Notification, RefundCase
from apps.workspace.context import default_workspace_id

CASES = '/api/refund-cases/'
SEE = ('lead.view_lead', 'lead.view_enrollment')


class RefundBase(FlowBase):
    def setUp(self):
        super().setUp()
        self.batch = self._batch('Python B1', seats=5)
        # Fee 30000, 10000 paid: up to 10000 can be refunded.
        self.enrollment = self._student(self.batch, paid='10000')
        student = self.enrollment.student
        student.guardian_name, student.guardian_phone, student.guardian_relation = 'Hari', '9800000002', 'Father'
        student.save()
        self.counselor = self._person('Counselor', *SEE)
        self.other = self._person('Other', *SEE)

    def _person(self, name, *rights):
        user = User.objects.create_user(email=f'{name.lower()}@rf.test', name=name, password='x')
        user.workspaces.add(default_workspace_id())
        return give_rights(user, *rights)

    def open(self, expect=201, **body):
        body = {
            'enrollment': self.enrollment.id, 'requested_amount': '8000', 'reason': 'Moving abroad',
            'assigned_to': self.counselor.id, **body,
        }
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(CASES, body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data

    def act(self, case, what, expect=200, **body):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'{CASES}{case}/{what}/', body, format='json')
        self.assertEqual(response.status_code, expect, getattr(response, 'data', None))
        return response.data


class OpeningTests(RefundBase):
    def test_pick_the_student_then_open_a_case_with_files(self):
        found = self.client.get(f'{CASES}students/', {'search': self.enrollment.lead.phone[-6:]}).data['results']
        row = next(r for r in found if r['enrollment'] == self.enrollment.id)
        self.assertEqual((row['course_name'], row['batch_name'], row['money']['refundable']),
                         ('Python', 'Python B1', '10000.00'))
        self.assertEqual((row['guardian_phone'], row['can_open']), ('9800000002', True))

        case = self.open(files=[{'file': 'https://files.test/form.pdf', 'name': 'Refund form'}])
        self.assertRegex(case['reference'], r'^RF-\d{4}-\d{5}$')
        self.assertEqual((case['status'], case['batch_name'], case['assigned_to_name']), ('open', 'Python B1', 'Counselor'))
        # The parent's number comes from the student, and can be changed.
        self.assertEqual((case['parent_name'], case['parent_phone'], case['parent_relation']),
                         ('Hari', '9800000002', 'Father'))
        self.assertEqual([f['name'] for f in case['files']], ['Refund form'])
        self.assertEqual(case['money']['paid'], '10000.00')
        self.assertTrue(Notification.objects.filter(recipient=self.counselor, title='Refund case given to you').exists())
        # The picker now shows the open case.
        again = self.client.get(f'{CASES}students/', {'search': self.enrollment.lead.phone}).data['results'][0]
        self.assertEqual((again['can_open'], again['open_case']['reference']), (False, case['reference']))

    def test_refusals(self):
        self.assertIn('Only NPR 10,000', str(self.open(400, requested_amount='10001')['requested_amount']))
        self.assertIn('more than 0', str(self.open(400, requested_amount='0')['requested_amount']))
        self.assertIn('Say why', str(self.open(400, reason=' ')['reason']))
        outsider = User.objects.create_user(email='out@rf.test', name='Out', password='x')
        outsider.workspaces.clear()  # new users open every workspace until told otherwise
        self.assertIn('works in this workspace', str(self.open(400, assigned_to=outsider.id)['assigned_to']))
        self.open()
        self.assertIn('already has an open refund case', str(self.open(400)['enrollment']))
        # Nothing paid: nothing to refund.
        unpaid = self._enroll(self.batch)
        self.assertIn('nothing to refund', str(self.open(400, enrollment=unpaid.id)['enrollment']))
        # Only with the right to open cases.
        self._as(self.other)
        self.open(403)
        self.assertEqual(self.client.get(f'{CASES}students/', {'search': 'ab'}).status_code, 403)


class WorkingTheCaseTests(RefundBase):
    def setUp(self):
        super().setUp()
        self.case = self.open()['id']

    def test_the_counselor_sees_their_cases_and_logs_calls_to_the_student_or_a_parent(self):
        self._as(self.other)
        self.assertEqual(self.client.get(CASES).data['count'], 0)
        self.assertEqual(self.client.get(f'{CASES}{self.case}/').status_code, 404)

        self._as(self.counselor)
        listed = self.client.get(CASES, {'mine': 'true'}).data
        self.assertEqual([c['id'] for c in listed['results']], [self.case])
        self.assertTrue(listed['results'][0]['can_work'])
        self.assertFalse(listed['results'][0]['can_decide'])
        parent = self.act(self.case, 'calls', 201, contact='parent', duration_seconds=0,
                          outcome='Father agrees to a refund', notes='Call back after 5pm')
        self.assertEqual((parent['phone_number'], parent['contact'], parent['refund_case']),
                         ('9800000002', 'parent', self.case))
        student = self.act(self.case, 'calls', 201, direction='whatsapp', duration_input='2:30',
                           outcome='Student confirms')
        self.assertEqual((student['phone_number'], student['duration_seconds']), (self.enrollment.lead.phone, 150))
        # A call with minutes is charged like a lead call.
        self.assertIn('Insufficient call minutes', str(self.act(self.case, 'calls', 400, duration_seconds=60)))
        add_minutes(self.counselor.id, 5)
        self.act(self.case, 'calls', 201, duration_seconds=60)
        calls = self.client.get(f'{CASES}{self.case}/calls/').data
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.client.get(f'{CASES}{self.case}/').data['calls_count'], 3)
        # They are lead calls too.
        self.assertEqual(LeadCall.objects.filter(lead=self.enrollment.lead, refund_case=self.case).count(), 3)
        # Files too; but not editing the case.
        self.act(self.case, 'files', 201, file='https://files.test/bank.png', name='Bank details')
        self.assertEqual(self.client.patch(f'{CASES}{self.case}/', {'requested_amount': '5000'}, format='json').status_code, 403)

        # Someone else with no case rights can't log calls.
        self._as(give_rights(self.other, 'lead.view_refundcase'))
        self.act(self.case, 'calls', 403, duration_seconds=0)

    def test_editing_an_open_case_reassigns_and_is_kept_in_its_history(self):
        with self.captureOnCommitCallbacks(execute=True):
            edited = self.client.patch(f'{CASES}{self.case}/', {
                'assigned_to': self.other.id, 'requested_amount': '6000', 'parent_phone': '9800000003',
            }, format='json').data
        self.assertEqual((edited['assigned_to_name'], edited['requested_amount'], edited['parent_phone']),
                         ('Other', '6000.00', '9800000003'))
        self.assertEqual([h['what'] for h in edited['history']], ['opened', 'edited'])
        self.assertTrue(Notification.objects.filter(recipient=self.other, title='Refund case given to you').exists())
        self.assertEqual(self.client.patch(f'{CASES}{self.case}/', {'requested_amount': '99999'}, format='json').status_code, 400)


class DecidingTests(RefundBase):
    def setUp(self):
        super().setUp()
        self.case = self.open()['id']

    def test_approve_with_a_different_amount_refunds_and_shows_in_the_batch(self):
        approved = self.act(self.case, 'approve', approved_amount='6000', reason='Agreed on 6000 after the call')
        self.assertEqual((approved['status'], approved['approved_amount'], approved['decided_by_name']),
                         ('approved', '6000.00', 'Admin'))
        self.assertEqual((approved['money']['refunded'], approved['money']['refundable']), ('6000.00', '4000.00'))
        refund = Adjustment.objects.get(enrollment=self.enrollment, kind='refund')
        self.assertEqual(refund.amount, Decimal('6000'))
        self.assertIn(approved['reference'], refund.reason)
        self.assertTrue(Notification.objects.filter(recipient=self.counselor, title='Refund case approved').exists())

        sheet = self._roster(self.batch)
        self.assertEqual(sheet['sections'][-1], 'refund')
        row = next(r for r in sheet['seated'] if r['enrollment'] == self.enrollment.id)
        self.assertEqual(row['section'], 'refund')
        self.assertEqual([r['case'] for r in sheet['refunded']], [self.case])
        self.assertTrue(sheet['refunded'][0]['still_seated'])
        self.assertEqual(sheet['refund_open'], [])
        # Decided: no more changes.
        self.act(self.case, 'reject', 400, reason='x')
        self.assertEqual(self.client.patch(f'{CASES}{self.case}/', {'reason': 'x'}, format='json').status_code, 400)
        self.assertEqual(self.client.delete(f'{CASES}{self.case}/').status_code, 400)

    def test_approve_can_cancel_the_enrollment(self):
        self.act(self.case, 'approve', approved_amount='10000', reason='Full refund', cancel_enrollment=True)
        self.enrollment.refresh_from_db()
        self.assertEqual((self.enrollment.status, self.enrollment.current_batch), (Enrollment.Status.CANCELLED, None))
        sheet = self._roster(self.batch)
        self.assertFalse(sheet['refunded'][0]['still_seated'])

    def test_reject_with_a_reason_refunds_nothing(self):
        self.assertIn('Say why', str(self.act(self.case, 'reject', 400, reason='')['reason']))
        rejected = self.act(self.case, 'reject', reason='Course is half done; no refund by policy')
        self.assertEqual((rejected['status'], rejected['decision_reason']),
                         ('rejected', 'Course is half done; no refund by policy'))
        self.assertFalse(Adjustment.objects.filter(kind='refund').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.counselor, title='Refund case rejected').exists())
        # A new case can be opened after a rejection.
        self.open()

    def test_deciding_needs_the_right_and_a_refundable_amount(self):
        self.assertIn('Only NPR 10,000', str(self.act(self.case, 'approve', 400, approved_amount='12000',
                                                      reason='x')['approved_amount']))
        self._as(give_rights(self.counselor, 'lead.change_refundcase'))
        self.act(self.case, 'approve', 403, approved_amount='1000', reason='x')
        self.act(self.case, 'reject', 403, reason='x')


class ReportTests(RefundBase):
    def test_counts_by_month_counselor_and_batch_and_csv(self):
        first = self.open()['id']
        self.act(first, 'approve', approved_amount='5000', reason='ok')
        second = self._student(self.batch, paid='4000')
        self.open(enrollment=second.id, requested_amount='4000', assigned_to=self.other.id)
        third = self._student(self.batch, paid='3000')
        rejected = self.open(enrollment=third.id, requested_amount='3000')['id']
        self.act(rejected, 'reject', reason='no')

        data = self.client.get(f'{CASES}report/').data
        self.assertEqual(
            {k: data['totals'][k] for k in ('cases', 'open', 'approved', 'rejected', 'approved_total')},
            {'cases': 3, 'open': 1, 'approved': 1, 'rejected': 1, 'approved_total': '5000.00'},
        )
        self.assertEqual(len(data['by_month']), 12)
        self.assertEqual(data['by_month'][-1]['cases'], 3)
        by_counselor = {r['name']: (r['cases'], r['approved'], r['rejected'], r['open']) for r in data['by_counselor']}
        self.assertEqual(by_counselor, {'Counselor': (2, 1, 1, 0), 'Other': (1, 0, 0, 1)})
        self.assertEqual([(r['name'], r['cases']) for r in data['by_batch']], [('Python B1', 3)])
        self.assertEqual(self.client.get(f'{CASES}report/', {'assigned_to': self.other.id}).data['totals']['cases'], 1)

        csv = self.client.get(f'{CASES}export/', {'status': 'approved'})
        lines = csv.content.decode().strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn('Approved', lines[1])

        self._as(self.counselor)
        self.assertEqual(self.client.get(f'{CASES}report/').status_code, 403)

    def test_delete_only_a_case_not_approved(self):
        case = self.open()['id']
        self._as(give_rights(self.other, 'lead.view_refundcase'))
        self.assertEqual(self.client.delete(f'{CASES}{case}/').status_code, 403)
        self._as(self.admin)
        self.assertEqual(self.client.delete(f'{CASES}{case}/').status_code, 204)
        self.assertFalse(RefundCase.objects.filter(pk=case).exists())
