from django.contrib.auth import authenticate

from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import AccessToken
from rest_framework_simplejwt.utils import get_md5_hash_password

from apps.account.models import User


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    username_field = 'email'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['email'] = serializers.EmailField(required=True)
        self.fields.pop('username', None)

    def validate(self, attrs):
        email = attrs.get('email')
        password = attrs.pop('password')

        if not email:
            raise serializers.ValidationError('Email is required.')

        user = authenticate(username=email, password=password)

        if user is None or not user.is_active:
            raise serializers.ValidationError(
                'Invalid email or password.',
            )
        if not user.email_verified:
            raise serializers.ValidationError('Confirm your email first: open the link in your invite.')

        self.user = user
        refresh = self.get_token(user)

        return {
            'access': str(refresh.access_token),
            'refresh': str(refresh),
        }


class CheckedRefreshSerializer(TokenRefreshSerializer):
    """Signs the user out at refresh when their account is gone or their
    password changed after sign-in."""

    def validate(self, attrs):
        try:
            data = super().validate(attrs)
        except User.DoesNotExist:
            # The account was deleted while signed in.
            raise AuthenticationFailed('Sign in again.')
        token = AccessToken(data['access'])
        user = User.objects.filter(pk=token['user_id']).first()
        if user is None:
            raise AuthenticationFailed('Sign in again.')
        if token.get(api_settings.REVOKE_TOKEN_CLAIM) != get_md5_hash_password(user.password):
            raise AuthenticationFailed('Your password was changed. Sign in again.')
        return data
