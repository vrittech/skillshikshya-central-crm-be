"""Settings saved from the CRM's Settings page (Cloud storage, Email, TidyCal, Fonepay).

Shared settings are one row (pk=1). Email and TidyCal are one row per
workspace (WorkspaceSettings). While no row exists the default workspace
keeps using the values from the server's .env file; once an admin saves the
page, the row wins. Other workspaces use only what they saved. Secrets are
stored encrypted (see secrets.py) and never sent back to the browser.
"""
from django.conf import settings
from django.db import models

from apps.global_config.secrets import decrypt, encrypt
from apps.workspace.context import default_workspace_id, workspace_for_new_row, workspace_or_default
from apps.workspace.scoping import WorkspaceManager, workspace_field


class SavedSettings(models.Model):
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='+',
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        """The saved row, or None when the page was never saved."""
        return cls.objects.filter(pk=1).select_related('updated_by').first()


class WorkspaceSettings(SavedSettings):
    """Settings each workspace saves for itself: one row per workspace."""

    workspace = models.OneToOneField(
        'workspace.Workspace', on_delete=models.CASCADE, related_name='+',
        default=workspace_for_new_row,
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        models.Model.save(self, *args, **kwargs)

    @classmethod
    def load(cls):
        """The current workspace's row, or None when it never saved the page."""
        return cls.objects.filter(workspace_id=workspace_or_default()).select_related('updated_by').first()


def uses_env_fallback():
    """Only the default workspace falls back to the server's .env values."""
    return workspace_or_default() == default_workspace_id()


class StorageSettings(SavedSettings):
    """Cloudflare R2: where voice notes and uploaded files are kept."""

    account_id = models.CharField(max_length=64, blank=True)
    access_key_id = models.CharField(max_length=128, blank=True)
    secret_access_key_encrypted = models.TextField(blank=True)
    bucket_name = models.CharField(max_length=63, blank=True)
    public_url = models.URLField(max_length=300, blank=True)

    class Meta:
        db_table = 'global_storage_settings'
        verbose_name = 'Cloud storage settings'
        verbose_name_plural = 'Cloud storage settings'

    @property
    def secret_access_key(self):
        return decrypt(self.secret_access_key_encrypted)

    @secret_access_key.setter
    def secret_access_key(self, value):
        self.secret_access_key_encrypted = encrypt(value)


class EmailSettings(WorkspaceSettings):
    """SMTP server the CRM sends email through."""

    class Security(models.TextChoices):
        STARTTLS = 'starttls', 'STARTTLS'
        SSL = 'ssl', 'SSL'
        NONE = 'none', 'None'

    host = models.CharField(max_length=255, blank=True)
    port = models.PositiveIntegerField(default=587)
    security = models.CharField(max_length=10, choices=Security.choices, default=Security.STARTTLS)
    username = models.CharField(max_length=255, blank=True)
    password_encrypted = models.TextField(blank=True)
    from_email = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = 'global_email_settings'
        verbose_name = 'Email settings'
        verbose_name_plural = 'Email settings'

    @property
    def password(self):
        return decrypt(self.password_encrypted)

    @password.setter
    def password(self, value):
        self.password_encrypted = encrypt(value)


class TidyCalSettings(WorkspaceSettings):
    """TidyCal: the account whose bookings show on the Online counseling page.

    With a team set, the page shows only that team's bookings. With live
    updates on, webhook_id is the TidyCal webhook that tells the CRM when a
    booking changes, and the secret checks its posts.
    """

    api_token_encrypted = models.TextField(blank=True)
    team_id = models.PositiveIntegerField(null=True, blank=True)
    team_name = models.CharField(max_length=255, blank=True)
    webhook_id = models.PositiveBigIntegerField(null=True, blank=True)
    webhook_secret_encrypted = models.TextField(blank=True)

    class Meta:
        db_table = 'global_tidycal_settings'
        verbose_name = 'TidyCal settings'
        verbose_name_plural = 'TidyCal settings'

    @property
    def api_token(self):
        return decrypt(self.api_token_encrypted)

    @api_token.setter
    def api_token(self, value):
        self.api_token_encrypted = encrypt(value)

    @property
    def webhook_secret(self):
        return decrypt(self.webhook_secret_encrypted)

    @webhook_secret.setter
    def webhook_secret(self, value):
        self.webhook_secret_encrypted = encrypt(value)


class FonepaySettings(WorkspaceSettings):
    """Fonepay: students pay their fees online from the fee page.

    Off until an admin saves the merchant code and secret key, picks the
    account online payments go into and turns it on. Test mode uses Fonepay's
    test site, for a try with Fonepay's test details before going live.
    See apps.global_config.fonepay.
    """

    is_enabled = models.BooleanField(default=False)
    is_live = models.BooleanField(default=False)
    merchant_code = models.CharField(max_length=50, blank=True)
    secret_key_encrypted = models.TextField(blank=True)
    account = models.ForeignKey(
        'lead.PaymentAccount', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        db_table = 'global_fonepay_settings'
        verbose_name = 'Fonepay settings'
        verbose_name_plural = 'Fonepay settings'

    @property
    def secret_key(self):
        return decrypt(self.secret_key_encrypted)

    @secret_key.setter
    def secret_key(self, value):
        self.secret_key_encrypted = encrypt(value)


class OrganisationSettings(SavedSettings):
    """Who the CRM's emails, invoices and receipts come from."""

    name = models.CharField(max_length=255, blank=True)
    address = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    email = models.EmailField(blank=True)
    website = models.CharField(max_length=255, blank=True)
    # PAN or VAT registration number, printed on invoices and receipts.
    pan_number = models.CharField(max_length=50, blank=True)
    logo_url = models.URLField(max_length=500, blank=True)
    # Printed at the bottom of invoices and receipts.
    receipt_note = models.TextField(blank=True)

    class Meta:
        db_table = 'global_organisation_settings'
        verbose_name = 'Organisation details'
        verbose_name_plural = 'Organisation details'


class CertificateSettings(SavedSettings):
    """Who signs the completion certificates, with the signature and stamp images."""

    signer_name = models.CharField(max_length=120, blank=True)
    signer_title = models.CharField(max_length=120, blank=True)
    signature_url = models.URLField(max_length=500, blank=True)
    stamp_url = models.URLField(max_length=500, blank=True)
    # The Google Chat space told about every certificate (and warned about a
    # future date). The link holds the space's key, so it is kept encrypted.
    chat_webhook_encrypted = models.TextField(blank=True)

    class Meta:
        db_table = 'global_certificate_settings'
        verbose_name = 'Certificate settings'
        verbose_name_plural = 'Certificate settings'


    @property
    def chat_webhook(self):
        return decrypt(self.chat_webhook_encrypted)

    @chat_webhook.setter
    def chat_webhook(self, value):
        self.chat_webhook_encrypted = encrypt(value) if value else ''


class LeadExportSettings(SavedSettings):
    """Leads exports: whether admins get an email after each one."""

    notify_admins = models.BooleanField(default=False)

    class Meta:
        db_table = 'global_lead_export_settings'
        verbose_name = 'Lead export settings'
        verbose_name_plural = 'Lead export settings'


class EmailLog(models.Model):
    """One row per email the CRM sends to a lead, student or counselor.

    The body is kept so staff can see what went out. A Teams sign-in email is
    kept with the password hidden.
    """

    workspace = workspace_field()
    objects = WorkspaceManager()

    class Kind(models.TextChoices):
        LEAD_ASSIGNED = 'lead_assigned', 'Lead assigned'
        ENROLLMENT_PENDING = 'enrollment_pending', 'Enrollment received'
        ENROLLMENT_CONFIRMED = 'enrollment_confirmed', 'Enrollment confirmed'
        PAYMENT_RECEIVED = 'payment_received', 'Payment received'
        INVOICE = 'invoice', 'Invoice'
        TEAMS_ACCOUNT = 'teams_account', 'Teams sign-in details'
        TEAMS_PENDING = 'teams_pending', 'Welcome (Teams later)'
        LEAD_EMAIL = 'lead_email', 'Email to lead'
        ENQUIRY_RECEIVED = 'enquiry_received', 'Enquiry received'
        COURSE_SYLLABUS = 'course_syllabus', 'Course syllabus'
        PAYMENT_REMINDER = 'payment_reminder', 'Payment reminder'
        LEADS_EXPORTED = 'leads_exported', 'Leads exported'
        CERTIFICATE = 'certificate', 'Certificate'

    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        SENT = 'sent', 'Sent'
        FAILED = 'failed', 'Failed'
        SKIPPED = 'skipped', 'Not sent'

    kind = models.CharField(max_length=30, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    to_email = models.EmailField()
    cc = models.JSONField(default=list, blank=True)
    # Replies go here instead of the organisation's email: the counselor who wrote it.
    reply_to = models.EmailField(blank=True, default='')
    subject = models.CharField(max_length=255)
    body_html = models.TextField()
    body_text = models.TextField()
    error = models.TextField(blank=True)
    lead = models.ForeignKey(
        'lead.Lead', on_delete=models.SET_NULL, null=True, blank=True, related_name='emails',
    )
    enrollment = models.ForeignKey(
        'lead.Enrollment', on_delete=models.SET_NULL, null=True, blank=True, related_name='emails',
    )
    # Sent as a PDF attachment.
    invoice = models.ForeignKey(
        'invoices.Invoice', on_delete=models.SET_NULL, null=True, blank=True, related_name='emails',
    )
    certificate = models.ForeignKey(
        'course.Certificate', on_delete=models.SET_NULL, null=True, blank=True, related_name='emails',
    )
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'email_log'
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['lead', '-created_at'])]

    def __str__(self):
        return f'{self.get_kind_display()} to {self.to_email} ({self.status})'


class EmailDesign(WorkspaceSettings):
    """How the CRM's emails look: logo, colour, social links, help box, footer,
    signature and the links in the Teams email. A workspace that never saved
    it uses the default workspace's (see apps.global_config.email_design)."""

    logo_url = models.URLField(max_length=500)
    brand_color = models.CharField(max_length=7)
    # [{"network": "facebook", "url": "...", "icon": "..."}], in the order shown.
    socials = models.JSONField(default=list, blank=True)
    help_phones = models.JSONField(default=list, blank=True)
    help_email = models.EmailField(blank=True)
    contact_email = models.EmailField(blank=True)
    signoff = models.CharField(max_length=120, blank=True)
    copyright_name = models.CharField(max_length=120, blank=True)
    credit_name = models.CharField(max_length=120, blank=True)
    credit_url = models.URLField(max_length=300, blank=True)
    counselling_url = models.URLField(max_length=500, blank=True)
    note_icon_url = models.URLField(max_length=500, blank=True)
    teams_setup_url = models.URLField(max_length=500, blank=True)
    vscode_guide_url = models.URLField(max_length=500, blank=True)
    code_of_conduct_url = models.URLField(max_length=500, blank=True)
    signature_on = models.BooleanField(default=False)
    signature_name = models.CharField(max_length=120, blank=True)
    signature_title = models.CharField(max_length=120, blank=True)
    signature_phone = models.CharField(max_length=50, blank=True)
    signature_email = models.EmailField(blank=True)
    signature_address = models.CharField(max_length=255, blank=True)
    signature_website = models.CharField(max_length=255, blank=True)
    signature_photo_url = models.URLField(max_length=500, blank=True)

    class Meta:
        db_table = 'global_email_design'
        verbose_name = 'Email design'
        verbose_name_plural = 'Email design'


class AutoEmail(models.Model):
    """An automatic email's settings in one workspace: on or off, its words and
    who is copied. A blank subject, message, closing or sign-off uses the
    built-in text (apps.lead.auto_emails); with no row the email is as built."""

    workspace = workspace_field()
    objects = WorkspaceManager()

    kind = models.CharField(max_length=30, choices=EmailLog.Kind.choices)
    enabled = models.BooleanField(default=True)
    subject = models.CharField(max_length=255, blank=True)
    message = models.TextField(blank=True)
    closing = models.TextField(blank=True)
    signoff = models.CharField(max_length=120, blank=True)
    cc = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        db_table = 'auto_emails'
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'kind'], name='auto_email_once_per_workspace'),
        ]

    def __str__(self):
        return self.get_kind_display()
