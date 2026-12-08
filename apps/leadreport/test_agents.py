"""Agent sales: who sold each enrollment, and the Agents report built on it."""
from datetime import timedelta
from calendar import monthrange

from django.contrib.auth.models import Group
from django.utils import timezone

from apps.global_config.testing import give_rights
from apps.lead.models import Enrollment, EnrollmentHistory, Lead
from apps.lead.test_flow_money import MoneyFlowBase, User


class AgentBase(MoneyFlowBase):
    def setUp(self):
        super().setUp()
        self.asha = self.agent('Asha')
        self.bikash = self.agent('Bikash')

    def agent(self, name, branch=None, **extra):
        user = User.objects.create_user(
            email=f'{name.lower()}@test.com', name=name, password='pass',
            branch=branch or self.ktm, **extra,
        )
        user.groups.add(Group.objects.get(name='Counselor'))
        return User.objects.get(pk=user.pk)

    def held_by(self, user, branch=None):
        lead = self.lead(branch=branch)
        Lead.objects.filter(pk=lead.pk).update(assigned_counselor=user)
        return Lead.objects.get(pk=lead.pk)

    def agents(self, **params):
        return self.report('agents', **params)

    def row(self, data, user):
        return next(r for r in data['results'] if (r['agent'] or {}).get('id') == getattr(user, 'id', None))

    def detail(self, user, **params):
        key = user.id if user is not None else 'none'
        response = self.client.get(f'/api/reports/agents/{key}/', params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def change_agent(self, enrollment, user, reason='Asha handed this one over'):
        return self.client.post(
            self.url(enrollment, 'agent/'), {'sold_by': user.id, 'reason': reason}, format='json',
        )


class WhoSoldItTests(AgentBase):
    def test_a_new_enrollment_goes_to_the_leads_counselor(self):
        enrollment = self.enroll(lead=self.held_by(self.asha))
        self.assertEqual(enrollment.sold_by, self.asha)
        self.assertIsNone(enrollment.confirmed_at)

    def test_with_no_counselor_it_goes_to_who_made_it(self):
        enrollment = self.enroll()
        self.assertEqual(enrollment.sold_by, self.admin)

    def test_the_agent_can_be_picked_and_changed_while_pending(self):
        enrollment = self.enroll(lead=self.held_by(self.asha), sold_by=self.bikash.id)
        self.assertEqual(enrollment.sold_by, self.bikash)
        response = self.client.patch(self.url(enrollment), {'sold_by': self.asha.id}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['sold_by_name'], 'Asha')

    def test_confirm_sets_the_sale_day_and_can_pick_the_agent(self):
        enrollment = self.enroll(lead=self.held_by(self.asha))
        response = self.client.post(self.url(enrollment, 'confirm/'), {
            'first_payment': {'amount': '5000', 'payment_method': 'cash'},
            'sold_by': self.bikash.id,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.sold_by, self.bikash)
        self.assertIsNotNone(enrollment.confirmed_at)
        confirm = enrollment.history.get(action=EnrollmentHistory.Action.CONFIRM)
        self.assertEqual(confirm.after['agent'], 'Bikash')

    def test_an_agent_of_another_branch_can_sell(self):
        pokhara = self.agent('Pokhara agent', branch=self.pkr)
        lead = self.lead()
        response = self.client.post(f'/api/leads/{lead.id}/enrollments/', {
            'course': self.course.id, 'enrollment_date': str(self.today),
            'agreed_amount': '30000', 'sold_by': pokhara.id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Enrollment.objects.get(pk=response.data['id']).sold_by, pokhara)

    def test_after_confirm_only_change_agent_moves_it(self):
        enrollment = self.confirmed(lead=self.held_by(self.asha))
        response = self.client.patch(self.url(enrollment), {'sold_by': self.bikash.id}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('sold_by', response.data)

        response = self.client.post(self.url(enrollment, 'agent/'), {'sold_by': self.bikash.id}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('reason', response.data)

        response = self.change_agent(enrollment, self.bikash)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['sold_by_name'], 'Bikash')
        row = enrollment.history.get(action=EnrollmentHistory.Action.CHANGE_AGENT)
        self.assertEqual((row.before['agent'], row.after['agent']), ('Asha', 'Bikash'))
        self.assertEqual(row.reason, 'Asha handed this one over')

        response = self.change_agent(enrollment, self.bikash)
        self.assertEqual(response.status_code, 400)

    def test_change_agent_needs_its_own_right(self):
        enrollment = self.confirmed(lead=self.held_by(self.asha))
        self.client.force_authenticate(self.asha)  # a counselor can change enrollments
        self.assertEqual(self.change_agent(enrollment, self.asha).status_code, 403)
        self.client.force_authenticate(give_rights(self.asha, 'lead.change_sale_agent'))
        self.assertEqual(self.change_agent(enrollment, self.bikash).status_code, 200)

    def test_branch_manager_role_has_the_right(self):
        group = Group.objects.get(name='Branch Manager')
        self.assertTrue(group.permissions.filter(codename='change_sale_agent').exists())


class AgentsReportTests(AgentBase):
    def setUp(self):
        super().setUp()
        # Asha sells two. One lead later goes to Bikash, and is refunded 2000.
        self.a1 = self.confirmed(lead=self.held_by(self.asha))
        self.a2 = self.confirmed(lead=self.held_by(self.asha))
        Lead.objects.filter(pk=self.a2.lead_id).update(assigned_counselor=self.bikash)
        self.added(self.a2, 'refund', '2000', reason='Paid twice by mistake')
        # Bikash sells one that is cancelled, and has one pending.
        self.b1 = self.confirmed(lead=self.held_by(self.bikash))
        response = self.client.post(self.url(self.b1, 'cancel/'), {'reason': 'Changed mind'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.b2 = self.enroll(lead=self.held_by(self.bikash), agreed='20000')

    def test_sales_refunds_and_cancellations_count_for_who_sold(self):
        data = self.agents()
        asha = self.row(data, self.asha)
        self.assertEqual(asha['sales'], 2)
        self.assertEqual(asha['sales_value'], '60000.00')
        self.assertEqual(asha['average_sale'], '30000.00')
        self.assertEqual(asha['collected'], '10000.00')
        # The refund is Asha's though Bikash holds the lead now.
        self.assertEqual((asha['refunds'], asha['refunded']), (1, '2000.00'))
        self.assertEqual(asha['net_collected'], '8000.00')
        self.assertEqual((asha['owed'], asha['owing_students']), ('52000.00', 2))
        self.assertEqual((asha['leads'], asha['converted_leads']), (1, 1))

        bikash = self.row(data, self.bikash)
        self.assertEqual((bikash['sales'], bikash['lost'], bikash['lost_value']), (1, 1, '30000.00'))
        self.assertEqual((bikash['pending'], bikash['pending_value']), (1, '20000.00'))
        self.assertEqual((bikash['refunds'], bikash['owed']), (0, '0.00'))
        # The cancelled one is no longer converted: open again, like the pending one.
        self.assertEqual((bikash['leads'], bikash['open_leads'], bikash['converted_leads']), (3, 2, 1))

        totals = data['totals']
        self.assertEqual((totals['sales'], totals['sales_value']), (3, '90000.00'))
        self.assertEqual((totals['refunds'], totals['refunded']), (1, '2000.00'))
        self.assertEqual(totals['students'], 3)

    def test_an_agent_who_sold_nothing_still_shows(self):
        chandra = self.agent('Chandra')
        row = self.row(self.agents(), chandra)
        self.assertEqual((row['sales'], row['leads'], row['sales_value']), (0, 0, '0.00'))

    def test_sales_with_no_agent_make_one_row(self):
        Enrollment.objects.filter(pk=self.a1.pk).update(sold_by=None)
        data = self.agents()
        self.assertEqual(self.row(data, None)['sales'], 1)
        self.assertEqual(self.row(data, self.asha)['sales'], 1)
        self.assertEqual(self.detail(None)['sales'][0]['enrollment'], self.a1.id)

    def test_the_period_counts_sales_by_sale_day(self):
        Enrollment.objects.filter(pk=self.a1.pk).update(
            confirmed_at=timezone.now() - timedelta(days=40),
        )
        week = {'start_date': self.day(-7), 'end_date': self.day(0)}
        data = self.agents(**week)
        self.assertEqual(self.row(data, self.asha)['sales'], 1)
        self.assertEqual(data['trend']['by'], 'day')
        self.assertEqual(len(data['trend']['results']), 8)
        self.assertEqual(sum(r['sales'] for r in data['trend']['results']), 2)
        self.assertEqual(self.agents(start_date=self.day(-60))['trend']['by'], 'month')

    def test_money_is_hidden_without_view_payment(self):
        self.client.force_authenticate(self.asha)  # counselors see enrollments, not payments
        data = self.agents()
        asha = self.row(data, self.asha)
        self.assertEqual(asha['sales'], 2)
        for key in ('sales_value', 'collected', 'refunded', 'owed', 'average_sale'):
            self.assertIsNone(asha[key])
        self.assertIsNone(data['totals']['sales_value'])
        detail = self.detail(self.asha)
        self.assertIsNone(detail['sales'][0]['paid'])
        self.assertIsNone(detail['refunds'][0]['amount'])
        self.assertIsNone(detail['trend']['results'][0]['sales_value'])

    def test_needs_view_enrollment(self):
        front_desk = User.objects.create_user(
            email='desk@test.com', name='Desk', password='pass', branch=self.ktm,
        )
        front_desk.groups.add(Group.objects.get(name='Front Desk'))
        self.client.force_authenticate(User.objects.get(pk=front_desk.pk))
        self.assertEqual(self.client.get('/api/reports/agents/').status_code, 403)
        self.assertEqual(self.client.get(f'/api/reports/agents/{self.asha.id}/').status_code, 403)

    def test_every_user_sees_every_agent_and_branch_id_does_not_filter(self):
        pokhara = self.agent('Pokhara agent', branch=self.pkr)
        self.confirmed(lead=self.held_by(self.asha))
        everyone = self.agents()
        agents = {r['agent']['id'] for r in everyone['results'] if r['agent']}
        self.assertTrue({self.asha.id, self.bikash.id, pokhara.id} <= agents)
        self.assertNotIn('branch_id', everyone)
        self.assertEqual(self.agents(branch_id=self.pkr.id)['totals'], everyone['totals'])
        self.client.force_authenticate(pokhara)
        rows = self.agents()['results']
        self.assertEqual({r['agent']['id'] for r in rows if r['agent']}, agents)

    def test_target_for_a_whole_month(self):
        User.objects.filter(pk=self.asha.pk).update(monthly_enrollment_target=120000)
        first = self.today.replace(day=1)
        last = first.replace(day=monthrange(first.year, first.month)[1])
        month = self.row(self.agents(start_date=str(first), end_date=str(last)), self.asha)
        self.assertEqual((month['target'], month['target_progress']), ('120000.00', 50.0))
        self.assertIsNone(self.row(self.agents(start_date=str(first)), self.asha)['target'])

    def test_agent_page_lists_sales_refunds_leads_and_changes(self):
        response = self.change_agent(self.b2, self.asha, reason='Asha met the student')
        self.assertEqual(response.status_code, 200, response.data)
        data = self.detail(self.asha)
        self.assertEqual(data['agent']['name'], 'Asha')
        self.assertEqual(data['figures']['sales'], 2)
        sales = {s['enrollment']: s for s in data['sales']}
        self.assertEqual(set(sales), {self.a1.id, self.a2.id})
        self.assertEqual(sales[self.a2.id]['counselor_name'], 'Bikash')
        self.assertIsNone(sales[self.a1.id]['counselor_name'])
        self.assertEqual(sales[self.a2.id]['refunded'], '2000.00')
        self.assertEqual([p['enrollment'] for p in data['pending']], [self.b2.id])
        self.assertEqual(data['refunds'][0]['reason'], 'Paid twice by mistake')
        self.assertEqual(sum(s['count'] for s in data['leads_by_status']), 1)
        change = data['agent_changes'][0]
        self.assertEqual((change['from_name'], change['to_name'], change['gained']), ('Bikash', 'Asha', True))
        self.assertFalse(self.detail(self.bikash)['agent_changes'][0]['gained'])

    def test_unknown_agent(self):
        self.assertEqual(self.client.get('/api/reports/agents/99999/').status_code, 404)
