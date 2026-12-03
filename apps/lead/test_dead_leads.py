"""Dead leads, a call outcome setting the lead's status, and enquiries as other activity."""
from datetime import datetime, timedelta

from apps.lead.models import FollowUp, Lead, LeadCall, LeadChange, LeadCourseInterest, LeadStatus
from apps.lead.test_flow_leads import FlowTestCase


class DeadLeadTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.counselor)

    def _ids(self, **params):
        response = self.client.get('/api/leads/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return {row['id'] for row in response.data['results']}

    def _dead(self, reason='Not interested'):
        return self.client.post(f'/api/leads/{self.lead.id}/mark-dead/', {'reason': reason}, format='json')

    def test_a_dead_lead_leaves_new_and_responded_for_dead(self):
        response = self._dead()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['dead_reason'], 'Not interested')
        self.assertEqual(response.data['dead_by_name'], 'Mina')
        self.assertNotIn(self.lead.id, self._ids(responded='false'))
        self.assertNotIn(self.lead.id, self._ids(responded='true'))
        rows = self.client.get('/api/leads/', {'dead': 'true'}).data['results']
        self.assertEqual([(r['id'], r['dead_reason']) for r in rows], [(self.lead.id, 'Not interested')])

    def test_a_reason_is_needed(self):
        response = self._dead(reason='')
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(Lead.objects.get(pk=self.lead.pk).dead_at)

    def test_pending_follow_ups_are_cancelled(self):
        followup = FollowUp.objects.create(
            lead=self.lead, scheduled_at=self._now() + timedelta(days=1), created_by=self.counselor,
        )
        self.lead.sync_followup_dates()
        self._dead()
        followup.refresh_from_db()
        self.assertEqual(followup.status, FollowUp.Status.CANCELLED)
        self.assertIsNone(Lead.objects.get(pk=self.lead.pk).next_followup_at)

    def test_bring_back_puts_it_on_responded(self):
        self._dead()
        response = self.client.post(f'/api/leads/{self.lead.id}/bring-back/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['dead_at'])
        self.assertEqual(response.data['dead_reason'], '')
        self.assertIn(self.lead.id, self._ids(responded='true'))
        self.assertNotIn(self.lead.id, self._ids(dead='true'))

    def test_both_show_in_history(self):
        self._dead('Wrong number')
        self.client.post(f'/api/leads/{self.lead.id}/bring-back/')
        rows = list(LeadChange.objects.filter(lead=self.lead, field='dead').order_by('id').values_list(
            'from_value', 'to_value'))
        self.assertEqual(rows, [('', 'Wrong number'), ('Wrong number', '')])
        items = self.client.get(f'/api/leads/{self.lead.id}/timeline/').data
        items = items['results'] if isinstance(items, dict) else items
        titles = {(i['title'], i.get('detail')) for i in items}
        self.assertIn(('Moved to Dead leads', 'Wrong number'), titles)
        self.assertIn(('Brought back', 'Was: Wrong number'), titles)

    def test_twice_is_refused(self):
        self._dead()
        self.assertEqual(self._dead().status_code, 400)
        self.client.post(f'/api/leads/{self.lead.id}/bring-back/')
        self.assertEqual(self.client.post(f'/api/leads/{self.lead.id}/bring-back/').status_code, 400)

    def test_a_student_cannot_be_marked_dead(self):
        Lead.objects.filter(pk=self.lead.pk).update(is_converted=True)
        self.assertEqual(self._dead().status_code, 400)

    def test_the_dead_fields_cannot_be_set_by_editing(self):
        self.client.patch(f'/api/leads/{self.lead.id}/', {'dead_reason': 'x', 'dead_at': self._now().isoformat()},
                          format='json')
        lead = Lead.objects.get(pk=self.lead.pk)
        self.assertIsNone(lead.dead_at)
        self.assertEqual(lead.dead_reason, '')


class CallOutcomeIsStatusTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.counselor)
        self.interested = LeadStatus.objects.create(name='Interested', color='#16a34a')
        self.busy = LeadStatus.objects.create(name='Busy', color='#6b7280')

    def _call(self, at=None, **extra):
        response = self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': (at or self._now()).isoformat(), 'caller': 'Mina',
            'phone_number': self.lead.phone, **extra,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_the_outcome_sets_the_status(self):
        call = self._call(status=self.interested.id)
        self.assertEqual(call['outcome'], 'Interested')
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).status_id, self.interested.id)
        change = LeadChange.objects.filter(lead=self.lead, field='status').latest('id')
        self.assertEqual((change.to_value, change.changed_by_id), ('Interested', self.counselor.id))

    def test_no_outcome_keeps_the_status(self):
        Lead.objects.filter(pk=self.lead.pk).update(status=self.busy)
        self._call()
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).status_id, self.busy.id)

    def test_an_inactive_status_is_refused(self):
        self.busy.is_active = False
        self.busy.save()
        response = self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': self.lead.phone,
            'status': self.busy.id,
        }, format='json')
        self.assertEqual(response.status_code, 400)

    def test_editing_the_newest_call_moves_the_status(self):
        call = self._call(status=self.busy.id)
        response = self.client.patch(f'/api/leads/{self.lead.id}/calls/{call["id"]}/', {
            'status': self.interested.id,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['outcome'], 'Interested')
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).status_id, self.interested.id)

    def test_editing_an_older_call_leaves_the_status(self):
        old = self._call(at=self._now() - timedelta(days=2), status=self.busy.id)
        self._call(status=self.interested.id)
        self.client.patch(f'/api/leads/{self.lead.id}/calls/{old["id"]}/', {'status': self.busy.id}, format='json')
        self.assertEqual(LeadCall.objects.get(pk=old['id']).outcome, 'Busy')
        self.assertEqual(Lead.objects.get(pk=self.lead.pk).status_id, self.interested.id)


class EnquiryIsOtherActivityTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.counselor)

    def test_an_enquiry_added_shows_as_the_newest_other_activity(self):
        LeadChange.objects.filter(lead=self.lead).delete()
        LeadCourseInterest.objects.filter(lead=self.lead).delete()
        enquiry = LeadCourseInterest.objects.create(lead=self.lead, course=self.java, created_by=self.counselor)
        row = next(r for r in self.client.get('/api/leads/').data['results'] if r['id'] == self.lead.id)
        self.assertEqual(row['last_activity_type'], 'enquiry')
        self.assertIsNotNone(row['last_activity_at'])
        self.assertEqual(datetime.fromisoformat(row['last_activity_at']), enquiry.created_at)


class CallHistoryWordingTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.counselor = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.counselor)

    def _detail(self, **call):
        self.client.post(f'/api/leads/{self.lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': self.lead.phone, **call,
        }, format='json')
        items = self.client.get(f'/api/leads/{self.lead.id}/timeline/').data
        items = items['results'] if isinstance(items, dict) else items
        return next(i for i in items if i['kind'] == 'call')['detail']

    def test_a_status_name_keeps_its_capitals(self):
        status = LeadStatus.objects.create(name='Asked for EMI')
        self.assertEqual(self._detail(status=status.id, notes='Wants 3 parts'), 'Asked for EMI · Wants 3 parts')

    def test_the_same_outcome_and_notes_show_once(self):
        status = LeadStatus.objects.create(name='Call not received')
        self.assertEqual(self._detail(status=status.id, notes='Call not received'), 'Call not received')
