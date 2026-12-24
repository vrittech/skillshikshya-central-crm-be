"""OTJ partners, batches, members, partner payments and course seats, through the API."""
from decimal import Decimal

from apps.course.test_flow_batches import FlowBase
from apps.invoices.models import Invoice
from apps.lead.models import Enrollment, Lead
from apps.otj.models import OtjMember, OtjPayment


def D(value):
    return Decimal(str(value))


class OtjBase(FlowBase):
    def setUp(self):
        super().setUp()
        self.partner = self._ok(self.client.post('/api/otj-partners/', {
            'name': 'Texas College', 'kind': 'college', 'address': 'Mitrapark', 'phone': '014000000',
            'email': 'info@texas.test', 'contact_person': 'Ram',
        }, format='json'), 201)
        self.ob = self._ok(self.client.post('/api/otj-batches/', {
            'partner': self.partner['id'], 'name': 'BIT 2026', 'fee_per_student': '15000',
        }, format='json'), 201)
        self.py14 = self._batch('Python 14', seats=5)

    def _add(self, name='Asha Rai', phone='9800000001', **extra):
        return self.client.post(
            f"/api/otj-batches/{self.ob['id']}/members/", {'full_name': name, 'phone': phone, **extra}, format='json',
        )

    def _member(self, **kwargs):
        return OtjMember.objects.get(pk=self._ok(self._add(**kwargs), 201)['id'])

    def _pay(self, lines, **extra):
        body = {'partner': self.partner['id'], 'lines': lines, 'payment_date': self.today.isoformat(), **extra}
        return self.client.post('/api/otj-payments/', body, format='json')


class PartnerAndMemberTests(OtjBase):
    def test_add_member_makes_an_otj_lead(self):
        data = self._ok(self._add(), 201)
        self.assertTrue(data['lead_was_made'])
        self.assertEqual(D(data['fee']), D(15000))
        self.assertEqual(D(data['due']), D(15000))
        lead = Lead.objects.get(pk=data['lead'])
        self.assertEqual(lead.join_type, 'otj')
        # Leads list: the OTJ filter and the partner on the row.
        rows = self._ok(self.client.get(f"/api/leads/?join_type=otj&otj_partner={self.partner['id']}"))['results']
        self.assertEqual([r['id'] for r in rows], [lead.id])
        self.assertEqual(rows[0]['otj'][0]['partner_name'], 'Texas College')

    def test_existing_lead_with_the_phone_is_used(self):
        lead = self._lead()
        data = self._ok(self._add(name='Someone', phone=lead.phone), 201)
        self.assertFalse(data['lead_was_made'])
        self.assertEqual(data['lead'], lead.id)
        self._refused(self._add(name='Again', phone=lead.phone), 'already in')

    def test_add_many_all_or_nothing(self):
        url = f"/api/otj-batches/{self.ob['id']}/add-many/"
        bad = {'rows': [{'full_name': 'A', 'phone': '9811111111'}, {'full_name': 'B', 'phone': '9811111111'},
                        {'full_name': '', 'phone': '9822222222'}]}
        self._refused(self.client.post(url, bad, format='json'), 'row 2: the same phone as row 1')
        self.assertEqual(OtjMember.objects.count(), 0)
        good = {'rows': [{'full_name': 'A', 'phone': '9811111111'}, {'full_name': 'B', 'phone': '9822222222'}],
                'fee': '12000'}
        data = self._ok(self.client.post(url, good, format='json'), 201)
        self.assertEqual((data['added'], data['new_leads']), (2, 2))
        batch = self._ok(self.client.get(f"/api/otj-batches/{self.ob['id']}/"))
        self.assertEqual(batch['totals'], {'members': 2, 'fee': '24000.00', 'paid': '0', 'due': '24000.00'})

    def test_closed_batch_takes_no_one(self):
        self._ok(self.client.patch(f"/api/otj-batches/{self.ob['id']}/", {'status': 'closed'}, format='json'))
        self._refused(self._add(), 'closed')

    def test_partner_with_batches_is_switched_off_not_deleted(self):
        self._refused(self.client.delete(f"/api/otj-partners/{self.partner['id']}/"), 'Switch it off')
        empty = self._ok(self.client.post('/api/otj-partners/', {'name': 'Empty Co', 'kind': 'company'},
                                          format='json'), 201)
        self.assertEqual(self.client.delete(f"/api/otj-partners/{empty['id']}/").status_code, 204)
        self._refused(self.client.post('/api/otj-partners/', {'name': 'texas college'}, format='json'),
                      'already exists')

    def test_reads_need_the_view_right(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission

        clerk = get_user_model().objects.create_user(email='otj-clerk@test.com', name='Clerk', password='pass')
        self._as(clerk)
        self.assertEqual(self.client.get('/api/otj-partners/').status_code, 403)
        clerk.user_permissions.add(Permission.objects.get(codename='view_partner', content_type__app_label='otj'))
        self._as(get_user_model().objects.get(pk=clerk.pk))
        self.assertEqual(self.client.get('/api/otj-partners/').status_code, 200)
        self.assertEqual(self.client.post('/api/otj-partners/', {'name': 'X'}, format='json').status_code, 403)


class PartnerPaymentTests(OtjBase):
    def setUp(self):
        super().setUp()
        self.a = self._member(name='Asha', phone='9800000001')
        self.b = self._member(name='Bikash', phone='9800000002')

    def test_bulk_payment_split_per_student(self):
        data = self._ok(self._pay([{'member': self.a.id, 'amount': '15000'},
                                   {'member': self.b.id, 'amount': '5000'}], reference='CHQ-1'), 201)
        self.assertEqual(D(data['amount']), D(20000))
        self.assertEqual(data['otj_batch'], self.ob['id'])
        members = {m['id']: m for m in self._ok(self.client.get(f"/api/otj-batches/{self.ob['id']}/members/"))}
        self.assertEqual(D(members[self.a.id]['due']), D(0))
        self.assertEqual(D(members[self.b.id]['due']), D(10000))

    def test_more_than_due_is_refused(self):
        self._refused(self._pay([{'member': self.a.id, 'amount': '15001'}]), 'left to pay')
        self.assertEqual(OtjPayment.objects.count(), 0)

    def test_pay_full_due_for_the_batch(self):
        self._ok(self._pay([{'member': self.a.id, 'amount': '5000'}]), 201)
        data = self._ok(self._pay([], otj_batch=self.ob['id'], pay_full_due=True), 201)
        self.assertEqual(D(data['amount']), D(25000))
        self._refused(self._pay([], otj_batch=self.ob['id'], pay_full_due=True), 'Nothing is left')

    def test_void_and_revenue_with_and_without_otj(self):
        payment = self._ok(self._pay([{'member': self.a.id, 'amount': '15000'}]), 201)
        self._student(self.py14, paid='5000')
        summary = self._ok(self.client.get('/api/reports/revenue/'))['summary']
        self.assertEqual(D(summary['total_collected']), D(5000))
        self.assertEqual(D(summary['otj_collected']), D(15000))
        self.assertEqual(D(summary['total_collected_with_otj']), D(20000))
        self.assertEqual(D(summary['otj_outstanding']), D(15000))
        month = self._ok(self.client.get('/api/reports/revenue/'))['by_month'][-1]
        self.assertEqual(D(month['total_with_otj']), D(20000))

        self._refused(self.client.post(f"/api/otj-payments/{payment['id']}/void/", {}, format='json'), 'required')
        self._ok(self.client.post(f"/api/otj-payments/{payment['id']}/void/", {'reason': 'Bounced'}, format='json'))
        summary = self._ok(self.client.get('/api/reports/revenue/'))['summary']
        self.assertEqual(D(summary['otj_collected']), D(0))

    def test_paid_member_cannot_be_removed_or_fee_cut_below_paid(self):
        self._ok(self._pay([{'member': self.a.id, 'amount': '10000'}]), 201)
        self._refused(self.client.delete(f'/api/otj-members/{self.a.id}/'), 'payments')
        self._refused(self.client.patch(f'/api/otj-members/{self.a.id}/', {'fee': '9000'}, format='json'),
                      'already paid')
        self.assertEqual(self.client.delete(f'/api/otj-members/{self.b.id}/').status_code, 204)
        self.assertEqual(Lead.objects.get(pk=self.b.lead_id).join_type, 'normal')


class OtjCourseSeatTests(OtjBase):
    def setUp(self):
        super().setUp()
        self.member = self._member(name='Asha Rai', phone='9800000001')

    def _assign(self, batch, **extra):
        return self.client.post(f'/api/otj-members/{self.member.id}/assign/', {'course_batch': batch.id, **extra},
                                format='json')

    def test_assign_makes_an_otj_student_with_no_fee(self):
        data = self._ok(self._assign(self.py14))
        self.assertEqual(data['enrollment']['current_batch'], self.py14.id)
        enrollment = Enrollment.objects.get(pk=data['enrollment']['id'])
        self.assertEqual((enrollment.join_type, enrollment.agreed_amount, enrollment.status), ('otj', 0, 'confirmed'))
        self.assertFalse(Invoice.objects.filter(enrollment=enrollment).exists())
        self.assertTrue(Lead.objects.get(pk=self.member.lead_id).is_converted)
        # Batch money leaves OTJ out; the roster puts them in the OTJ section.
        self.assertEqual(D(self._money(self.py14)['figures']['fees']), D(0))
        self.assertEqual(self._roster(self.py14)['seated'][0]['section'], 'otj')
        # The partner pays, not the student.
        pay = {'amount': '100', 'payment_method': 'cash', 'status': 'successful',
               'payment_date': '2026-12-01T10:00:00Z'}
        self._refused(self.client.post(self._url(enrollment, 'payments/'), pay, format='json'), 'partner pays')
        detail = self._detail(enrollment)
        self.assertEqual(detail['otj']['partner_name'], 'Texas College')

    def test_assign_again_moves_and_other_course_changes_course(self):
        self._ok(self._assign(self.py14))
        py15 = self._batch('Python 15', seats=5)
        data = self._ok(self._assign(py15))
        self.assertEqual(data['enrollment']['current_batch'], py15.id)
        java1 = self._batch('Java 1', seats=5, course=self.java)
        data = self._ok(self._assign(java1))
        self.assertEqual(data['enrollment']['course_name'], 'Java')
        new = Enrollment.objects.get(pk=data['enrollment']['id'])
        self.assertEqual((new.join_type, new.agreed_amount), ('otj', 0))
        self.assertEqual(new.changed_from.status, 'transferred')

    def test_unassign_cancels_the_otj_enrollment(self):
        enrollment_id = self._ok(self._assign(self.py14))['enrollment']['id']
        self._refused(self.client.post(f'/api/otj-members/{self.member.id}/unassign/', {}, format='json'),
                      'required')
        data = self._ok(self.client.post(f'/api/otj-members/{self.member.id}/unassign/', {'reason': 'Left'},
                                         format='json'))
        self.assertIsNone(data['enrollment'])
        self.assertEqual(Enrollment.objects.get(pk=enrollment_id).status, 'cancelled')
        self.assertEqual(self._roster(self.py14)['seated'], [])

    def test_convert_from_the_lead_as_otj_needs_no_payment(self):
        body = {'course': self.python.id, 'batch': self.py14.id, 'enrollment_date': self.today.isoformat()}
        data = self._ok(self.client.post(f'/api/leads/{self.member.lead_id}/enrollments/enroll/', body,
                                         format='json'), 201)
        self.assertEqual((data['join_type'], D(data['listed_fee']), data['status']), ('otj', D(0), 'confirmed'))
        self.member.refresh_from_db()
        self.assertEqual(self.member.enrollment_id, data['id'])

    def test_otj_join_type_needs_an_otj_batch(self):
        lead = self._lead()
        body = {'course': self.python.id, 'enrollment_date': self.today.isoformat(), 'join_type': 'otj'}
        self._refused(self.client.post(f'/api/leads/{lead.id}/enrollments/', body, format='json'), 'OTJ batch')


class OtjHistoryTests(OtjBase):
    """OTJ changes and partner payments show in the lead's history (GET /api/leads/{id}/timeline/)."""

    def _timeline(self, lead_id, kind=None):
        url = f'/api/leads/{lead_id}/timeline/' + (f'?kind={kind}' if kind else '')
        return self._ok(self.client.get(url))['results']

    def test_otj_changes_are_in_the_history(self):
        member = self._member(name='Asha Rai', phone='9800000001')
        self._ok(self.client.patch(f'/api/otj-members/{member.id}/', {'fee': '12000'}, format='json'))
        self._ok(self.client.post(f'/api/otj-members/{member.id}/assign/', {'course_batch': self.py14.id},
                                  format='json'))
        self._ok(self.client.post(f'/api/otj-members/{member.id}/unassign/', {'reason': 'Left the program'},
                                  format='json'))
        rows = self._timeline(member.lead_id, 'otj')
        titles = [r['title'] for r in rows]
        self.assertEqual(titles, [
            'Taken out of the course', 'Given a course', 'OTJ fee changed', 'Added to OTJ batch',
        ])
        self.assertIn('Texas College · BIT 2026', rows[-1]['detail'])
        self.assertEqual(rows[2]['before'], {'Fee': '15000.00'})
        self.assertEqual(rows[2]['after'], {'Fee': '12000.00'})
        self.assertEqual(rows[1]['after'], {'Course': 'Python', 'Batch': 'Python 14'})
        self.assertIn('Left the program', rows[0]['detail'])

    def test_removed_member_keeps_its_history(self):
        member = self._member(name='Asha Rai', phone='9800000001')
        lead_id = member.lead_id
        self.assertEqual(self.client.delete(f'/api/otj-members/{member.id}/').status_code, 204)
        titles = [r['title'] for r in self._timeline(lead_id, 'otj')]
        self.assertEqual(titles, ['Removed from OTJ batch', 'Added to OTJ batch'])

    def test_partner_payments_show_as_money(self):
        member = self._member(name='Asha Rai', phone='9800000001')
        payment = self._ok(self._pay([{'member': member.id, 'amount': '5000'}], reference='CHQ-9'), 201)
        self._ok(self.client.post(f"/api/otj-payments/{payment['id']}/void/", {'reason': 'Bounced'}, format='json'))
        rows = [r for r in self._timeline(member.lead_id, 'money')]
        self.assertEqual({r['title'] for r in rows}, {'Paid by partner', 'Partner payment voided'})
        self.assertTrue(all(r['amount'] == '5000.00' for r in rows))

    def test_bulk_add_is_marked(self):
        url = f"/api/otj-batches/{self.ob['id']}/add-many/"
        data = self._ok(self.client.post(url, {'rows': [{'full_name': 'A', 'phone': '9811111111'}]}, format='json'),
                        201)
        row = self._timeline(data['members'][0]['lead'], 'otj')[0]
        self.assertIn('Added in bulk', row['detail'])

    def test_repeat_and_course_change_are_not_money_rows(self):
        from apps.lead.timeline import HISTORY_KIND
        from apps.lead.models import EnrollmentHistory

        self.assertEqual(HISTORY_KIND[EnrollmentHistory.Action.REPEAT], 'batch')
        self.assertEqual(HISTORY_KIND[EnrollmentHistory.Action.CHANGE_COURSE], 'enrollment')


class OtjCourseOnlyTests(OtjBase):
    """A member can be given a course with no course batch yet."""

    def setUp(self):
        super().setUp()
        self.member = self._member(name='Asha Rai', phone='9800000001')

    def _assign(self, **body):
        return self.client.post(f'/api/otj-members/{self.member.id}/assign/', body, format='json')

    def test_course_only_makes_an_otj_student_with_no_seat(self):
        data = self._ok(self._assign(course=self.python.id))
        self.assertEqual(data['enrollment']['course'], self.python.id)
        self.assertIsNone(data['enrollment']['current_batch'])
        enrollment = Enrollment.objects.get(pk=data['enrollment']['id'])
        self.assertEqual((enrollment.join_type, enrollment.agreed_amount, enrollment.status), ('otj', 0, 'confirmed'))
        self.assertIsNone(enrollment.batch_id)
        self.assertTrue(Lead.objects.get(pk=self.member.lead_id).is_converted)
        ob = self._ok(self.client.get(f"/api/otj-batches/{self.ob['id']}/"))
        self.assertEqual((ob['assigned_count'], ob['seated_count']), (1, 0))
        url = f"/api/otj-members/?otj_batch={self.ob['id']}"
        self.assertEqual(self._ok(self.client.get(url + '&assigned=true'))['count'], 1)
        self.assertEqual(self._ok(self.client.get(url + '&seated=false'))['count'], 1)
        self.assertEqual(self._ok(self.client.get(url + '&seated=true'))['count'], 0)

    def test_batch_later_seats_the_same_enrollment(self):
        first = self._ok(self._assign(course=self.python.id))['enrollment']['id']
        self._refused(self._assign(course=self.python.id), 'already takes Python')
        data = self._ok(self._assign(course=self.python.id, course_batch=self.py14.id))
        self.assertEqual((data['enrollment']['id'], data['enrollment']['current_batch']), (first, self.py14.id))

    def test_course_only_to_another_course_changes_course(self):
        self._ok(self._assign(course=self.python.id))
        data = self._ok(self._assign(course=self.java.id))
        self.assertEqual(data['enrollment']['course_name'], 'Java')
        self.assertIsNone(data['enrollment']['current_batch'])

    def test_course_and_batch_must_match(self):
        java1 = self._batch('Java 1', seats=5, course=self.java)
        self._refused(self._assign(course=self.python.id, course_batch=java1.id), 'not a batch of Python')
        self._refused(self._assign(), 'Pick a course')

    def test_history_says_course_with_no_batch(self):
        self._ok(self._assign(course=self.python.id))
        rows = self._ok(self.client.get(f'/api/leads/{self.member.lead_id}/timeline/?kind=otj'))['results']
        self.assertEqual(rows[0]['title'], 'Given a course')
        self.assertEqual(rows[0]['after'], {'Course': 'Python', 'Batch': ''})


class OtjBulkTests(OtjBase):
    """Ticked rows of the OTJ batch table: assign, take out of the course, remove."""

    def setUp(self):
        super().setUp()
        self.a = self._member(name='Asha Rai', phone='9800000001')
        self.b = self._member(name='Bikash KC', phone='9800000002')
        self.c = self._member(name='Chandra Lama', phone='9800000003')
        self.url = f"/api/otj-batches/{self.ob['id']}/"

    def _post(self, action, **body):
        return self.client.post(self.url + action + '/', body, format='json')

    def test_assign_many_course_only_then_batch(self):
        data = self._ok(self._post('assign-many', members=[self.a.id, self.b.id], course=self.python.id))
        self.assertEqual((data['assigned'], data['skipped']), (2, []))
        self.assertEqual([m['enrollment']['course'] for m in data['members']], [self.python.id] * 2)
        # Again with a batch: the course stays, they get seats; the one already seated is skipped.
        self._ok(self._post('assign-many', members=[self.a.id], course=self.python.id, course_batch=self.py14.id))
        data = self._ok(self._post('assign-many', members=[self.a.id, self.b.id, self.c.id],
                                   course_batch=self.py14.id))
        self.assertEqual(data['assigned'], 2)
        self.assertEqual(data['skipped'], [{'member': self.a.id, 'name': 'Asha Rai'}])
        self.assertEqual(len(self._roster(self.py14)['seated']), 3)

    def test_assign_many_is_all_or_nothing(self):
        small = self._batch('Python 16', seats=2)
        self._refused(self._post('assign-many', members=[self.a.id, self.b.id, self.c.id], course_batch=small.id),
                      'Chandra Lama')
        self.assertFalse(OtjMember.objects.filter(enrollment__isnull=False).exists())
        self.assertEqual(self._roster(small)['seated'], [])

    def test_members_of_another_batch_are_refused(self):
        other = self._ok(self.client.post('/api/otj-batches/', {
            'partner': self.partner['id'], 'name': 'BIM 2026',
        }, format='json'), 201)
        self._refused(self.client.post(f"/api/otj-batches/{other['id']}/assign-many/",
                                       {'members': [self.a.id], 'course': self.python.id}, format='json'),
                      'not in BIM 2026')
        self._refused(self._post('assign-many', members=[self.a.id, self.a.id], course=self.python.id), 'twice')

    def test_unassign_many_and_remove_many(self):
        self._ok(self._post('assign-many', members=[self.a.id, self.b.id], course=self.python.id))
        self._refused(self._post('remove-many', members=[self.a.id, self.c.id]), 'Asha Rai')
        self.assertEqual(OtjMember.objects.count(), 3)
        self._refused(self._post('unassign-many', members=[self.a.id]), 'required')
        data = self._ok(self._post('unassign-many', members=[self.a.id, self.b.id, self.c.id], reason='Left'))
        self.assertEqual(data['unassigned'], 2)
        self.assertEqual(data['skipped'], [{'member': self.c.id, 'name': 'Chandra Lama'}])
        data = self._ok(self._post('remove-many', members=[self.a.id, self.b.id, self.c.id]))
        self.assertEqual(data['removed'], 3)
        self.assertFalse(OtjMember.objects.exists())

    def test_bulk_needs_the_rights(self):
        user = self._user('Counselor')
        self._as(user)
        response = self._post('assign-many', members=[self.a.id], course=self.python.id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._post('remove-many', members=[self.a.id]).status_code, 403)


class OtjCompletedOnLedgerTests(OtjBase):
    """Members of a completed OTJ batch show on the leads' Ledger page."""

    def setUp(self):
        super().setUp()
        self.a = self._member(name='Asha Rai', phone='9800000001')
        self.b = self._member(name='Bikash KC', phone='9800000002')
        self._ok(self.client.post(f'/api/otj-members/{self.a.id}/assign/', {'course': self.python.id}, format='json'))

    def _complete(self, status='completed'):
        return self._ok(self.client.patch(f"/api/otj-batches/{self.ob['id']}/", {'status': status}, format='json'))

    def _ledger(self, query=''):
        return self._ok(self.client.get('/api/leads/ledger/' + query))

    def test_completed_batch_members_are_on_ledger_students_too(self):
        self.assertEqual(self._ledger()['count'], 0)
        ob = self._complete()
        self.assertIsNotNone(ob['completed_at'])
        rows = self._ledger()['results']
        self.assertEqual({r['id'] for r in rows}, {self.a.lead_id, self.b.lead_id})
        row = next(r for r in rows if r['id'] == self.a.lead_id)
        self.assertEqual(row['ledger_source'], 'otj')
        self.assertTrue(row['is_student'])
        self.assertEqual(row['otj']['partner_name'], 'Texas College')
        self.assertEqual(row['otj']['otj_batch_name'], 'BIT 2026')
        self.assertIsNotNone(row['ledger_date'])
        self.assertIsNone(row['sheet'])
        options = self._ok(self.client.get('/api/leads/ledger-options/'))
        self.assertEqual((options['total'], options['sheet'], options['otj_completed']), (2, 0, 2))
        self.assertEqual(self._ledger('?ledger_source=sheet')['count'], 0)
        self.assertEqual(self._ledger('?ledger_source=otj')['count'], 2)

    def test_reopened_or_closed_batch_leaves_ledger(self):
        self._complete()
        ob = self._complete('running')
        self.assertIsNone(ob['completed_at'])
        self.assertEqual(self._ledger()['count'], 0)
        self._complete('closed')
        self.assertEqual(self._ledger()['count'], 0)

    def test_completed_batch_takes_no_one_but_payments_go_on(self):
        self._complete()
        self._refused(self._add(name='Late', phone='9800000009'), 'is completed')
        self._ok(self._pay([{'member': self.a.id, 'amount': '5000'}]), 201)

    def test_sheet_leads_stay_and_newest_comes_first(self):
        from datetime import timedelta

        from django.utils import timezone

        old = self._lead()
        Lead.objects.filter(pk=old.pk).update(ledger_at=timezone.now() - timedelta(days=30))
        sheet_student = self._lead()
        Lead.objects.filter(pk=sheet_student.pk).update(ledger_at=timezone.now(), is_converted=True)
        self._complete()
        rows = self._ledger()['results']
        # Sheet leads that became students stay off; completed OTJ students (newer) come first.
        self.assertEqual([r['id'] for r in rows][-1], old.id)
        self.assertNotIn(sheet_student.id, [r['id'] for r in rows])
        self.assertEqual(rows[-1]['ledger_source'], 'sheet')
        self.assertEqual(self._ledger('?ledger_source=sheet')['count'], 1)
        # The leads list's Ledger filter still means the old sheet only.
        self.assertEqual(self._ok(self.client.get('/api/leads/?ledger=true'))['count'], 1)
        self.assertEqual(self.client.get('/api/leads/ledger/export/').status_code, 200)
