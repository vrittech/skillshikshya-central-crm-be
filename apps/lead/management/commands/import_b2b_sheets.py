import tempfile
import urllib.request
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from apps.lead import b2b_sheets
from apps.lead.models import Lead, LeadCall
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace

LABELS = [
    ('lead', 'organizations added'), ('contact', 'contacts'), ('call', 'calls'), ('visit', 'visits'),
    ('training', 'trainings'), ('payment', 'training payments'), ('mentor_cost', 'mentor costs'),
    ('mentor', 'mentors added'), ('expense', 'expenses'),
]


class Command(BaseCommand):
    help = (
        "Bring the B2B team's four old Google Sheets (call log, mail lists, money, visits) into the "
        'B2B workspace. Without --commit it only reports what it would do and keeps nothing.'
    )

    def add_arguments(self, parser):
        for kind in b2b_sheets.SHEET_IDS:
            parser.add_argument(f'--{kind}', metavar='XLSX', help=f'The {kind} sheet saved as .xlsx.')
        parser.add_argument('--download', action='store_true', help='Fetch the four sheets from Google instead.')
        parser.add_argument('--commit', action='store_true', help='Keep what is made.')
        parser.add_argument('--by', metavar='EMAIL', help='The user shown as having added the rows.')
        parser.add_argument('--workspace', default='b2b', help='Workspace slug (default b2b).')
        parser.add_argument('--undo', metavar='MANIFEST', help='Delete what an import made (its manifest key).')

    def handle(self, *args, **options):
        workspace = Workspace.objects.filter(slug=options['workspace']).first()
        if workspace is None:
            raise CommandError(f'No workspace {options["workspace"]!r}.')
        if options['undo']:
            counts = b2b_sheets.undo(options['undo'])
            self.stdout.write('Deleted: ' + ', '.join(f'{n} {k}' for k, n in counts.items()))
            return
        done = LeadCall._base_manager.filter(lead__workspace=workspace, caller=b2b_sheets.CALLER).exists()
        if done and options['commit']:
            raise CommandError('The old sheets are already in this workspace. Undo that import first (--undo).')
        by = None
        if options['by']:
            by = get_user_model().objects.filter(email__iexact=options['by']).first()
            if by is None:
                raise CommandError(f'No user {options["by"]!r}.')

        with tempfile.TemporaryDirectory() as folder:
            paths = {}
            for kind, sheet_id in b2b_sheets.SHEET_IDS.items():
                if options['download']:
                    paths[kind] = Path(folder) / f'{kind}.xlsx'
                    url = f'https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx'
                    with urllib.request.urlopen(url, timeout=120) as reply:  # noqa: S310 (fixed Google address)
                        paths[kind].write_bytes(reply.read())
                elif options[kind]:
                    paths[kind] = Path(options[kind])
                else:
                    raise CommandError(f'Give --{kind} or --download.')
            tabs = {kind: b2b_sheets.load(path) for kind, path in paths.items()}

        with use_workspace(workspace.id):
            existing = list(Lead.objects.filter(is_deleted=False).exclude(full_name=''))
        users = list(b2b_sheets.users_for_matching())
        book = b2b_sheets.read(**tabs, existing=existing, users=users)
        counts, manifest = b2b_sheets.run(book, workspace=workspace, by=by, commit=options['commit'])

        out = self.stdout.write
        out('Saved.' if options['commit'] else 'Dry run: nothing was kept. Add --commit to keep it.')
        if done:
            out('The old sheets are already in this workspace, so --commit would be refused.')
        out(f'Into {workspace.name}: ' + ', '.join(f'{counts.get(k, 0)} {label}' for k, label in LABELS))
        out(f'{counts.get("organizations already in B2B", 0)} organizations were already in B2B '
            f'and got the sheets\' rows.')
        for key in ('trainings added for a mentor payment', 'payments left out (no date)'):
            if counts.get(key):
                out(f'{counts[key]} {key}.')
        if manifest:
            out(f'Manifest (for --undo): {manifest}')
        if book.similar:
            out('\nMatched by a similar name (check these):')
            for written, matched in sorted(set(book.similar)):
                out(f'  {written!r} -> {matched!r}')
        if book.unknown_people:
            out('\nTeam names with no user (kept in the visit notes):')
            for name, n in book.unknown_people.most_common():
                out(f'  {name} x{n}')
        if book.skipped:
            out('\nRows left out:')
            for reason, n in sorted(book.skipped.items()):
                out(f'  {reason}: {n}')
