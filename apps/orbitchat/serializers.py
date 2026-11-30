"""Settings › Orbit chat forms. The password is write-only: blank keeps the saved one."""
from rest_framework import serializers

from apps.branch.models import Branch


class OrbitChatSettingsSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=255)
    password = serializers.CharField(
        max_length=256, required=False, allow_blank=True, write_only=True, trim_whitespace=False,
    )
    branch_id = serializers.PrimaryKeyRelatedField(
        queryset=Branch.objects.filter(is_active=True), source='branch',
        error_messages={'null': 'Pick a branch.', 'required': 'Pick a branch.'},
    )


class OrbitChatTestSerializer(serializers.Serializer):
    """The sign-in as typed (blank fields use the saved ones)."""

    email = serializers.EmailField(max_length=255, required=False, allow_blank=True)
    password = serializers.CharField(
        max_length=256, required=False, allow_blank=True, write_only=True, trim_whitespace=False,
    )
