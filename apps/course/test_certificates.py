"""Mark a shift or the batch complete: its students are completed and get a certificate."""
from datetime import time

from django.test import override_settings

from apps.course import certificates
from apps.course.models import Batch, BatchShift, Certificate
from apps.course.test_flow_batches import FlowBase
from apps.global_config.models import EmailLog


@override_settings(FRONTEND_URL='https://crm.test')
class CertificateTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.morning = Batch.objects.create(name='Morning', start_time=time(7), end_time=time(9))
        self.evening = Batch.objects.create(name='Evening', start_time=time(17), end_time=time(19))
        self.batch = self._batch('Python 14', seats=5)
        self._ok(self.client.patch(
            self._batch_url(self.batch), {'shift_ids': [self.morning.id, self.evening.id]}, format='json',
        ))
        self.batch.refresh_from_db()
        self.m, self.e = (BatchShift.objects.get(course_batch=self.batch, shift=s) for s in (self.morning, self.evening))

    def _student_in(self, shift):
        enrollment = self._enroll(self.batch)
        self._ok(self.client.patch(self._url(enrollment), {'shift': shift.id}, format='json'))
        self._ok(self._confirm(enrollment))
        enrollment.refresh_from_db()
        return enrollment

    def _shift_action(self, shift, action, reason='Course over'):
        return self.client.post(
            self._batch_url(self.batch, f'shifts/{shift.id}/{action}/'), {'reason': reason}, format='json',
        )

    def test_certificate_text_is_escaped_with_bold(self):
        self.assertEqual(
            certificates.about_html('With **120 hours** of <b>training</b>.'),
            'With <strong>120 hours</strong> of &lt;b&gt;training&lt;/b&gt;.',
        )
        self.assertEqual(certificates.about_html(''), '')

    def test_certificate_shows_the_course_text(self):
        course = self.batch.course
        course.certificate_text = 'With **150 hours** of training over **2.5 months**, the recipient is equipped.'
        course.save()
        student = self._student_in(self.e)
        self._ok(self._shift_action(self.e, 'complete'))
        html = certificates.certificate_html(Certificate.objects.get(enrollment=student))
        self.assertIn('the <strong>', html)
        self.assertIn('With <strong>150 hours</strong> of training over <strong>2.5 months</strong>', html)
        self.assertIn('certificate_assets/leaf.jpg', html)
        self.assertIn('certificate_assets/Outfit-400.ttf', html)

        course.certificate_text = ''
        course.save()
        html = certificates.certificate_html(Certificate.objects.get(enrollment=student))
        self.assertNotIn('150 hours', html)
        self.assertTrue(certificates.certificate_pdf(Certificate.objects.get(enrollment=student)).startswith(b'%PDF'))

    def test_give_by_hand_emails_and_keeps_the_enrollment(self):
        student = self._student_in(self.m)
        status = student.status
        given = self.client.post('/api/certificates/give/', {'course_batch': self.batch.id, 'enrollments': [student.id]}, format='json')
        self.assertEqual(given.status_code, 201, given.data)
        self.assertEqual((len(given.data['given']), given.data['had']), (1, 0))
        cert = Certificate.objects.get(enrollment=student)
        self.assertEqual(cert.batch_shift_id, self.m.id)
        self.assertEqual(EmailLog.objects.filter(kind=EmailLog.Kind.CERTIFICATE).count(), 1)
        student.refresh_from_db()
        self.assertEqual(student.status, status)

        again = self.client.post('/api/certificates/give/', {'course_batch': self.batch.id, 'enrollments': [student.id]}, format='json')
        self.assertEqual((again.status_code, len(again.data['given']), again.data['had']), (201, 0, 1))
        self.assertEqual(Certificate.objects.count(), 1)

        # Completing the shift later doesn't give a second one.
        self._ok(self._shift_action(self.m, 'complete'))
        self.assertEqual(Certificate.objects.filter(enrollment=student).count(), 1)

    def test_give_only_to_students_sitting_in_the_batch(self):
        other = self._batch('Python 15', seats=5)
        elsewhere = self._enroll(other)
        self._ok(self._confirm(elsewhere))
        refused = self.client.post('/api/certificates/give/', {'course_batch': self.batch.id, 'enrollments': [elsewhere.id]}, format='json')
        self.assertEqual(refused.status_code, 400)
        self.assertIn('sitting in this batch', refused.data['detail'])
        self.assertFalse(Certificate.objects.exists())
        empty = self.client.post('/api/certificates/give/', {'course_batch': self.batch.id, 'enrollments': []}, format='json')
        self.assertEqual(empty.status_code, 400)

    def test_cancel_one_and_filter_by_status(self):
        a, b = self._student_in(self.m), self._student_in(self.e)
        self.client.post('/api/certificates/give/', {'course_batch': self.batch.id, 'enrollments': [a.id, b.id]}, format='json')
        cert = Certificate.objects.get(enrollment=a)
        blank = self.client.post(f'/api/certificates/{cert.id}/cancel/', {'reason': ' '}, format='json')
        self.assertEqual(blank.status_code, 400)
        done = self.client.post(f'/api/certificates/{cert.id}/cancel/', {'reason': 'Given by mistake'}, format='json')
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(done.data['cancel_reason'], 'Given by mistake')
        twice = self.client.post(f'/api/certificates/{cert.id}/cancel/', {'reason': 'Again'}, format='json')
        self.assertEqual(twice.status_code, 400)
        valid = self._ok(self.client.get('/api/certificates/?status=valid'))['results']
        cancelled = self._ok(self.client.get('/api/certificates/?status=cancelled'))['results']
        self.assertEqual([r['enrollment'] for r in valid], [b.id])
        self.assertEqual([r['enrollment'] for r in cancelled], [a.id])
        sent = self.client.post(f'/api/certificates/{cert.id}/send/')
        self.assertEqual(sent.status_code, 400)

    def test_initials_and_numbers(self):
        self.assertEqual(certificates.initials('Full Stack MERN'), 'FSM')
        self.assertEqual(certificates.initials('UI/UX design for 2026 beginners'), 'UUDF')
        self.assertEqual(certificates.initials('---'), 'SS')
        self.assertEqual(certificates.next_number('Full Stack MERN', 2026), 'FSM260001')

    def test_completing_a_shift_completes_its_students_and_gives_certificates(self):
        morning = self._student_in(self.m)
        evening = self._student_in(self.e)
        self._refused(self._shift_action(self.m, 'complete', reason=''), 'reason')
        data = self._ok(self._shift_action(self.m, 'complete'))
        shifts = {s['name']: s for s in data['shifts']}
        self.assertIsNotNone(shifts['Morning']['completed_at'])
        self.assertIsNone(shifts['Evening']['completed_at'])
        morning.refresh_from_db()
        evening.refresh_from_db()
        self.assertEqual(morning.status, 'completed')
        self.assertIn(evening.status, ('confirmed', 'active'))
        cert = Certificate.objects.get()
        self.assertEqual((cert.enrollment_id, cert.batch_shift_id), (morning.id, self.m.id))
        prefix = certificates.initials(self.batch.course.name)
        self.assertRegex(cert.number, rf'^{prefix}\d{{6}}$')
        log = EmailLog.objects.get(kind=EmailLog.Kind.CERTIFICATE)
        self.assertEqual(log.certificate_id, cert.id)
        self.assertIn(cert.number, log.body_html)
        self._refused(self._shift_action(self.m, 'complete'), 'already completed')

    def test_a_completed_shift_takes_no_one_new(self):
        self._ok(self._shift_action(self.m, 'complete'))
        enrollment = self._enroll(self.batch)
        response = self.client.patch(self._url(enrollment), {'shift': self.m.id}, format='json')
        if response.status_code == 200:
            self._refused(self._confirm(enrollment), 'completed')
        else:
            self.assertEqual(response.status_code, 400)

    def test_reopening_a_shift_puts_students_back_and_cancels_certificates(self):
        morning = self._student_in(self.m)
        before = morning.status
        self._ok(self._shift_action(self.m, 'complete'))
        self._ok(self._shift_action(self.m, 'reopen', reason='Marked by mistake'))
        morning.refresh_from_db()
        self.assertEqual(morning.status, before)
        cert = Certificate.objects.get()
        self.assertIsNotNone(cert.cancelled_at)
        self.assertIn('Marked by mistake', cert.cancel_reason)
        public = self.client.get(f'/api/public/certificates/{cert.number}/')
        self.assertEqual(public.data['status'], 'cancelled')
        # Completing again gives a new certificate with a new number.
        self._ok(self._shift_action(self.m, 'complete'))
        self.assertEqual(Certificate.objects.filter(cancelled_at__isnull=True).count(), 1)
        self.assertEqual(Certificate.objects.count(), 2)

    def test_closing_the_batch_completes_the_rest_and_gives_certificates(self):
        morning = self._student_in(self.m)
        evening = self._student_in(self.e)
        self._ok(self._shift_action(self.m, 'complete'))
        self._ok(self._close(self.batch, close_anyway=True))
        self.assertEqual(
            sorted(Certificate.objects.values_list('enrollment_id', flat=True)), sorted([morning.id, evening.id]),
        )
        self.assertFalse(BatchShift.objects.filter(course_batch=self.batch, completed_at__isnull=True).exists())
        self._refused(self._shift_action(self.e, 'reopen'), 'Reopen the batch first')
        self._ok(self._reopen(self.batch))
        evening.refresh_from_db()
        morning.refresh_from_db()
        self.assertIn(evening.status, ('confirmed', 'active'))
        self.assertEqual(morning.status, 'completed')  # completed by its shift, before the close
        live = Certificate.objects.filter(cancelled_at__isnull=True)
        self.assertEqual(list(live.values_list('enrollment_id', flat=True)), [morning.id])
        self.m.refresh_from_db()
        self.e.refresh_from_db()
        self.assertIsNotNone(self.m.completed_at)
        self.assertIsNone(self.e.completed_at)

    def test_certificate_list_pdf_send_and_public_check(self):
        student = self._student_in(self.e)
        self._ok(self._shift_action(self.e, 'complete'))
        rows = self._ok(self.client.get(f'/api/certificates/?enrollment={student.id}'))['results']
        self.assertEqual(len(rows), 1)
        cert = rows[0]
        self.assertEqual(cert['verify_link'], f"https://skillshikshya.com/verify-certificates/{cert['number']}")
        html = certificates.certificate_html(Certificate.objects.get())
        self.assertIn(cert['number'], html)
        self.assertIn(cert['student_name'], html)
        sent = self.client.post(f"/api/certificates/{cert['id']}/send/")
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertEqual(EmailLog.objects.filter(kind=EmailLog.Kind.CERTIFICATE).count(), 2)
        self.client.logout()
        public = self.client.get(f"/api/public/certificates/{cert['number'].lower()}/")
        self.assertEqual(public.status_code, 200)
        self.assertEqual((public.data['status'], public.data['student_name']), ('valid', cert['student_name']))
        self.assertEqual(self.client.get('/api/public/certificates/NOPE0001/').status_code, 404)

    def test_marking_complete_needs_the_right(self):
        counselor = self._user('Counselor')
        self._as(counselor)
        self.assertEqual(self._shift_action(self.m, 'complete').status_code, 403)
