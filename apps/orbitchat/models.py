"""Orbit chat: new chat contacts who share a phone number become CRM leads.

OrbitChatSettings is the Settings › Orbit chat page (one row, pk=1). The sync
signs in to Orbit chat with that account and reads contacts created since the
switch was turned on (sync_from); older contacts are never imported.

OrbitChatContact remembers each Orbit chat contact already handled, so a
contact is never turned into a lead twice.
"""
from django.db import models

from apps.global_config.models import WorkspaceSettings
from apps.global_config.secrets import decrypt, encrypt
from apps.workspace.scoping import WorkspaceManager, workspace_field


class OrbitChatSettings(WorkspaceSettings):
    email = models.CharField(max_length=255, blank=True)
    password_encrypted = models.TextField(blank=True)
    # Not used: branches were removed. Kept for the old data.
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    is_enabled = models.BooleanField(default=False)
    # When the switch was last turned on: contacts created before it are left alone.
    sync_from = models.DateTimeField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        db_table = 'orbitchat_settings'
        verbose_name = 'Orbit chat settings'
        verbose_name_plural = 'Orbit chat settings'

    @property
    def password(self):
        return decrypt(self.password_encrypted)

    @password.setter
    def password(self, value):
        self.password_encrypted = encrypt(value)


class OrbitChatContact(models.Model):
    """An Orbit chat contact the sync has handled, and the lead it went to."""

    workspace = workspace_field()
    objects = WorkspaceManager()

    # Orbit's contact id; each workspace has its own Orbit chat account.
    orbit_id = models.CharField(max_length=64)
    lead = models.ForeignKey(
        'lead.Lead', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    # True: the contact made a new lead. False: it matched a lead by phone.
    made_lead = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'orbitchat_contacts'
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'orbit_id'], name='orbitchat_contact_once_per_workspace'),
        ]

    def __str__(self):
        return self.orbit_id
