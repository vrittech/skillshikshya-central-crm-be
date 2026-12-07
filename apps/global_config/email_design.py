"""How the CRM's emails look, from Email templates › Design.

design() is what every email uses: the workspace's saved design, else the
default workspace's, else the built-in one below (the website's design, with
the links and icons the website's emails use).
"""
from dataclasses import asdict, dataclass, field, fields, replace

from apps.global_config.models import EmailDesign
from apps.workspace.context import default_workspace_id

ICONS = 'https://ik.imagekit.io/nxb9qwf3j456'

# Each network the design offers, with its label and the icon it starts with.
NETWORKS = {
    'facebook': ('Facebook', f'{ICONS}/fb.png?updatedAt=1757533279199'),
    'instagram': ('Instagram', f'{ICONS}/insta.png?updatedAt=1757533139585'),
    'whatsapp': ('WhatsApp', f'{ICONS}/wattsaap.png?updatedAt=1757533601848'),
    'linkedin': ('LinkedIn', f'{ICONS}/linkedin.png?updatedAt=1757533651972'),
    'messenger': ('Messenger', f'{ICONS}/messenger.png?updatedAt=1757533673088'),
    'youtube': ('YouTube', f'{ICONS}/youtube.png?updatedAt=1757533693148'),
    'tiktok': ('TikTok', ''),
    'x': ('X', ''),
    'website': ('Website', ''),
}

DEFAULT_SOCIALS = [
    {'network': 'facebook', 'url': 'https://www.facebook.com/skillshikshya'},
    {'network': 'instagram', 'url': 'https://www.instagram.com/skillshikshya/'},
    {'network': 'whatsapp', 'url': 'https://api.whatsapp.com/send?phone=+9779868730959'},
    {'network': 'linkedin', 'url': 'https://www.linkedin.com/company/skillshikshya/'},
    {'network': 'messenger', 'url': 'https://m.me/skillshikshya'},
    {'network': 'youtube', 'url': 'https://www.youtube.com/@skillshikshyaNP'},
]


def _with_icons(socials):
    return [{**s, 'icon': s.get('icon') or NETWORKS.get(s['network'], ('', ''))[1]} for s in socials]


@dataclass(frozen=True)
class Design:
    logo_url: str = 'https://pub-c598c3efc3aa431ea9c675a7a27196a7.r2.dev/green%20png%20copy.png'
    brand_color: str = '#1da077'
    socials: list = field(default_factory=lambda: _with_icons(DEFAULT_SOCIALS))
    help_phones: list = field(default_factory=lambda: ['9868730959', '9860690241', '9766386584', '9868730955'])
    help_email: str = 'training@skillshikshya.com'
    contact_email: str = 'info@skillshikshya.com'
    signoff: str = 'The SkillShikshya Team'
    copyright_name: str = 'SkillShikshya'
    credit_name: str = 'Vrit Tech'
    credit_url: str = 'https://vrittechnologies.com/'
    counselling_url: str = 'https://skillshikshya.com/online-counselling'
    note_icon_url: str = f'{ICONS}/information-circle.png?updatedAt=1758172477513'
    teams_setup_url: str = 'https://www.youtube.com/watch?v=MGQywr7_9VI'
    vscode_guide_url: str = 'https://www.youtube.com/watch?v=1v3VuMnjkOI'
    code_of_conduct_url: str = 'https://docs.google.com/document/d/1VeSy3Oz6k4JOmtGgqJqTimzeN6-M8AP6/edit'
    signature_on: bool = False
    signature_name: str = ''
    signature_title: str = ''
    signature_phone: str = ''
    signature_email: str = ''
    signature_address: str = ''
    signature_website: str = ''
    signature_photo_url: str = ''

    @property
    def has_signature(self):
        return self.signature_on and bool(self.signature_name)


FIELDS = [f.name for f in fields(Design)]


def _from_row(row):
    values = {name: getattr(row, name) for name in FIELDS}
    values['socials'] = _with_icons(values['socials'] or [])
    return Design(**values)


def saved_design():
    """(the saved row in use, whether it is the default workspace's), or (None, False)."""
    row = EmailDesign.load()
    if row is not None:
        return row, False
    shared = EmailDesign.objects.filter(workspace_id=default_workspace_id()).first()
    return shared, shared is not None


def design():
    row, _ = saved_design()
    return _from_row(row) if row is not None else Design()


def design_with(changes):
    """The design in use with unsaved changes from the form, for a preview."""
    current = design()
    changes = {k: v for k, v in (changes or {}).items() if k in FIELDS}
    if 'socials' in changes:
        changes['socials'] = _with_icons(changes['socials'])
    return replace(current, **changes)


def as_dict(value):
    return asdict(value)
