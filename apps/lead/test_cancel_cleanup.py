"""Cancelling an enrollment can void its money; a cancelled student leaves the
Students list; a test lead with nothing that counts can be deleted forever."""
from datetime import date

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.course.models import Course
from apps.invoices.models import Invoice
from apps.invoices.services import create_invoice
from apps.lead.models import (
    Adjustment, Enrollment, EnrollmentHistory, FollowUp, Lead, LeadChange, OnlinePayment, Payment,
    PaymentChange, TeamsLicence,
)
from apps.student.models import Student

User = get_user_model()


class CancelCleanupBase(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='cleanup@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.course = Course.objects.create(name='Python', full_amount=30000)
        self.lead = Lead.objects.create(
            full_name='Test Lead', phone='9800000900', is_converted=True, converted_at=timezone.now(),
        )
        self.student = Student.objects.create(full_name='Test Lead', phone='9800000900', lead=self.lead)
        self.enrollment = Enrollment.objects.create(
            lead=self.lead, student=self.student, course=self.course, enrollment_date=date.today(),
            listed_fee=30000, agreed_amount=30000, status='active',
        )
        self.fee_invoice = create_invoice(self.enrollment, Invoice.Type.ENROLLMENT, 30000)
        self.payment = self._pay(10000)

    def _pay(self, amount, pay_status=Payment.Status.SUCCESSFUL):
        payment = Payment.objects.create(
            enrollment=self.enrollment, amount=amount, payment_date=timezone.now(),
            payment_method='cash', status=pay_status,
        )
        create_invoice(self.enrollment, Invoice.Type.PAYMENT, amount, payment=payment)
        return payment

    def _cancel(self, **extra):
        return self.client.post(
            f'/api/leads/{self.lead.id}/enrollments/{self.enrollment.id}/cancel/',
            {'reason': 'Test lead', **extra}, format='json',
        )

    def _student_ids_listed(self):
        response = self.client.get('/api/students/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = response.data['results'] if isinstance(response.data, dict) else response.data
        return {row['id'] for row in rows}


class CancelVoidsMoneyTests(CancelCleanupBase):
    def test_cancel_with_void_payments_voids_payments_receipts_and_fee_invoice(self):
        pending = self._pay(5000, pay_status=Payment.Status.PENDING)
        response = self._cancel(void_payments=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            set(Payment.objects.filter(enrollment=self.enrollment).values_list('status', flat=True)),
            {Payment.Status.VOIDED},
        )
        self.payment.refresh_from_db()
        self.assertTrue(self.payment.void_reason.startswith('Enrollment cancelled: Test lead'))
        pending.refresh_from_db()
        self.assertEqual(pending.status, Payment.Status.VOIDED)
        self.assertFalse(Invoice.objects.filter(enrollment=self.enrollment, status=Invoice.Status.ACTIVE).exists())
        self.assertEqual(Invoice.objects.filter(enrollment=self.enrollment).count(), 3)
        actions = list(self.enrollment.history.values_list('action', flat=True))
        self.assertIn('cancel', actions)
        self.assertEqual(actions.count('void_payment'), 2)

    def test_cancel_without_the_choice_keeps_the_money(self):
        response = self._cancel()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESSFUL)
        self.assertEqual(Invoice.objects.filter(enrollment=self.enrollment, status=Invoice.Status.ACTIVE).count(), 2)

    def test_keep_payments_false_string_keeps_the_money(self):
        self._cancel(void_payments='false')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESSFUL)

    def test_refund_larger_than_what_stays_paid_refuses_the_whole_cancel(self):
        Adjustment.objects.create(
            enrollment=self.enrollment, kind=Adjustment.Kind.REFUND, amount=4000, reason='Part back',
            created_by=self.admin,
        )
        response = self._cancel(void_payments=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.status, 'active')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESSFUL)


class ConvertedFollowsLiveEnrollmentsTests(CancelCleanupBase):
    def test_lead_is_not_converted_once_nothing_is_live(self):
        self._cancel()
        self.lead.refresh_from_db()
        self.assertFalse(self.lead.is_converted)
        self.assertIsNone(self.lead.converted_at)

    def test_lead_stays_converted_while_another_enrollment_is_live(self):
        Enrollment.objects.create(
            lead=self.lead, student=self.student, course=self.course, enrollment_date=date.today(),
            listed_fee=30000, agreed_amount=30000, status='active',
        )
        self._cancel()
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.is_converted)

    def test_reinstate_converts_again(self):
        self._cancel()
        response = self.client.post(
            f'/api/leads/{self.lead.id}/enrollments/{self.enrollment.id}/reinstate/',
            {'reason': 'Came back'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.is_converted)
        self.assertIsNotNone(self.lead.converted_at)


class StudentsListTests(CancelCleanupBase):
    def test_student_with_only_cancelled_enrollments_leaves_the_list(self):
        self.assertIn(self.student.id, self._student_ids_listed())
        self._cancel(void_payments=True)
        self.assertNotIn(self.student.id, self._student_ids_listed())
        # The record stays and can still be opened.
        self.assertEqual(self.client.get(f'/api/students/{self.student.id}/').status_code, status.HTTP_200_OK)

    def test_student_whose_lead_is_in_the_recycle_bin_leaves_the_list(self):
        Lead._base_manager.filter(pk=self.lead.pk).update(is_deleted=True)
        self.assertNotIn(self.student.id, self._student_ids_listed())
        Lead._base_manager.filter(pk=self.lead.pk).update(is_deleted=False)
        self.assertIn(self.student.id, self._student_ids_listed())

    def test_reinstate_brings_the_student_back(self):
        self._cancel()
        self.client.post(
            f'/api/leads/{self.lead.id}/enrollments/{self.enrollment.id}/reinstate/',
            {'reason': 'Came back'}, format='json',
        )
        self.assertIn(self.student.id, self._student_ids_listed())

    def test_hand_added_student_without_enrollments_is_listed(self):
        hand_added = Student.objects.create(full_name='Walk In', phone='9800000999')
        self.assertIn(hand_added.id, self._student_ids_listed())


class DeleteForeverTests(CancelCleanupBase):
    def _purge(self):
        return self.client.post(f'/api/leads/{self.lead.id}/purge/')

    def test_cancelled_and_voided_test_lead_goes_with_everything_under_it(self):
        FollowUp.objects.create(lead=self.lead, enrollment=self.enrollment, scheduled_at=timezone.now())
        self._cancel(void_payments=True)
        Lead._base_manager.filter(pk=self.lead.pk).update(is_deleted=True)
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.data)
        self.assertFalse(Lead._base_manager.filter(pk=self.lead.pk).exists())
        self.assertFalse(Enrollment._base_manager.filter(pk=self.enrollment.pk).exists())
        self.assertFalse(Payment._base_manager.filter(enrollment_id=self.enrollment.pk).exists())
        self.assertFalse(Invoice._base_manager.filter(enrollment_id=self.enrollment.pk).exists())
        self.assertFalse(EnrollmentHistory._base_manager.filter(enrollment_id=self.enrollment.pk).exists())
        self.assertFalse(LeadChange._base_manager.filter(lead_id=self.lead.pk).exists())
        self.assertFalse(Student._base_manager.filter(pk=self.student.pk).exists())

    def test_purge_removes_correction_after_its_payment_was_deleted(self):
        change = PaymentChange._base_manager.create(
            workspace_id=self.enrollment.course.workspace_id,
            payment=self.payment,
            payment_snapshot={
                'payment': self.payment.pk, 'enrollment': self.enrollment.pk, 'lead': self.lead.pk,
            },
            before={'amount': '10000.00'}, after={'amount': '11000.00'},
            reason='Correct the amount', requested_by=self.admin,
        )
        from apps.lead.hard_delete import delete_payment

        delete_payment(self.payment, reason='Duplicate payment', user=self.admin)
        change.refresh_from_db()
        self.assertIsNone(change.payment_id)
        self.assertTrue(PaymentChange._base_manager.filter(
            payment_snapshot__enrollment__in={self.enrollment.pk},
        ).exists())

        self._cancel()
        Lead._base_manager.filter(pk=self.lead.pk).update(is_deleted=True)
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT, response.data)
        self.assertFalse(PaymentChange._base_manager.filter(pk=change.pk).exists())

    def test_live_enrollment_is_refused(self):
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('money records', response.data['detail'])
        self.assertTrue(Enrollment._base_manager.filter(pk=self.enrollment.pk).exists())

    def test_cancelled_but_payments_kept_is_refused(self):
        self._cancel()
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('money records', response.data['detail'])
        self.assertTrue(Payment._base_manager.filter(pk=self.payment.pk).exists())

    def test_refund_is_refused(self):
        self._cancel(void_payments=True)
        # Cancel refuses to void under a refund, so this only comes from older data.
        Adjustment._base_manager.bulk_create([Adjustment(
            enrollment=self.enrollment, kind=Adjustment.Kind.REFUND, amount=1000, reason='Old refund',
            created_by=self.admin,
        )])
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('refund', response.data['detail'])

    def test_online_payment_is_refused(self):
        self._cancel(void_payments=True)
        OnlinePayment._base_manager.create(
            enrollment=self.enrollment, prn='TEST-PRN-1', amount=1000, status=OnlinePayment.Status.PAID,
        )
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('online', response.data['detail'])

    def _licence(self, **extra):
        return TeamsLicence._base_manager.bulk_create([TeamsLicence(
            enrollment=self.enrollment, account='test@school.example', assigned_by=self.admin, **extra,
        )])[0]

    def test_teams_licence_in_use_is_refused(self):
        self._licence()
        self._cancel(void_payments=True)
        response = self._purge()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Teams licence', response.data['detail'])

    def test_freed_teams_licence_goes_with_the_lead(self):
        self._licence(released_at=timezone.now(), released_by=self.admin, release_reason='Cancelled')
        self._cancel(void_payments=True)
        self.assertEqual(self._purge().status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(TeamsLicence._base_manager.filter(enrollment_id=self.enrollment.pk).exists())

    def test_student_used_by_another_lead_stays(self):
        other = Lead.objects.create(full_name='Other', phone='9800000901')
        Enrollment.objects.create(
            lead=other, student=self.student, course=self.course, enrollment_date=date.today(),
            listed_fee=30000, agreed_amount=30000, status='active',
        )
        self._cancel(void_payments=True)
        self.assertEqual(self._purge().status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(Student._base_manager.filter(pk=self.student.pk).exists())

    def test_only_staff_can_delete_forever(self):
        self._cancel(void_payments=True)
        clerk = User.objects.create_user(email='clerk@test.com', name='Clerk', password='pass')
        self.client.force_authenticate(clerk)
        response = self._purge()
        self.assertIn(response.status_code, (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND))
        self.assertTrue(Lead._base_manager.filter(pk=self.lead.pk).exists())
