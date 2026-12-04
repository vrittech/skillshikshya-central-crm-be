"""Where a lead came from (apps/lead/origin.py), and notes that keep a lead on New."""
from datetime import timedelta

from apps.lead.models import FollowUp, Lead, LeadActivity, LeadSource
from apps.lead.origin import COUNSELING, OTHER, SOCIAL, WALK_IN, WEBSITE, lead_origin, origin_case
from apps.lead.test_flow_leads import FlowTestCase


class LeadOriginTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.me = self._as(self._user('Counselor', name='Mina'))
        self.sources = {name: LeadSource.objects.create(name=name) for name in (
            'Online counseling', 'Instagram', 'Facebook Ads', 'WhatsApp', 'Website', 'Chat Widget', 'Referral',
        )}

    def _make(self, source=None, **fields):
        return self._lead(self.ktm, source=self.sources.get(source), **fields)

    def _cases(self):
        return [
            (self._make('Website', visited_office=True), WALK_IN),
            (self._make('Instagram', visited_office=True), WALK_IN),
            (self._make('Online counseling', created_by=self.me), COUNSELING),
            (self._make('Instagram'), SOCIAL),
            (self._make('Facebook Ads', created_by=self.me), SOCIAL),
            (self._make('WhatsApp'), SOCIAL),
            (self._make('Referral', created_by=self.me), OTHER),
            (self._make(None, created_by=self.me), OTHER),
            (self._make(None, created_by=self.me, visited_office=True), WALK_IN),
            (self._make('Website', created_by=self.me), WEBSITE),
            (self._make('Website'), WEBSITE),
            (self._make('Chat Widget'), WEBSITE),
            (self._make('Referral', created_by=self.me, custom_data={'import_file': 'old.xlsx'}), OTHER),
            (self._make('Referral'), OTHER),
            (self._make(None), OTHER),
        ]

    def test_the_database_and_python_agree(self):
        cases = self._cases()
        in_sql = dict(
            Lead.objects.filter(pk__in=[lead.pk for lead, _ in cases])
            .annotate(code=origin_case()).values_list('pk', 'code')
        )
        for lead, expected in cases:
            loaded = Lead.objects.select_related('source').get(pk=lead.pk)
            label = (loaded.source.name if loaded.source else None, loaded.visited_office)
            self.assertEqual((label, lead_origin(loaded)), (label, expected))
            self.assertEqual((label, in_sql[lead.pk]), (label, expected))

    def test_the_list_shows_and_filters_by_origin(self):
        cases = self._cases()
        rows = self.client.get('/api/leads/', {'page_size': 50}).data['results']
        shown = {row['id']: row['origin'] for row in rows}
        self.assertEqual(shown, {lead.id: expected for lead, expected in cases})
        walk_ins = self.client.get('/api/leads/', {'origin': WALK_IN, 'page_size': 50}).data['results']
        self.assertEqual({r['id'] for r in walk_ins}, {lead.id for lead, o in cases if o == WALK_IN})
        detail = self.client.get(f'/api/leads/{cases[2][0].id}/').data
        self.assertEqual(detail['origin'], COUNSELING)
        self.assertEqual(self.client.get('/api/leads/', {'origin': 'nowhere'}).status_code, 400)

    def test_the_summary_counts_each_origin(self):
        self._make('Instagram')
        old = self._make('Instagram')
        Lead.objects.filter(pk=old.pk).update(created_at=self._now() - timedelta(days=40), responded_at=self._now())
        self._make(None, created_by=self.me, visited_office=True)
        self._make(None, created_by=self.me)
        by_origin = self.client.get('/api/leads/summary/').data['by_origin']
        self.assertEqual(set(by_origin), {WALK_IN, COUNSELING, SOCIAL, WEBSITE, OTHER})
        self.assertEqual((by_origin[SOCIAL]['week'], by_origin[SOCIAL]['new']), (1, 1))
        self.assertEqual((by_origin[WALK_IN]['today'], by_origin[OTHER]['today']), (1, 1))
        self.assertEqual(by_origin[COUNSELING], {'today': 0, 'week': 0, 'month': 0, 'new': 0})

    def test_follow_ups_say_where_the_lead_came_from(self):
        social = self._make('Instagram')
        walk_in = self._make(None, created_by=self.me, visited_office=True)
        for lead in (social, walk_in):
            FollowUp.objects.create(lead=lead, scheduled_at=self._now() + timedelta(hours=2), created_by=self.me)
        rows = self.client.get('/api/followups/').data['results']
        self.assertEqual(
            {(r['lead'], r['lead_origin'], r['lead_source_name']) for r in rows},
            {(social.id, SOCIAL, 'Instagram'), (walk_in.id, WALK_IN, None)},
        )
        only = self.client.get('/api/followups/', {'origin': WALK_IN}).data['results']
        self.assertEqual([r['lead'] for r in only], [walk_in.id])
        summary = self.client.get('/api/followups/summary/', {'origin': SOCIAL}).data
        self.assertEqual(summary['total'], 1)


class LeadNoteTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.me = self._as(self._user('Counselor', name='Mina'))
        self.lead = self._lead(self.ktm, assigned_counselor=self.me)
        self.url = f'/api/leads/{self.lead.id}/activities/'

    def _note(self, text):
        return self.client.post(self.url, {'activity_type': 'note', 'description': text}, format='json')

    def test_a_note_keeps_who_wrote_it_and_when(self):
        response = self._note('  Wants the weekend batch  ')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['title'], 'Note')
        self.assertEqual(response.data['description'], 'Wants the weekend batch')
        self.assertEqual(response.data['performed_by_name'], 'Mina')
        self.assertIsNotNone(response.data['activity_at'])
        notes = self.client.get(self.url, {'activity_type': 'note'}).data['results']
        self.assertEqual([n['description'] for n in notes], ['Wants the weekend batch'])

    def test_a_note_leaves_the_lead_on_new(self):
        self._note('Called back later')
        lead = Lead.objects.get(pk=self.lead.pk)
        self.assertIsNone(lead.responded_at)
        self.assertIsNone(lead.last_contact_at)
        new_ids = {r['id'] for r in self.client.get('/api/leads/', {'responded': 'false'}).data['results']}
        self.assertIn(self.lead.id, new_ids)

    def test_an_empty_note_is_refused(self):
        self.assertEqual(self._note('   ').status_code, 400)
        self.assertFalse(LeadActivity.objects.filter(lead=self.lead).exists())

    def test_the_note_shows_in_history(self):
        self._note('Prefers evening calls')
        items = self.client.get(f'/api/leads/{self.lead.id}/timeline/').data
        items = items['results'] if isinstance(items, dict) else items
        note = next(i for i in items if i['kind'] == 'note')
        self.assertEqual((note['title'], note['detail'], note['by']), ('Note', 'Prefers evening calls', 'Mina'))

    def test_another_activity_takes_its_type_as_title(self):
        response = self.client.post(self.url, {'activity_type': 'meeting', 'title': ''}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['title'], 'Meeting')
