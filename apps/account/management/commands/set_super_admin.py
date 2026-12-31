"""Hand the super admin over to another user (requirement 18).

    python manage.py set_super_admin new.owner@example.com

The user must exist and be switched on. The old super admin becomes a user
with the Administrator role (every right) and every workspace.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.account import super_admin
from apps.account.models import User


class Command(BaseCommand):
    help = 'Make this user the one super admin; any other superuser gets the Administrator role.'

    def add_arguments(self, parser):
        parser.add_argument('email')

    def handle(self, *args, email, **options):
        user = User.objects.filter(email__iexact=email.strip()).first()
        if user is None:
            raise CommandError(f'No user signs in with {email}.')
        try:
            others = super_admin.hand_over(user)
        except ValueError as error:
            raise CommandError(str(error))
        self.stdout.write(self.style.SUCCESS(f'{user.email} is the super admin.'))
        for other in others:
            self.stdout.write(f'{other.email} is now a user with the {super_admin.ADMIN_ROLE} role.')
