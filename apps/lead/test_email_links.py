"""Emailed links open the lead in its own workspace."""
from django.core import mail
from django.test import override_settings
from django.utils import timezone

from apps.global_config.models import EmailLog
from apps.lead.emails import leads_assigned
from apps.lead.models import FollowUp
from apps.lead.tasks import _remind
from apps.lead.test_flow_leads import FlowTestCase
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace


@override_settings(FRONTEND_URL='https://leads.example.com/')
class EmailLinkTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.mc = Workspace.objects.get(slug='masterclass')
        self.mina = self._user('Counselor', name='Mina')

    def _mc_lead(self, **fields):
        with use_workspace(self.mc.id):
            return self._lead(self.ktm, **fields)

    def test_lead_assigned_email_opens_the_lead_in_its_workspace(self):
        lead = self._lead(self.ktm, full_name='Hari Gurung')
        lead._changed_by = self.admin
        lead.assigned_counselor = self.mina
        lead.save()
        log = EmailLog.objects.get(kind=EmailLog.Kind.LEAD_ASSIGNED, lead=lead)
        self.assertIn(f'href="https://leads.example.com/leads/{lead.pk}?workspace=b2c"', log.body_html)

        mc_lead = self._mc_lead(full_name='Sita Rai')
        mc_lead._changed_by = self.admin
        mc_lead.assigned_counselor = self.mina
        mc_lead.save()
        log = EmailLog.objects.get(kind=EmailLog.Kind.LEAD_ASSIGNED, lead=mc_lead)
        self.assertIn(f'href="https://leads.example.com/leads/{mc_lead.pk}?workspace=masterclass"', log.body_html)

    def test_import_email_links_each_lead_and_the_list(self):
        leads = [self._mc_lead(full_name='One'), self._mc_lead(full_name='Two')]
        log = leads_assigned(self.mina, leads, user=self.admin)
        for lead in leads:
            self.assertIn(f'href="https://leads.example.com/leads/{lead.pk}?workspace=masterclass"', log.body_html)
        self.assertIn('href="https://leads.example.com/leads?workspace=masterclass"', log.body_html)

    def test_follow_up_reminder_opens_the_lead_in_its_workspace(self):
        lead = self._mc_lead(full_name='Sita Rai', assigned_counselor=self.mina)
        fup = FollowUp.objects.create(
            lead=lead, branch=self.ktm, assigned_to=self.mina, scheduled_at=timezone.now(),
        )
        _remind(fup, self.mina)
        [message] = mail.outbox
        html = message.alternatives[0][0]
        self.assertIn(f'href="https://leads.example.com/leads/{lead.pk}?workspace=masterclass"', html)
