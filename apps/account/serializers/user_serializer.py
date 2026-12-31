from rest_framework import serializers
from apps.account.models import User
from apps.account.super_admin import rights_beyond
from apps.account.tokens import sign_out_everywhere
from apps.workspace.access import open_workspace_ids, open_workspaces
from apps.workspace.models import Workspace
from apps.workspace.serializers import WorkspaceSerializer

NO_NEW_SUPER_ADMIN = 'There is one super admin, handed over only on the server. Give roles instead.'


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False)
    # Before roles this made an administrator. Now only false is taken (and
    # ignored): there is one super admin, everyone else gets roles.
    is_admin = serializers.BooleanField(write_only=True, required=False)
    user_permissions = serializers.SerializerMethodField()
    is_super_admin = serializers.BooleanField(read_only=True)
    call_seconds_balance = serializers.IntegerField(read_only=True)

    class Meta:
        model = User
        exclude = ['branch']
        read_only_fields = [
            'is_staff', 'is_superuser', 'user_permissions', 'last_login', 'created_at', 'updated_at',
            'email_verified',
        ]

    def get_user_permissions(self, obj):
        return sorted(obj.get_all_permissions())

    def validate(self, attrs):
        # The sign-in email changes through Change email (apps.account.email_change), with a reason.
        if self.instance is not None and 'email' in attrs:
            if attrs['email'].lower() != self.instance.email.lower():
                raise serializers.ValidationError({'email': ['Use Change email to change the sign-in email.']})
            attrs.pop('email')
        return self._check_rights(attrs)

    def _check_rights(self, attrs):
        """Who may give which rights (requirement 18: one super admin, everyone else roles).

        - Nobody is made super admin here (`set_super_admin` on the server does it).
        - Only the super admin changes the super admin. The super admin may do
          everything else.
        - Anyone else with the user rights (account.change_user):
          - changes only users whose rights they all have themselves;
          - can't change their own roles, workspaces or active state;
          - gives only roles whose rights they all have, and only workspaces
            they can open.
        """
        request = self.context.get('request')
        actor = getattr(request, 'user', None)
        target = self.instance
        if attrs.pop('is_admin', None):
            raise serializers.ValidationError({'is_admin': [NO_NEW_SUPER_ADMIN]})
        if actor is None or not actor.is_authenticated:
            return attrs
        if target is not None and target.is_superuser and not actor.is_superuser:
            raise serializers.ValidationError('Only the super admin can change the super admin.')
        if actor.is_active and actor.is_superuser:
            if target is not None and target.pk == actor.pk and attrs.get('is_active') is False:
                raise serializers.ValidationError({'is_active': ['The super admin can’t be switched off.']})
            return attrs

        if target is not None and target.pk != actor.pk and rights_beyond(actor, target):
            raise serializers.ValidationError(
                f'You can’t change {target.name}: they have rights you don’t have.')
        if target is not None and target.pk == actor.pk:
            for field in ('groups', 'is_active', 'workspaces'):
                if field in attrs:
                    raise serializers.ValidationError(
                        {field: ['You can’t change your own roles, workspaces or active state.']}
                    )
        allowed = set(open_workspace_ids(actor))
        for workspace in attrs.get('workspaces') or []:
            if workspace.id not in allowed:
                raise serializers.ValidationError(
                    {'workspaces': [f'You can’t give access to {workspace.name}: you can’t open it yourself.']}
                )
        mine = actor.get_all_permissions()
        for group in attrs.get('groups') or []:
            rights = {
                f'{app}.{code}'
                for app, code in group.permissions.values_list('content_type__app_label', 'codename')
            }
            if not rights <= mine:
                raise serializers.ValidationError(
                    {'groups': [f'You can’t give the {group.name} role: it has rights you don’t have.']}
                )
        return attrs

    def create(self, validated_data):
        """A new user is invited: they confirm their email and set their own password."""
        groups = validated_data.pop('groups', [])
        # Without a choice, a new user can open every workspace.
        workspaces = validated_data.pop('workspaces', None) or Workspace.objects.all()
        validated_data.pop('password', None)
        user = User(**validated_data, email_verified=False)
        user.set_unusable_password()
        user.save()
        if groups:
            user.groups.set(groups)
        user.workspaces.set(workspaces)
        return user

    def update(self, instance, validated_data):
        groups = validated_data.pop('groups', None)
        workspaces = validated_data.pop('workspaces', None)
        password = validated_data.pop('password', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if groups is not None:
            instance.groups.set(groups)
        if workspaces is not None:
            instance.workspaces.set(workspaces)
        if password:
            instance.set_password(password)
        instance.save()
        if password:
            sign_out_everywhere(instance)
        return instance


class UserMiniSerializer(serializers.ModelSerializer):
    # Every right the user holds ('app.codename'); the super admin holds them all.
    user_permissions = serializers.SerializerMethodField()
    is_super_admin = serializers.BooleanField(read_only=True)
    # The workspaces this user may open, for the switcher.
    open_workspaces = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'name', 'email', 'is_super_admin', 'is_staff', 'is_superuser', 'groups',
            'user_permissions', 'open_workspaces',
        ]

    def get_user_permissions(self, obj):
        return sorted(obj.get_all_permissions())

    def get_open_workspaces(self, obj):
        return WorkspaceSerializer(open_workspaces(obj), many=True).data


class EmailChangeRequestSerializer(serializers.ModelSerializer):
    user_name = serializers.CharField(source='user.name', read_only=True)
    requested_by_name = serializers.CharField(source='requested_by.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)

    class Meta:
        from apps.account.models import EmailChangeRequest

        model = EmailChangeRequest
        fields = [
            'id', 'user', 'user_name', 'old_email', 'new_email', 'reason', 'status',
            'requested_by', 'requested_by_name', 'decided_by', 'decided_by_name', 'decided_at',
            'reject_reason', 'created_at',
        ]
        read_only_fields = fields


class AskEmailChangeSerializer(serializers.Serializer):
    new_email = serializers.EmailField(max_length=255)
    reason = serializers.CharField(max_length=1000)
