from rest_framework import serializers

from apps.workspace import manage
from apps.workspace.models import Workspace


class WorkspaceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Workspace
        fields = ['id', 'slug', 'name', 'is_default']


class ManagedWorkspaceSerializer(serializers.ModelSerializer):
    """A workspace on Settings › Workspaces: what it holds and whether it can go."""

    counts = serializers.SerializerMethodField()
    users_count = serializers.SerializerMethodField()
    blocked_reason = serializers.SerializerMethodField()

    class Meta:
        model = Workspace
        fields = ['id', 'slug', 'name', 'is_default', 'position', 'counts', 'users_count', 'blocked_reason']
        read_only_fields = ['slug', 'is_default', 'position']

    def get_counts(self, obj):
        return manage.counts(obj)

    def get_users_count(self, obj):
        from apps.account.models import User
        from apps.workspace.access import can_open_q

        return User.objects.filter(can_open_q(obj.id), is_active=True).distinct().count()

    def get_blocked_reason(self, obj):
        return manage.blocked_reason(obj)

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Enter a name.')
        taken = Workspace.objects.filter(name__iexact=value)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError('A workspace with this name already exists.')
        return value


class NewWorkspaceSerializer(ManagedWorkspaceSerializer):
    # The workspace whose statuses, sources, campaigns, priorities and tags it starts with.
    copy_from = serializers.PrimaryKeyRelatedField(
        queryset=Workspace.objects.all(), required=False, allow_null=True, write_only=True,
    )

    class Meta(ManagedWorkspaceSerializer.Meta):
        fields = ManagedWorkspaceSerializer.Meta.fields + ['copy_from']
