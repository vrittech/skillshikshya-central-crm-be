"""Only the lead's counselor logs its calls; anyone else assigns themselves first."""
from apps.lead.models import Lead, LeadCall, LeadChange, Notification
from apps.lead.test_flow_leads import FlowTestCase


class CallNeedsCounselorTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.sita = self._user('Counselor', name='Sita')
        self.me = self._as(self._user('Counselor', name='Mina'))

    def _call(self, lead):
        return self.client.post(f'/api/leads/{lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': lead.phone,
        }, format='json')

    def _assign_me(self, lead):
        return self.client.post(f'/api/leads/{lead.id}/assign-me/')

    def test_the_counselor_logs_a_call(self):
        lead = self._lead(self.ktm, assigned_counselor=self.me)
        self.assertEqual(self._call(lead).status_code, 201)

    def test_without_a_counselor_the_call_waits_until_the_caller_assigns_themselves(self):
        lead = self._lead(self.ktm)
        refused = self._call(lead)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.data, {
            'detail': 'Assign yourself as the counselor to log a call.', 'code': 'counselor_needed',
        })
        self.assertFalse(LeadCall.objects.exists())

        response = self._assign_me(lead)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['assigned_counselor'], self.me.id)
        self.assertEqual(self._call(lead).status_code, 201)

    def test_someone_elses_lead_moves_to_the_caller_when_they_assign_themselves(self):
        lead = self._lead(self.ktm, assigned_counselor=self.sita)
        refused = self._call(lead)
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.data['detail'], 'Sita is the counselor. Assign yourself to log a call.')
        self.assertEqual(refused.data['counselor'], 'Sita')

        self.assertEqual(self._assign_me(lead).status_code, 200)
        lead = Lead.objects.get(pk=lead.pk)
        self.assertEqual((lead.assigned_counselor, lead.updated_by), (self.me, self.me))
        self.assertTrue(lead.assignment_seen)  # taken by themselves: not "new" for them
        change = LeadChange.objects.get(lead=lead, field=LeadChange.Field.COUNSELOR)
        self.assertEqual((change.from_value, change.to_value, change.changed_by), ('Sita', 'Mina', self.me))
        self.assertFalse(Notification.objects.filter(recipient=self.me).exists())
        self.assertEqual(self._call(lead).status_code, 201)

    def test_admins_assign_themselves_too(self):
        lead = self._lead(self.ktm, assigned_counselor=self.sita)
        self._as(self.admin)
        self.assertEqual(self._call(lead).status_code, 400)
        self.assertEqual(self._assign_me(lead).status_code, 200)
        self.assertEqual(self._call(lead).status_code, 201)

    def test_assigning_yourself_again_changes_nothing(self):
        lead = self._lead(self.ktm, assigned_counselor=self.me)
        self.assertEqual(self._assign_me(lead).status_code, 200)
        self.assertFalse(LeadChange.objects.filter(lead=lead).exists())

    def test_only_people_who_log_calls_assign_themselves(self):
        lead = self._lead(self.ktm, assigned_counselor=self.sita)
        self._as(self._user(name='Viewer'))
        self.assertEqual(self._assign_me(lead).status_code, 403)
        self.assertEqual(Lead.objects.get(pk=lead.pk).assigned_counselor, self.sita)
