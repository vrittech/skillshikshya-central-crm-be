import sys

from django.core.management.base import BaseCommand, CommandError

from apps.lead.ledger import import_rows, read_rows
from apps.workspace.context import use_workspace
from apps.workspace.models import Workspace


class Command(BaseCommand):
    help = (
        'Bring a tab of the old Google Sheet of enquiries (saved as CSV) into '
        'Ledger. Rows already brought in are skipped, so it can run again.'
    )

    def add_arguments(self, parser):
        parser.add_argument('csv_file', help='The tab saved as CSV; "-" reads it from standard input.')
        parser.add_argument('--sheet', required=True, help='The tab name, e.g. AllCourses.')
        parser.add_argument('--workspace', default=Workspace.B2C, help='Workspace slug (default b2c).')
        parser.add_argument('--dry-run', action='store_true', help='Count what would happen; save nothing.')

    def handle(self, *args, **options):
        workspace = Workspace.objects.filter(slug=options['workspace']).first()
        if workspace is None:
            raise CommandError(f'No workspace {options["workspace"]!r}.')
        if options['csv_file'] == '-':
            text = sys.stdin.read()
        else:
            with open(options['csv_file'], encoding='utf-8-sig') as f:
                text = f.read()
        rows, missing = read_rows(text, options['sheet'])
        if missing:
            raise CommandError(f'The file has no {", ".join(missing)} column.')
        with use_workspace(workspace.id):
            counts = import_rows(rows, sheet=options['sheet'], dry_run=options['dry_run'])
        label = 'Would bring in' if options['dry_run'] else 'Brought in'
        self.stdout.write(
            f'{label} {counts["rows_added"]} of {counts["rows"]} rows into {workspace.name}: '
            f'{counts["new_leads"]} new leads on Ledger, {counts["added_to_existing"]} existing leads got sheet rows, '
            f'{counts["already_in"]} rows were already in.'
        )
