"""Only a follow-up's person changes it; others take it over first. Each change is in the history."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Permission
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from apps.account.models import User
from apps.branch.models import Branch
from apps.lead.models import FollowUp, Lead, LeadCall, LeadChange
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace

NEPAL = ZoneInfo('Asia/Kathmandu')
RIGHTS = [
    'view_lead', 'change_lead', 'view_followup', 'add_followup', 'change_followup', 'delete_followup',
    'view_leadcall', 'add_leadcall', 'change_leadcall',
]


class FollowUpOwnerTests(APITestCase):
    def setUp(self):
        patcher = mock.patch('apps.live.events._group_send')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.b2c = Workspace.objects.get(slug='b2c')
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.alish = self._counselor('Alish')
        self.ashok = self._counselor('Ashok')
        self.admin = User.objects.create_user(
            email='admin@fu.test', name='Admin', password='x', is_staff=True, is_superuser=True,
        )
        with use_workspace(self.b2c.id):
            self.lead = Lead.objects.create(
                full_name='Sita Rai', phone='9801113333', branch=self.branch, assigned_counselor=self.alish,
            )
            self.due = datetime(2030, 1, 6, 10, 0, tzinfo=NEPAL)
            self.followup = FollowUp.objects.create(
                lead=self.lead, assigned_to=self.alish, scheduled_at=self.due, purpose='Office visit',
                created_by=self.alish,
            )

    def _counselor(self, name):
        user = User.objects.create_user(email=f'{name.lower()}@fu.test', name=name, password='x', branch=self.branch)
        user.workspaces.set([self.b2c])
        user.user_permissions.add(*Permission.objects.filter(codename__in=RIGHTS))
        return user

    def sign_in(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
        self.client.defaults['HTTP_X_WORKSPACE'] = 'b2c'

    def url(self, suffix=''):
        return f'/api/leads/{self.lead.pk}/followups/{self.followup.pk}/{suffix}'

    def changes(self):
        with use_workspace(self.b2c.id):
            return list(LeadChange.objects.filter(lead=self.lead).order_by('pk').values_list(
                'field', 'from_value', 'to_value', 'note', 'changed_by__name',
            ))

    def fresh(self):
        return FollowUp._base_manager.get(pk=self.followup.pk)

    def test_someone_else_cannot_complete_move_cancel_or_delete_it(self):
        self.sign_in(self.ashok)
        later = (self.due + timedelta(days=1)).isoformat()
        attempts = [
            self.client.post(self.url('complete/'), {'next': 'done', 'notes': 'Came in'}, format='json'),
            self.client.patch(self.url(), {'scheduled_at': later}, format='json'),
            self.client.patch(self.url(), {'status': 'cancelled'}, format='json'),
            self.client.patch(self.url(), {'purpose': 'Discuss the fee'}, format='json'),
            self.client.delete(self.url()),
        ]
        for response in attempts:
            self.assertEqual(response.status_code, 403, response.data)
            self.assertEqual(response.data['code'], 'followup_owner_needed')
            self.assertEqual(response.data['detail'].split('.')[0], 'Alish has this follow-up')
        followup = self.fresh()
        self.assertEqual((followup.status, followup.scheduled_at, followup.purpose), ('pending', self.due, 'Office visit'))
        self.assertEqual(self.changes(), [])

    def test_admins_take_it_over_too(self):
        self.sign_in(self.admin)
        response = self.client.patch(self.url(), {'status': 'cancelled'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.fresh().status, 'pending')

    def test_take_over_then_act_with_each_step_in_the_history(self):
        self.sign_in(self.ashok)
        response = self.client.post(self.url('take-over/'))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['assigned_to'], self.ashok.pk)
        later = datetime(2030, 1, 7, 0, 0, tzinfo=NEPAL).replace(hour=23, minute=59, second=59)
        self.assertEqual(self.client.patch(self.url(), {'scheduled_at': later.isoformat()}, format='json').status_code, 200)
        self.assertEqual(self.client.patch(self.url(), {'status': 'cancelled'}, format='json').status_code, 200)
        self.assertEqual(self.client.patch(self.url(), {'status': 'pending'}, format='json').status_code, 200)
        self.assertEqual(self.client.patch(self.url(), {'purpose': 'Discuss the fee'}, format='json').status_code, 200)
        self.assertEqual(self.changes(), [
            ('fu_taken', 'Alish', 'Ashok', 'Office visit', 'Ashok'),
            ('fu_due', '6 Jan 2030, 10:00 AM', '7 Jan 2030', 'Office visit', 'Ashok'),
            ('fu_status', 'Pending', 'Cancelled', 'Office visit', 'Ashok'),
            ('fu_status', 'Cancelled', 'Pending', 'Office visit', 'Ashok'),
            ('fu_purpose', 'Office visit', 'Discuss the fee', 'Discuss the fee', 'Ashok'),
        ])
        response = self.client.post(self.url('complete/'), {'next': 'done', 'notes': 'Came in'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.fresh().status, 'completed')

        self.sign_in(self.admin)
        timeline = self.client.get(f'/api/leads/{self.lead.pk}/timeline/?kind=follow_up').data['results']
        titles = [(i['title'], i['detail'], i['by']) for i in timeline]
        self.assertIn(('Ashok took over the follow-up from Alish', 'Office visit', 'Ashok'), titles)
        self.assertIn(('Ashok moved the follow-up to 7 Jan 2030', 'Was 6 Jan 2030, 10:00 AM · Office visit', 'Ashok'), titles)
        self.assertIn(('Ashok cancelled the follow-up', 'Office visit', 'Ashok'), titles)
        self.assertIn(('Ashok reopened the follow-up', 'Office visit', 'Ashok'), titles)
        self.assertIn(('Ashok changed the follow-up purpose', 'Office visit → Discuss the fee', 'Ashok'), titles)
        # Each change row says which change it is.
        taken = next(i for i in timeline if i['title'].startswith('Ashok took over'))
        self.assertEqual(taken['after'], {'change': 'fu_taken'})
        self.assertIn(('Follow-up done', 'Came in', 'Ashok'), titles)
        # Who it was set for and when changed later, so "set" no longer says either.
        set_row = next(i for i in timeline if i['title'] == 'Follow-up set')
        self.assertEqual((set_row['detail'], set_row['by'], set_row.get('after') or {}), ('Discuss the fee', 'Alish', {}))

    def test_taking_over_in_the_same_save_is_allowed_and_recorded(self):
        self.sign_in(self.ashok)
        later = (self.due + timedelta(hours=2)).isoformat()
        response = self.client.patch(self.url(), {'assigned_to': self.ashok.pk, 'scheduled_at': later}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([c[0] for c in self.changes()], ['fu_taken', 'fu_due'])

    def test_anyone_may_hand_it_on_but_not_change_it_while_doing_so(self):
        third = self._counselor('Bina')
        self.sign_in(self.ashok)
        later = (self.due + timedelta(days=1)).isoformat()
        response = self.client.patch(self.url(), {'assigned_to': third.pk, 'scheduled_at': later}, format='json')
        self.assertEqual(response.status_code, 403)
        response = self.client.patch(self.url(), {'assigned_to': third.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.changes(), [('fu_owner', 'Alish', 'Bina', 'Office visit', 'Ashok')])
        self.sign_in(self.admin)
        timeline = self.client.get(f'/api/leads/{self.lead.pk}/timeline/?kind=follow_up').data['results']
        self.assertIn(
            ('Ashok reassigned the follow-up from Alish to Bina', 'Office visit', 'Ashok'),
            [(i['title'], i['detail'], i['by']) for i in timeline],
        )

    def test_the_person_changes_it_and_it_is_recorded(self):
        self.sign_in(self.alish)
        response = self.client.patch(self.url(), {'status': 'cancelled'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.changes(), [('fu_status', 'Pending', 'Cancelled', 'Office visit', 'Alish')])
        response = self.client.delete(self.url())
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.changes()[-1], ('fu_status', 'Cancelled', 'Deleted', 'Office visit', 'Alish'))

    def test_an_unassigned_follow_up_is_taken_over_first(self):
        FollowUp._base_manager.filter(pk=self.followup.pk).update(assigned_to=None)
        self.sign_in(self.ashok)
        response = self.client.patch(self.url(), {'status': 'cancelled'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['detail'], 'Take this follow-up over to change it.')
        self.assertEqual(self.client.post(self.url('take-over/')).status_code, 200)
        self.assertEqual(self.changes(), [('fu_taken', '', 'Ashok', 'Office visit', 'Ashok')])

    def test_taking_over_needs_the_follow_up_right(self):
        viewer = User.objects.create_user(email='viewer@fu.test', name='Viewer', password='x', branch=self.branch)
        viewer.workspaces.set([self.b2c])
        viewer.user_permissions.add(*Permission.objects.filter(codename__in=['view_lead', 'view_followup']))
        self.sign_in(viewer)
        self.assertEqual(self.client.post(self.url('take-over/')).status_code, 403)
        self.assertEqual(self.fresh().assigned_to_id, self.alish.pk)

    def test_saving_without_a_change_needs_no_take_over(self):
        self.sign_in(self.ashok)
        response = self.client.patch(self.url(), {'purpose': 'Office visit'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.changes(), [])

    def test_mine_shows_only_my_follow_ups(self):
        with use_workspace(self.b2c.id):
            FollowUp.objects.create(lead=self.lead, assigned_to=self.ashok, scheduled_at=self.due, created_by=self.ashok)
        self.sign_in(self.ashok)
        response = self.client.get('/api/followups/', {'assigned_to': self.ashok.pk})
        self.assertEqual([r['assigned_to'] for r in response.data['results']], [self.ashok.pk])
        summary = self.client.get('/api/followups/summary/', {'assigned_to': self.ashok.pk}).data
        self.assertEqual(summary['total'], 1)

    def test_editing_a_call_that_moves_its_follow_up_is_recorded(self):
        self.sign_in(self.alish)
        call = self.client.post(f'/api/leads/{self.lead.pk}/calls/', {
            'call_timestamp': timezone.now().isoformat(), 'direction': 'outbound', 'caller': 'Alish',
            'phone_number': self.lead.phone, 'next_followup_at': self.due.isoformat(), 'next_action': 'Call back',
        }, format='json')
        self.assertEqual(call.status_code, 201, call.data)
        later = (self.due + timedelta(days=2)).isoformat()
        response = self.client.patch(
            f'/api/leads/{self.lead.pk}/calls/{call.data["id"]}/', {'next_followup_at': later}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(('fu_due', '6 Jan 2030, 10:00 AM', '8 Jan 2030, 10:00 AM', 'Call back', 'Alish'), self.changes())
        self.assertTrue(LeadCall._base_manager.filter(pk=call.data['id']).exists())
