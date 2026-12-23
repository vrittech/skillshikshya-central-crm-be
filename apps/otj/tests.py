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
            'Taken out of the course batch', 'Put in a course batch', 'OTJ fee changed', 'Added to OTJ batch',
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
