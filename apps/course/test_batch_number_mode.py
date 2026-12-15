"""A batch's number (typed by the team, shown in place of the generated ID) and
its learning mode (Settings › Learning modes)."""
from datetime import timedelta

from apps.course.models import CourseBatch
from apps.course.test_flow_batches import FlowBase
from apps.lead.models import LearningMode


class BatchNumberAndModeTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.physical = LearningMode.objects.create(name='Physical')
        self.online = LearningMode.objects.create(name='Online')
        self.hybrid = LearningMode.objects.create(name='Hybrid')

    def _post(self, **extra):
        body = {
            'name': 'Morning', 'course': self.python.id, 'capacity': 10, 'status': 'upcoming', 'batch': None,
            'start_date': (self.today + timedelta(days=5)).isoformat(), **extra,
        }
        return self.client.post('/api/course-batches/', body, format='json')

    def test_the_batch_number_is_shown_in_place_of_the_generated_id(self):
        made = self._post(batch_number='  12 ', learning_mode=self.hybrid.id)
        self.assertEqual(made.status_code, 201, made.data)
        self.assertEqual((made.data['batch_number'], made.data['code']), ('12', '12'))
        self.assertNotIn(made.data['coursebatch_id'], ('', '12'))
        self.assertEqual(str(CourseBatch.objects.get(pk=made.data['id'])), '12')
        found = self.client.get('/api/course-batches/', {'search': '12'}).data['results']
        self.assertEqual([b['id'] for b in found], [made.data['id']])

    def test_without_a_number_the_generated_id_shows(self):
        made = self._post()
        self.assertEqual(made.status_code, 201, made.data)
        self.assertEqual(made.data['code'], made.data['coursebatch_id'])

    def test_a_number_is_used_once_per_course(self):
        self.assertEqual(self._post(batch_number='12').status_code, 201)
        again = self._post(batch_number='12')
        self.assertEqual(again.status_code, 400)
        self.assertIn('batch_number', again.data)
        self.assertEqual(self._post(batch_number='12', course=self.java.id).status_code, 201)

    def test_the_learning_mode_comes_from_settings(self):
        made = self._post(learning_mode=self.hybrid.id)
        self.assertEqual(made.status_code, 201, made.data)
        self.assertEqual((made.data['learning_mode'], made.data['mode_display'], made.data['mode']),
                         (self.hybrid.id, 'Hybrid', 'physical'))
        moved = self.client.patch(f"/api/course-batches/{made.data['id']}/", {'learning_mode': self.online.id},
                                  format='json')
        self.assertEqual(moved.status_code, 200, moved.data)
        self.assertEqual((moved.data['mode_display'], moved.data['mode']), ('Online', 'online'))

    def test_a_switched_off_mode_cannot_be_picked_but_a_batch_keeps_its_own(self):
        made = self._post(learning_mode=self.hybrid.id)
        LearningMode.objects.filter(pk=self.hybrid.pk).update(is_active=False)
        self.assertEqual(self._post(learning_mode=self.hybrid.id).status_code, 400)
        kept = self.client.patch(f"/api/course-batches/{made.data['id']}/",
                                 {'learning_mode': self.hybrid.id, 'capacity': 12}, format='json')
        self.assertEqual(kept.status_code, 200, kept.data)

    def test_a_batch_without_a_learning_mode_shows_its_old_mode(self):
        made = self._post()
        self.assertEqual((made.data['learning_mode'], made.data['mode_display']), (None, 'Physical'))
