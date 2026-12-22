from rest_framework import serializers
from apps.account.models import User
from apps.account.tokens import sign_out_everywhere
from apps.workspace.access import open_workspace_ids, open_workspaces
from apps.workspace.models import Workspace
from apps.workspace.serializers import WorkspaceSerializer


def _is_admin(user):
    return user is not None and (user.is_staff or user.is_superuser)


class UserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False)
    # Administrator: is_staff and is_superuser together, as createsuperuser makes them.
    is_admin = serializers.BooleanField(write_only=True, required=False)
    user_permissions = serializers.SerializerMethodField()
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
        """Who may give which rights.

        Staff may do anything, except that only a superuser edits a superuser.
        Only an administrator (a superuser) makes or removes administrators,
        and never their own rights, so there is always one left.
        Other users with add/change user rights (e.g. a manager):
        - can't edit staff, or change their own roles, workspaces or active state;
        - can't give a role with a right they don't have themselves.
        """
        request = self.context.get('request')
        actor = getattr(request, 'user', None)
        target = self.instance
        admin = attrs.pop('is_admin', None)
        if actor is None or not actor.is_authenticated:
            return attrs
        if target is not None and target.is_superuser and not actor.is_superuser:
            raise serializers.ValidationError('Only a superuser can change a superuser.')
        if admin is not None and admin != _is_admin(target):
            # Only an administrator makes or removes one, never their own, so one always stays.
            if not actor.is_superuser:
                raise serializers.ValidationError(
                    {'is_admin': ['Only an administrator can make or remove administrators.']})
            if target is not None and target.pk == actor.pk:
                raise serializers.ValidationError(
                    {'is_admin': ['You can’t remove your own administrator rights.']})
            attrs['is_staff'] = attrs['is_superuser'] = admin
        if actor.is_staff or actor.is_superuser:
            return attrs

        if target is not None and target.is_staff:
            raise serializers.ValidationError('Only staff can change a staff user.')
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
    user_permissions = serializers.SerializerMethodField()
    # The workspaces this user may open, for the switcher.
    open_workspaces = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'name', 'email', 'is_staff', 'is_superuser', 'groups',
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
