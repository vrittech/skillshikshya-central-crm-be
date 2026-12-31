"""clear_test_data: everything goes except users, setup and the website leads."""
from datetime import date
from io import StringIO

from django.core.management import call_command
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.branch.models import Branch
from apps.course.models import Batch, Course, CourseBatch
from apps.invoices.models import Invoice
from apps.lead.enquiries import add_enquiry
from apps.lead.models import (
    Enrollment, EnrollmentHistory, FollowUp, Installment, Lead, LeadCall, LeadCourseInterest,
    LeadSource, Notification, Payment, PaymentPlan,
)
from apps.student.models import Student


class ClearTestDataTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            email='clear@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.branch = Branch.objects.create(name='Sankhamul', code='KTM')
        self.course = Course.objects.create(name='Python', full_amount=10000)
        website = LeadSource.objects.create(name='Website')
        walk_in = LeadSource.objects.create(name='Walk-in')

        self.from_site = Lead.objects.create(full_name='Sita Web', phone='9800000401', source=website,
                                             branch=self.branch)
        add_enquiry(self.from_site, course=self.course)
        LeadCall.objects.create(lead=self.from_site, branch=self.branch, call_timestamp='2026-11-30T05:00:00Z')
        self.site_sale = self._sell(self.from_site)

        # Already in the CRM, then enquired again on the website.
        self.enquired = Lead.objects.create(full_name='Hari Again', phone='9800000402', source=walk_in,
                                            branch=self.branch)
        add_enquiry(self.enquired, course=self.course, source=website)

        self.deleted = Lead.objects.create(full_name='Spam', phone='9800000403', source=website,
                                           is_deleted=True, branch=self.branch)
        self.test_lead = Lead.objects.create(full_name='Test Person', phone='9800000404', source=walk_in,
                                             branch=self.branch)
        add_enquiry(self.test_lead, course=self.course)
        self.test_sale = self._sell(self.test_lead)
        FollowUp.objects.create(lead=self.test_lead, enrollment=self.test_sale, assigned_to=self.admin,
                                branch=self.branch,
                                scheduled_at='2026-12-01T10:00:00Z')
        Notification.objects.create(recipient=self.admin, title='Hello', message='x')

        self.used = CourseBatch.objects.create(name='Python Dec', course=self.course, capacity=20,
                                               batch=Batch.objects.create(name='Morning'))
        self.unused = CourseBatch.objects.create(name='Python Jan', course=self.course, capacity=20,
                                                 batch=Batch.objects.create(name='Evening'))
        Enrollment.objects.filter(pk=self.site_sale.pk).update(batch=self.used, current_batch=self.used)

    def _sell(self, lead):
        """A confirmed sale with a first payment, a due date and a student."""
        response = self.client.post(f'/api/leads/{lead.id}/enrollments/', {
            'course': self.course.id, 'enrollment_date': str(date.today()),
            'listed_fee': '10000', 'agreed_amount': '10000',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        url = f'/api/leads/{lead.id}/enrollments/{response.data["id"]}/confirm/'
        response = self.client.post(url, {
            'first_payment': {'amount': '4000', 'payment_method': 'cash'},
            'due_dates': [{'due_on': str(date.today()), 'amount': '10000'}],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return Enrollment.objects.get(lead=lead)

    def run_command(self, *args):
        out = StringIO()
        call_command('clear_test_data', *args, stdout=out)
        return out.getvalue()

    def test_without_confirm_nothing_goes(self):
        before = (Lead.objects.count(), Enrollment.objects.count(), Payment.objects.count())
        out = self.run_command()
        self.assertIn('Keeping 2 website leads', out)
        self.assertIn('Sita Web', out)
        self.assertIn('website enquiry', out)
        self.assertIn('Nothing was removed', out)
        self.assertEqual((Lead.objects.count(), Enrollment.objects.count(), Payment.objects.count()), before)

    def test_keeps_users_setup_and_website_leads(self):
        self.assertTrue(Student.objects.filter(lead=self.test_lead).exists())
        out = self.run_command('--confirm')
        self.assertIn('2 website leads kept', out)

        self.assertEqual(set(Lead.objects.values_list('pk', flat=True)), {self.from_site.pk, self.enquired.pk})
        # A website lead keeps what belongs to it, sale and all.
        self.assertTrue(LeadCall.objects.filter(lead=self.from_site).exists())
        self.assertEqual(LeadCourseInterest.objects.filter(lead=self.from_site).count(), 1)
        self.assertEqual(list(Enrollment.objects.values_list('pk', flat=True)), [self.site_sale.pk])
        self.assertTrue(Payment.objects.filter(enrollment=self.site_sale).exists())
        self.assertTrue(PaymentPlan.objects.filter(enrollment=self.site_sale).exists())
        self.assertTrue(Student.objects.filter(lead=self.from_site).exists())

        # The test lead's sale and everything under it are gone.
        for model in (Payment, PaymentPlan, EnrollmentHistory, Invoice):
            self.assertFalse(model.objects.filter(enrollment=self.test_sale.pk).exists(), model.__name__)
        self.assertFalse(Installment.objects.filter(plan__enrollment=self.test_sale.pk).exists())
        self.assertFalse(Student.objects.filter(lead_id=self.test_lead.pk).exists())
        self.assertFalse(Student.objects.filter(lead__isnull=True).exists())
        self.assertFalse(FollowUp.objects.exists())
        self.assertFalse(Notification.objects.exists())

        # Users and setup stay; batches stay unless asked.
        self.assertTrue(User.objects.filter(pk=self.admin.pk).exists())
        # (Every workspace also has the Online counseling source from migration 0056.)
        self.assertEqual(LeadSource.objects.exclude(name='Online counseling').count(), 2)
        self.assertTrue(Course.objects.filter(pk=self.course.pk).exists())
        self.assertEqual(CourseBatch.objects.count(), 2)

    def test_course_batches_too_except_those_in_use(self):
        self.run_command('--confirm', '--batches')
        self.assertEqual(list(CourseBatch.objects.values_list('pk', flat=True)), [self.used.pk])
        # Shifts are setup: they stay, used or not.
        self.assertEqual(list(Batch.objects.values_list('name', flat=True)), ['Evening', 'Morning'])

    def test_twice_is_harmless(self):
        self.run_command('--confirm')
        out = self.run_command('--confirm')
        self.assertIn('2 website leads kept', out)
        self.assertEqual(Lead.objects.count(), 2)
