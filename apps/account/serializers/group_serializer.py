from django.contrib.auth.models import Group, Permission
from rest_framework import serializers

from apps.account.rights import missing_rights, offered
from apps.global_config.permissions import is_super_admin


class GroupSerializer(serializers.ModelSerializer):
    permissions = serializers.PrimaryKeyRelatedField(
        many=True, queryset=Permission.objects.all(), required=False
    )

    class Meta:
        model = Group
        fields = ['id', 'name', 'permissions']
        # validate_name checks for duplicates, with a role-worded message.
        extra_kwargs = {'name': {'validators': []}}

    def validate_name(self, value):
        # "counselor" next to "Counselor" would look like the same role.
        taken = Group.objects.filter(name__iexact=value)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError('A role with this name already exists.')
        return value

    def validate_permissions(self, value):
        """Anyone but the super admin gives or takes away only rights the Roles
        screen offers and they hold themselves, so a role can't be made
        stronger than its editor."""
        request = self.context.get('request')
        actor = getattr(request, 'user', None)
        if actor is None or not actor.is_authenticated or is_super_admin(actor):
            return value
        before = set(self.instance.permissions.all()) if self.instance is not None else set()
        changed = before ^ set(value)
        allowed = set(offered().filter(pk__in=[p.pk for p in changed]))
        if changed - allowed:
            raise serializers.ValidationError('Some of these rights can’t be given to a role.')
        missing = missing_rights(actor, Permission.objects.filter(pk__in=[p.pk for p in changed]).select_related(
            'content_type'))
        if missing:
            raise serializers.ValidationError(f'You can only give or take away rights you have yourself: {missing}.')
        return value
