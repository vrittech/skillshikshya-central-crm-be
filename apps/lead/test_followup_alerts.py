"""Follow-ups with a day but no time, and the alert when a follow-up is missed."""
from datetime import datetime, timedelta
from unittest import mock

from django.utils import timezone

from apps.lead.followup_time import NEPAL, describe_due, is_any_time, reminder_for
from apps.lead.models import FollowUp, Notification
from apps.lead.tasks import send_missed_followup_alerts_task
from apps.lead.test_flow_leads import FlowTestCase


def nepal(*args):
    return datetime(*args, tzinfo=NEPAL)


class AnyTimeTests(FlowTestCase):
    def test_a_day_without_a_time_is_saved_at_the_end_of_it(self):
        self.assertTrue(is_any_time(nepal(2026, 12, 3, 23, 59, 59)))
        self.assertFalse(is_any_time(nepal(2026, 12, 3, 23, 59)))
        self.assertFalse(is_any_time(nepal(2026, 12, 3, 15, 0)))
        self.assertTrue(is_any_time(nepal(2026, 12, 3, 23, 59, 59).astimezone(timezone.utc)))

    def test_its_reminder_comes_that_morning(self):
        self.assertEqual(reminder_for(nepal(2026, 12, 3, 23, 59, 59)), nepal(2026, 12, 3, 9, 0))
        self.assertEqual(reminder_for(nepal(2026, 12, 3, 15, 0)), nepal(2026, 12, 3, 14, 0))

    def test_how_it_reads(self):
        self.assertEqual(describe_due(nepal(2026, 12, 3, 23, 59, 59)), '3 Dec 2026')
        self.assertEqual(describe_due(nepal(2026, 12, 3, 15, 5)), '3 Dec 2026, 3:05 PM')
        self.assertEqual(describe_due(nepal(2026, 12, 3, 11, 30)), '3 Dec 2026, 11:30 AM')

    def test_a_follow_up_can_be_set_for_a_day_with_no_time(self):
        me = self._as(self._user('Counselor', name='Mina'))
        lead = self._lead(self.ktm, assigned_counselor=me)
        response = self.client.post(f'/api/leads/{lead.id}/followups/', {
            'scheduled_at': '2026-12-20T23:59:59+05:45', 'assigned_to': me.id, 'purpose': 'Fee plan',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(is_any_time(FollowUp.objects.get().scheduled_at))

    def test_a_calls_next_follow_up_with_no_time_is_reminded_that_morning(self):
        me = self._as(self._user('Counselor', name='Mina'))
        lead = self._lead(self.ktm, assigned_counselor=me)
        day = nepal(2026, 12, 20, 23, 59, 59)
        response = self.client.post(f'/api/leads/{lead.id}/calls/', {
            'call_timestamp': self._now().isoformat(), 'caller': 'Mina', 'phone_number': lead.phone,
            'next_followup_at': day.isoformat(),
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        followup = FollowUp.objects.get()
        self.assertEqual((followup.scheduled_at, followup.reminder_at), (day, nepal(2026, 12, 20, 9, 0)))


class RescheduleTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.me = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.me)
        response = self.client.post(f'/api/leads/{self.lead.id}/followups/', {
            'scheduled_at': '2026-12-20T15:00:00+05:45', 'reminder_at': '2026-12-20T14:00:00+05:45',
            'assigned_to': self.me.id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.followup = FollowUp.objects.get()
        FollowUp.objects.filter(pk=self.followup.pk).update(reminder_sent=True)

    def _patch(self, body):
        response = self.client.patch(f'/api/leads/{self.lead.id}/followups/{self.followup.id}/', body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return FollowUp.objects.get(pk=self.followup.pk)

    def test_a_moved_follow_up_is_reminded_again(self):
        followup = self._patch({'scheduled_at': '2026-12-22T11:00:00+05:45'})
        self.assertEqual(followup.reminder_at, nepal(2026, 12, 22, 10, 0))
        self.assertFalse(followup.reminder_sent)

    def test_moved_to_a_day_with_no_time_it_is_reminded_that_morning(self):
        followup = self._patch({'scheduled_at': '2026-12-22T23:59:59+05:45'})
        self.assertEqual(followup.reminder_at, nepal(2026, 12, 22, 9, 0))

    def test_completing_it_leaves_the_reminder_alone(self):
        followup = self._patch({'status': 'completed', 'completed_at': self._now().isoformat(), 'notes': 'Paid'})
        self.assertEqual((followup.status, followup.notes), ('completed', 'Paid'))
        self.assertTrue(followup.reminder_sent)


class MissedFollowUpAlertTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.mina = self._user('Counselor', name='Mina')
        self.lead = self._lead(self.ktm, full_name='Hari Gurung', assigned_counselor=self.mina)

    def _followup(self, ago, **extra):
        extra.setdefault('assigned_to', self.mina)
        return FollowUp.objects.create(
            lead=self.lead, branch=self.ktm, scheduled_at=timezone.now() - ago, **extra,
        )

    def _alerts(self):
        return list(Notification.objects.filter(kind=Notification.Kind.FOLLOWUP_MISSED))

    def test_a_follow_up_still_open_after_its_time_alerts_its_owner_once(self):
        fup = self._followup(timedelta(minutes=20), purpose='Send the fee plan')
        self.assertEqual(send_missed_followup_alerts_task(), 1)
        [alert] = self._alerts()
        self.assertEqual(
            (alert.recipient, alert.title, alert.link),
            (self.mina, 'Missed follow-up', f'/follow-ups?followup={fup.pk}&lead={self.lead.id}'),
        )
        self.assertIn('Hari Gurung', alert.message)
        self.assertIn('(Send the fee plan)', alert.message)
        self.assertEqual(send_missed_followup_alerts_task(), 0)
        self.assertEqual(len(self._alerts()), 1)

    def test_not_before_15_minutes_and_not_for_old_or_closed_ones(self):
        self._followup(timedelta(minutes=5))
        self._followup(timedelta(days=3))
        self._followup(timedelta(hours=2), status=FollowUp.Status.COMPLETED)
        self._followup(timedelta(hours=2), status=FollowUp.Status.CANCELLED)
        self.assertEqual(send_missed_followup_alerts_task(), 0)
        self.assertEqual(self._alerts(), [])

    def test_moving_it_to_a_new_time_can_alert_again(self):
        followup = self._followup(timedelta(minutes=30))
        send_missed_followup_alerts_task()
        followup.scheduled_at = timezone.now() - timedelta(minutes=16)
        followup.save()
        self.assertEqual(send_missed_followup_alerts_task(), 1)
        self.assertEqual(len(self._alerts()), 2)

    def test_with_no_owner_it_goes_to_the_counselor(self):
        self._followup(timedelta(minutes=20), assigned_to=None)
        send_missed_followup_alerts_task()
        self.assertEqual(self._alerts()[0].recipient, self.mina)

    def test_a_day_with_no_time_is_missed_only_once_the_day_is_over(self):
        FollowUp.objects.create(
            lead=self.lead, branch=self.ktm, assigned_to=self.mina, scheduled_at=nepal(2026, 12, 3, 23, 59, 59),
        )
        for at, alerts in [
            (nepal(2026, 12, 3, 22, 0), 0),
            (nepal(2026, 12, 4, 0, 10), 0),
            (nepal(2026, 12, 4, 0, 20), 1),
        ]:
            with mock.patch('apps.lead.tasks.timezone.now', return_value=at):
                self.assertEqual(send_missed_followup_alerts_task(), alerts, at)
        self.assertIn('was due 3 Dec 2026.', self._alerts()[0].message)

    def test_the_reminder_is_marked_as_a_reminder(self):
        from apps.lead.tasks import send_followup_reminders_task

        self._followup(timedelta(hours=-1), reminder_at=timezone.now() - timedelta(minutes=1))
        send_followup_reminders_task()
        reminders = Notification.objects.filter(kind=Notification.Kind.FOLLOWUP_REMINDER)
        self.assertEqual([n.title for n in reminders], ['Follow-up Reminder'])
