"""Requirement 26: a JRP student's batch picked at Add student, the batch sheet's
sections (one each, in order), and JRP leads waiting for the batch."""
from decimal import Decimal

from apps.course.models import CourseBatch
from apps.course.test_flow_batches import FlowBase
from apps.lead.models import JoinType, Lead

LEADS = '/api/leads/'


class JrpBatchTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.python.jrp_amount = Decimal('20000')
        self.python.save()
        self.b1 = self._batch('Python B1', seats=3)
        self.b2 = self._batch('Python B2', seats=3)
        self.java_b1 = self._batch('Java B1', course=self.java)

    phones = iter(range(9800000001, 9800000100))

    def _add(self, expect=201, **body):
        body = {'full_name': 'Jrp Student', 'phone': str(next(self.phones)), **body}
        response = self.client.post(LEADS, body, format='json')
        self.assertEqual(response.status_code, expect, response.data)
        return response.data

    def _jrp_lead(self, batch=None):
        data = self._add(join_type='jrp', primary_course=self.python.id, preferred_batch=(batch or self.b1).id)
        return Lead.objects.get(pk=data['id'])

    def _enroll_jrp(self, lead, **extra):
        body = {
            'course': self.python.id, 'enrollment_date': self.today.isoformat(),
            'listed_fee': '20000', 'agreed_amount': '20000', **extra,
        }
        return self.client.post(f'/api/leads/{lead.id}/enrollments/', body, format='json')

    def test_a_jrp_student_picks_a_batch_of_their_course(self):
        data = self._add(join_type='jrp', primary_course=self.python.id, preferred_batch=self.b1.id)
        self.assertEqual((data['preferred_batch'], data['preferred_batch_name']), (self.b1.id, 'Python B1'))

    def test_a_batch_that_doesnt_fit_is_refused(self):
        not_jrp = self._add(400, primary_course=self.python.id, preferred_batch=self.b1.id)
        self.assertIn('Only a JRP student', str(not_jrp['preferred_batch']))
        no_course = self._add(400, join_type='jrp', preferred_batch=self.b1.id)
        self.assertIn('Pick the course first', str(no_course['preferred_batch']))
        other = self._add(400, join_type='jrp', primary_course=self.python.id, preferred_batch=self.java_b1.id)
        self.assertIn('another course', str(other['preferred_batch']))
        CourseBatch.objects.filter(pk=self.b2.pk).update(status='closed')
        closed = self._add(400, join_type='jrp', primary_course=self.python.id, preferred_batch=self.b2.id)
        self.assertIn('closed', str(closed['preferred_batch']))

    def test_it_is_cleared_when_the_lead_stops_being_jrp_or_changes_course(self):
        lead = self._jrp_lead()
        self.client.patch(f'{LEADS}{lead.id}/', {'join_type': 'normal'}, format='json')
        lead.refresh_from_db()
        self.assertIsNone(lead.preferred_batch)
        lead = self._jrp_lead()
        self.client.patch(f'{LEADS}{lead.id}/', {'primary_course': self.java.id}, format='json')
        lead.refresh_from_db()
        self.assertIsNone(lead.preferred_batch)

    def test_enrolling_without_a_batch_takes_the_picked_one_when_it_has_a_seat(self):
        lead = self._jrp_lead()
        response = self._enroll_jrp(lead)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual((response.data['batch'], response.data['join_type']), (self.b1.id, JoinType.JRP))
        # A batch picked in the enroll form wins.
        other = self._jrp_lead()
        picked = self._enroll_jrp(other, batch=self.b2.id)
        self.assertEqual(picked.data['batch'], self.b2.id)
        # A full batch is not taken: the enrollment has no batch yet.
        CourseBatch.objects.filter(pk=self.b1.pk).update(capacity=0)
        full = self._enroll_jrp(self._jrp_lead())
        self.assertEqual((full.status_code, full.data['batch']), (201, None))

    def test_the_sheet_lists_jrp_leads_waiting_and_the_sections_in_order(self):
        lead = self._jrp_lead()
        roster = self._roster(self.b1)
        self.assertEqual(roster['sections'], ['students', 'jrp', 'repeat', 'otj', 'refund'])
        self.assertEqual([w['lead'] for w in roster['jrp_waiting']], [lead.id])
        self.assertEqual(self._roster(self.b2)['jrp_waiting'], [])
        self._enroll_jrp(lead)
        self.assertEqual(self._roster(self.b1)['jrp_waiting'], [])

    def test_each_seated_student_is_in_one_section(self):
        normal = self._student(self.b1)
        lead = self._jrp_lead()
        enrollment = self._enroll_jrp(lead).data
        self._confirm(type(normal).objects.get(pk=enrollment['id']), paid='5000')
        sections = {r['enrollment']: r['section'] for r in self._roster(self.b1)['seated']}
        self.assertEqual(sections, {normal.id: 'students', enrollment['id']: 'jrp'})

    def test_moving_the_lead_to_another_workspace_drops_the_batch(self):
        lead = self._jrp_lead()
        body = {'leads': [lead.id], 'workspace': 'masterclass', 'note': 'Moved'}
        response = self.client.post(f'{LEADS}transfer/', body, format='json')
        self.assertEqual(response.data['moved'], [lead.id], response.data)
        lead.refresh_from_db()
        self.assertIsNone(lead.preferred_batch)
