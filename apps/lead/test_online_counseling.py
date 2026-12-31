"""Lead username, due dates for what is left at confirm, and the Online counseling page."""
from datetime import date, timedelta
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.account.models import User
from apps.branch.models import Branch
from apps.course.models import Course
from apps.global_config.models import TidyCalSettings
from apps.global_config.testing import give_rights
from apps.lead.models import Enrollment, Lead, PaymentPlan


class LeadUsernameTests(APITestCase):
    """Name and phone are optional; a lead needs one of name, username and phone."""

    def setUp(self):
        self.admin = User.objects.create_user(
            email='username@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)

    def _create(self, **body):
        return self.client.post('/api/leads/', body, format='json')

    def test_a_username_alone_is_enough(self):
        response = self._create(username='ram.sharma')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        lead = Lead.objects.get(pk=response.data['id'])
        self.assertEqual((lead.full_name, lead.username, lead.phone), ('', 'ram.sharma', None))
        self.assertEqual(lead.display_name, 'ram.sharma')

    def test_a_name_or_a_phone_alone_is_enough(self):
        self.assertEqual(self._create(full_name='Sita Rai').status_code, status.HTTP_201_CREATED)
        self.assertEqual(self._create(phone='9800000111').status_code, status.HTTP_201_CREATED)

    def test_none_of_the_three_is_refused(self):
        response = self._create(full_name='  ', username='', email='x@example.com')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data['non_field_errors'], ['Add a name, username or phone number.'],
        )
        self.assertFalse(Lead.objects.exists())

    def test_an_edit_cannot_clear_all_three(self):
        lead = Lead.objects.create(username='ram.sharma')
        response = self.client.patch(f'/api/leads/{lead.id}/', {'username': ''}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(
            f'/api/leads/{lead.id}/', {'username': '', 'phone': '9800000112'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_search_finds_a_username(self):
        Lead.objects.create(username='ram.sharma')
        Lead.objects.create(full_name='Sita Rai')
        response = self.client.get('/api/leads/?search=ram.sh')
        self.assertEqual([r['username'] for r in response.data['results']], ['ram.sharma'])

    def test_lists_show_the_username_when_there_is_no_name(self):
        lead = Lead.objects.create(username='ram.sharma')
        course = Course.objects.create(name='Python', full_amount=1000)
        response = self.client.post(f'/api/leads/{lead.id}/enrollments/', {
            'course': course.id, 'enrollment_date': str(date.today()),
            'listed_fee': '1000', 'agreed_amount': '1000',
        }, format='json')
        self.assertEqual(response.data['lead_name'], 'ram.sharma')

    def test_a_lead_without_a_name_cannot_become_a_student(self):
        lead = Lead.objects.create(username='ram.sharma')
        course = Course.objects.create(name='Python', full_amount=1000)
        response = self.client.post(f'/api/leads/{lead.id}/enrollments/', {
            'course': course.id, 'enrollment_date': str(date.today()),
            'listed_fee': '1000', 'agreed_amount': '1000',
        }, format='json')
        url = f'/api/leads/{lead.id}/enrollments/{response.data["id"]}/confirm/'
        body = {'first_payment': {'amount': '500', 'payment_method': 'cash'}}
        response = self.client.post(url, body, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Add the lead's full name", str(response.data))
        self.assertFalse(Enrollment.objects.get().payments.exists())

        lead.full_name = 'Ram Sharma'
        lead.save()
        response = self.client.post(url, body, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class DueDatesForWhatIsLeftTests(APITestCase):
    """At confirm, the due dates may cover only what is left after the first payment."""

    def setUp(self):
        self.admin = User.objects.create_user(
            email='left@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)
        self.course = Course.objects.create(name='Java', full_amount=25000)
        self.lead = Lead.objects.create(full_name='Narayan Poudel', phone='9800000300')
        response = self.client.post(f'/api/leads/{self.lead.id}/enrollments/', {
            'course': self.course.id, 'enrollment_date': str(date.today()),
            'listed_fee': '25000', 'agreed_amount': '25000',
        }, format='json')
        self.enrollment = Enrollment.objects.get(pk=response.data['id'])
        self.url = f'/api/leads/{self.lead.id}/enrollments/{self.enrollment.id}/'

    def _day(self, days):
        return str(date.today() + timedelta(days=days))

    def _confirm(self, due_dates, paid='5000'):
        return self.client.post(f'{self.url}confirm/', {
            'first_payment': {'amount': paid, 'payment_method': 'esewa'},
            'due_dates': due_dates,
        }, format='json')

    def test_the_first_payment_comes_off_the_due_dates(self):
        response = self._confirm([
            {'due_on': self._day(0), 'amount': '10000'},
            {'due_on': self._day(30), 'amount': '10000'},
        ])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        parts = PaymentPlan.objects.get(enrollment=self.enrollment).installments.order_by('due_on', 'id')
        self.assertEqual(
            [(str(p.due_on), str(p.amount)) for p in parts],
            [(self._day(0), '5000.00'), (self._day(0), '10000.00'), (self._day(30), '10000.00')],
        )
        rows = self.client.get(self.url).data['due_dates']
        self.assertEqual([r['status'] for r in rows], ['paid', 'due', 'due'])
        self.assertEqual(sum(float(r['left']) for r in rows), 20000)

    def test_due_dates_for_the_whole_amount_still_work(self):
        response = self._confirm([{'due_on': self._day(0), 'amount': '25000'}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        parts = PaymentPlan.objects.get(enrollment=self.enrollment).installments.all()
        self.assertEqual([str(p.amount) for p in parts], ['25000.00'])

    def test_any_other_total_is_refused_and_nothing_is_kept(self):
        response = self._confirm([{'due_on': self._day(0), 'amount': '15000'}])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('20000', str(response.data))
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.status, 'pending')
        self.assertFalse(self.enrollment.payments.exists())

    def test_the_paid_part_takes_an_earlier_date_given(self):
        response = self._confirm([{'due_on': self._day(-3), 'amount': '20000'}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        parts = PaymentPlan.objects.get(enrollment=self.enrollment).installments.order_by('id')
        self.assertEqual([str(p.due_on) for p in parts], [self._day(-3), self._day(-3)])
        self.assertEqual(str(parts[0].amount), '5000.00')


def _response(status_code, data):
    response = mock.Mock(status_code=status_code)
    response.json.return_value = data
    return response


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000000Z')


TEAM_TYPE = {'id': 70, 'title': 'Excel at your Career', 'duration_minutes': 30, 'price': None,
             'currency_code': 'NPR', 'team_id': 1319,
             'booking_page_url': 'https://tidycal.com/team/ss/excel-at-your-career'}


class FakeTidyCal:
    """Stands in for requests.get against https://tidycal.com/api.

    Like TidyCal, the yes/no filters take only "true" or "false", and a team's
    booking list takes no date filter or sort order and comes 100 a page.
    """

    def __init__(self, bookings, types=None, me=None, status_code=200, team_bookings=()):
        self.bookings = bookings
        self.types = types or [{'id': 7, 'title': 'Free counseling', 'duration_minutes': 30,
                                'price': None, 'currency_code': 'NPR',
                                'booking_page_url': 'https://tidycal.com/ss/free'}]
        self.me = me or {'name': 'SkillShikshya', 'email': 'hello@example.com', 'vanity_path': 'ss'}
        self.teams = [{'id': 1319, 'name': 'Skill Shikshya'}, {'id': 481, 'name': 'Vrit Technologies'}]
        self.team_bookings = list(team_bookings)
        self.status_code = status_code
        self.calls = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        path = url.removeprefix('https://tidycal.com/api')
        params = params or {}
        self.calls.append((path, params, headers))
        if self.status_code != 200:
            return _response(self.status_code, {'message': 'Unauthenticated.'})
        for name in ('include_teams', 'cancelled'):
            if name in params and params[name] not in ('true', 'false'):
                label = name.replace('_', ' ')
                return _response(422, {'message': f'The selected {label} is invalid.'})
        if path == '/me':
            return _response(200, self.me)
        if path == '/booking-types':
            return _response(200, {'data': self.types, 'next_page_url': None})
        if path == '/teams':
            return _response(200, {'data': self.teams, 'links': {'next': None}})
        if path == '/teams/1319/booking-types':
            return _response(200, {'data': [TEAM_TYPE], 'links': {'next': None}})
        if path == '/teams/1319/bookings':
            page = int(params.get('page', 1))
            rows = self.team_bookings[(page - 1) * 100:page * 100]
            more = len(self.team_bookings) > page * 100
            return _response(200, {'data': rows, 'links': {'next': 'next' if more else None}})
        if path == '/bookings':
            cancelled = params.get('cancelled') == 'true'
            rows = [b for b in self.bookings if bool(b.get('cancelled_at')) == cancelled or not cancelled]
            return _response(200, {'data': rows, 'next_page_url': None})
        return _response(404, {'message': 'Not found'})


def booking(id, *, hours, name='Asha', email='asha@example.com', phone=None, cancelled=False,
            kind=None):
    starts = timezone.now() + timedelta(hours=hours)
    extra = {'booking_type': kind, 'booking_type_id': kind['id']} if kind else {}
    return {
        'id': id, 'booking_type_id': 7, 'contact_id': id,
        'starts_at': _iso(starts), 'ends_at': _iso(starts + timedelta(minutes=30)),
        'timezone': 'Asia/Kathmandu', 'meeting_url': 'https://meet.example.com/x',
        'questions': [{'question': 'Which course?', 'answer': 'Python'},
                      {'question': 'Anything else?', 'answer': ''}],
        'contact': {'id': id, 'name': name, 'email': email, 'phone_number': phone},
        'hosts': [{'id': 1, 'name': 'Counselor'}],
        'cancelled_at': _iso(timezone.now()) if cancelled else None,
        'created_at': _iso(timezone.now()),
        **extra,
    }


@override_settings(TIDYCAL_API_TOKEN='')
class OnlineCounselingTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.branch = Branch.objects.create(name='Kathmandu', code='KTM')
        self.other_branch = Branch.objects.create(name='Pokhara', code='PKR')
        self.user = User.objects.create_user(
            email='counselor@test.com', name='Counselor', password='pass', branch=self.branch,
        )
        give_rights(self.user, 'lead.view_lead')
        self.client.force_authenticate(self.user)
        row = TidyCalSettings()
        row.api_token = 'tidycal-test-token-123456'
        row.save()

    def _with(self, fake):
        return mock.patch('apps.global_config.tidycal.requests.get', side_effect=fake)

    def test_needs_the_right_to_see_leads(self):
        stranger = User.objects.create_user(
            email='nobody@test.com', name='Nobody', password='pass', branch=self.branch,
        )
        self.client.force_authenticate(stranger)
        self.assertEqual(self.client.get('/api/online-counseling/').status_code, status.HTTP_403_FORBIDDEN)

    def test_not_set_up(self):
        TidyCalSettings.objects.all().delete()
        response = self.client.get('/api/online-counseling/')
        self.assertEqual(response.data, {'ready': False, 'account': None, 'team': None, 'counts': None})
        response = self.client.get('/api/online-counseling/bookings/')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_upcoming_bookings_with_their_leads(self):
        by_email = Lead.objects.create(full_name='Asha', email='ASHA@example.com', branch=self.branch)
        by_phone = Lead.objects.create(full_name='Bina', phone='9800000200', branch=self.branch)
        elsewhere = Lead.objects.create(full_name='Elsewhere', email='chet@example.com', branch=self.other_branch)
        fake = FakeTidyCal([
            booking(1, hours=-48),
            booking(2, hours=-0.2, name='Bina', email='bina@example.com', phone='+977 980-000-0200'),
            booking(3, hours=2),
            booking(4, hours=5, name='Chet', email='chet@example.com'),
            booking(5, hours=6, cancelled=True),
        ])
        with self._with(fake):
            response = self.client.get('/api/online-counseling/bookings/?view=upcoming')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        rows = response.data['results']
        self.assertEqual([r['id'] for r in rows], [2, 3, 4])
        self.assertEqual([r['status'] for r in rows], ['live', 'upcoming', 'upcoming'])
        self.assertEqual(rows[0]['lead']['id'], by_phone.id)
        self.assertEqual(rows[1]['lead']['id'], by_email.id)
        # A lead of another branch is shown too: branches no longer hide anything.
        self.assertEqual(rows[2]['lead']['id'], elsewhere.id)
        self.assertEqual(rows[1]['booking_type']['title'], 'Free counseling')
        self.assertEqual(rows[1]['duration_minutes'], 30)
        self.assertEqual(rows[1]['questions'], [{'question': 'Which course?', 'answer': 'Python'}])
        path, params, headers = fake.calls[0]
        self.assertEqual(path, '/bookings')
        self.assertEqual(params['order_by'], 'starts_at desc')
        self.assertEqual(params['include_teams'], 'true')
        self.assertEqual(headers['Authorization'], 'Bearer tidycal-test-token-123456')

    def test_past_and_cancelled(self):
        fake = FakeTidyCal([booking(1, hours=-48), booking(5, hours=6, cancelled=True)])
        with self._with(fake):
            past = self.client.get('/api/online-counseling/bookings/?view=past').data['results']
            cancelled = self.client.get('/api/online-counseling/bookings/?view=cancelled').data['results']
        self.assertEqual([r['id'] for r in past], [1])
        self.assertEqual([(r['id'], r['status']) for r in cancelled], [(5, 'cancelled')])
        self.assertIn('true', [c[1].get('cancelled') for c in fake.calls])

    def test_summary(self):
        fake = FakeTidyCal([booking(3, hours=1), booking(4, hours=24 * 10), booking(1, hours=-48)])
        with self._with(fake):
            response = self.client.get('/api/online-counseling/')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['account']['booking_page'], 'https://tidycal.com/ss')
        counts = response.data['counts']
        self.assertEqual((counts['upcoming'], counts['next_7_days'], counts['no_lead']), (2, 1, 2))
        self.assertEqual(counts['next']['id'], 3)

    def test_answers_are_cached(self):
        fake = FakeTidyCal([booking(3, hours=1)])
        with self._with(fake):
            self.client.get('/api/online-counseling/bookings/')
            self.client.get('/api/online-counseling/bookings/')
        # All bookings, then the cancelled ones, then the booking types; then nothing more.
        self.assertEqual([c[0] for c in fake.calls], ['/bookings', '/bookings', '/booking-types'])

    def test_a_refused_token_shows_a_message(self):
        with self._with(FakeTidyCal([], status_code=401)):
            response = self.client.get('/api/online-counseling/bookings/')
        self.assertEqual(response.status_code, status.HTTP_502_BAD_GATEWAY)
        self.assertIn('refused the API token', response.data['detail'])

    def test_answers_that_are_lists_or_numbers(self):
        odd = booking(8, hours=3, email=None)
        odd['contact']['phone_number'] = None
        odd['questions'] = [
            {'question': 'Courses?', 'answer': ['Python', 'Excel', '']},
            {'question': 'Age', 'answer': 21},
            {'question': 'Nothing', 'answer': []},
            {'question': 'Blank', 'answer': None},
        ]
        with self._with(FakeTidyCal([odd])):
            response = self.client.get('/api/online-counseling/bookings/')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = response.data['results'][0]
        self.assertEqual(row['questions'], [
            {'question': 'Courses?', 'answer': 'Python, Excel'},
            {'question': 'Age', 'answer': '21'},
        ])
        self.assertEqual((row['email'], row['phone'], row['lead']), ('', '', None))

    def test_booking_types(self):
        with self._with(FakeTidyCal([])):
            response = self.client.get('/api/online-counseling/booking-types/')
        self.assertEqual(response.data['results'][0]['url'], 'https://tidycal.com/ss/free')

    def _pick_team(self):
        row = TidyCalSettings.load()
        row.team_id, row.team_name = 1319, 'Skill Shikshya'
        row.save()

    def test_a_picked_team_shows_only_its_bookings(self):
        self._pick_team()
        team = [
            booking(11, hours=-48, kind=TEAM_TYPE),
            booking(12, hours=5, kind=TEAM_TYPE),
            booking(13, hours=-0.2, kind=TEAM_TYPE),
            booking(14, hours=-200, kind=TEAM_TYPE),
            booking(15, hours=6, cancelled=True, kind=TEAM_TYPE),
            booking(16, hours=2, kind=TEAM_TYPE),
        ]
        fake = FakeTidyCal([booking(99, hours=3)], team_bookings=team)
        with self._with(fake):
            upcoming = self.client.get('/api/online-counseling/bookings/?view=upcoming').data
            past = self.client.get('/api/online-counseling/bookings/?view=past').data
            cancelled = self.client.get('/api/online-counseling/bookings/?view=cancelled').data
            types = self.client.get('/api/online-counseling/booking-types/').data['results']
        self.assertEqual([r['id'] for r in upcoming['results']], [13, 16, 12])
        self.assertEqual([r['id'] for r in past['results']], [11, 14])
        self.assertEqual([r['id'] for r in cancelled['results']], [15])
        self.assertEqual(upcoming['results'][0]['booking_type']['title'], 'Excel at your Career')
        self.assertFalse(upcoming['has_next'])
        self.assertEqual([t['title'] for t in types], ['Excel at your Career'])
        paths = {c[0] for c in fake.calls}
        self.assertNotIn('/bookings', paths)
        # The whole team list is read once and then cached.
        self.assertEqual(sum(1 for c in fake.calls if c[0] == '/teams/1319/bookings'), 1)

    def test_a_team_with_many_bookings(self):
        self._pick_team()
        team = [booking(i, hours=-(i + 1), kind=TEAM_TYPE) for i in range(1, 131)]
        fake = FakeTidyCal([], team_bookings=team)
        with self._with(fake):
            first = self.client.get('/api/online-counseling/bookings/?view=past').data
            last = self.client.get('/api/online-counseling/bookings/?view=past&page=3').data
        self.assertEqual(sum(1 for c in fake.calls if c[0] == '/teams/1319/bookings'), 2)
        self.assertEqual((len(first['results']), first['has_next']), (50, True))
        self.assertEqual(first['results'][0]['id'], 1)
        self.assertEqual((len(last['results']), last['has_next']), (30, False))

    def test_team_summary(self):
        self._pick_team()
        team = [booking(21, hours=1, kind=TEAM_TYPE), booking(22, hours=-48, kind=TEAM_TYPE)]
        with self._with(FakeTidyCal([booking(99, hours=3)], team_bookings=team)):
            response = self.client.get('/api/online-counseling/')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['team'], {'id': 1319, 'name': 'Skill Shikshya'})
        self.assertEqual(response.data['account']['booking_page'], 'https://tidycal.com/team/ss')
        self.assertEqual((response.data['counts']['upcoming'], response.data['counts']['next']['id']), (1, 21))


@override_settings(TIDYCAL_API_TOKEN='')
class TidyCalSettingsTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            email='tidyadmin@test.com', name='Admin', password='pass', is_staff=True, is_superuser=True,
        )
        self.client.force_authenticate(self.admin)

    def _with(self, fake):
        return mock.patch('apps.global_config.tidycal.requests.get', side_effect=fake)

    def test_save_shows_the_account_never_the_token(self):
        self.assertEqual(self.client.get('/api/settings/tidycal/').data['source'], 'none')
        with self._with(FakeTidyCal([])):
            response = self.client.put(
                '/api/settings/tidycal/', {'api_token': 'Bearer abcdefghijklmnop1234'}, format='json',
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['source'], 'saved')
        self.assertEqual(response.data['token_hint'], '1234')
        self.assertEqual(response.data['account']['name'], 'SkillShikshya')
        self.assertNotIn('abcdefghijklmnop1234', str(response.data))
        row = TidyCalSettings.load()
        self.assertEqual(row.api_token, 'abcdefghijklmnop1234')
        self.assertNotIn('abcdefghijklmnop1234', row.api_token_encrypted)

    def test_blank_keeps_the_token_and_delete_removes_it(self):
        row = TidyCalSettings()
        row.api_token = 'abcdefghijklmnop1234'
        row.save()
        with self._with(FakeTidyCal([])):
            self.client.put('/api/settings/tidycal/', {'api_token': ''}, format='json')
            self.assertEqual(TidyCalSettings.load().api_token, 'abcdefghijklmnop1234')
            response = self.client.delete('/api/settings/tidycal/')
        self.assertEqual((response.data['ready'], response.data['account']), (False, None))
        self.assertEqual(TidyCalSettings.load().api_token, '')

    def test_test_tries_the_token_as_typed(self):
        with self._with(FakeTidyCal([], status_code=401)):
            response = self.client.post(
                '/api/settings/tidycal/test/', {'api_token': 'wrongwrongwrong12345'}, format='json',
            )
        self.assertEqual(response.data['ok'], False)
        self.assertIn('refused', response.data['error'])
        with self._with(FakeTidyCal([])):
            response = self.client.post(
                '/api/settings/tidycal/test/', {'api_token': 'rightrightright12345'}, format='json',
            )
        self.assertEqual((response.data['ok'], response.data['account']['email']), (True, 'hello@example.com'))
        self.assertIsNone(TidyCalSettings.load())

    def test_pick_a_team(self):
        row = TidyCalSettings()
        row.api_token = 'abcdefghijklmnop1234'
        row.save()
        with self._with(FakeTidyCal([])):
            shown = self.client.get('/api/settings/tidycal/').data
            self.assertEqual([t['name'] for t in shown['teams']], ['Skill Shikshya', 'Vrit Technologies'])
            self.assertIsNone(shown['team'])
            response = self.client.put('/api/settings/tidycal/', {'team_id': 1319}, format='json')
            self.assertEqual(response.data['team'], {'id': 1319, 'name': 'Skill Shikshya'})
            # Saving without a team keeps it; a team TidyCal doesn't list is refused.
            self.client.put('/api/settings/tidycal/', {'api_token': ''}, format='json')
            self.assertEqual(TidyCalSettings.load().team_id, 1319)
            response = self.client.put('/api/settings/tidycal/', {'team_id': 5}, format='json')
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('team_id', response.data)
            self.assertEqual(TidyCalSettings.load().team_id, 1319)
            response = self.client.put('/api/settings/tidycal/', {'team_id': None}, format='json')
            self.assertIsNone(response.data['team'])
            self.client.put('/api/settings/tidycal/', {'team_id': 1319}, format='json')
            # A new token is another account: its team starts empty.
            self.client.put('/api/settings/tidycal/', {'api_token': 'qrstuvwxyzabcdef5678'}, format='json')
            self.assertIsNone(TidyCalSettings.load().team_id)
            self.client.put('/api/settings/tidycal/', {'team_id': 1319}, format='json')
            self.client.delete('/api/settings/tidycal/')
        row = TidyCalSettings.load()
        self.assertEqual((row.api_token, row.team_id, row.team_name), ('', None, ''))

    def test_admins_only(self):
        user = User.objects.create_user(email='plain@test.com', name='Plain', password='pass')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get('/api/settings/tidycal/').status_code, status.HTTP_403_FORBIDDEN)
