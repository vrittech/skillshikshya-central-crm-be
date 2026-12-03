from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode

from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
    TokenBlacklistView,
)
from apps.account.models import User
from apps.account.serializers.auth_serializers import (
    CheckedRefreshSerializer, CustomTokenObtainPairSerializer,
)
from apps.account.serializers.user_serializer import UserSerializer, UserMiniSerializer
from apps.account.tasks import (
    send_invite_email_task, send_password_changed_email_task, send_reset_link_email_task,
)
from apps.account.tokens import invite_tokens, set_auth_cookies, sign_out_everywhere
from apps.global_config.permissions import IsStaffOrHasPermission, PublicReads
from apps.global_config.throttles import LoginThrottle, PasswordResetThrottle


class RegisterView(APIView):
    permission_classes = [IsStaffOrHasPermission]
    queryset = User.objects.none()

    def post(self, request):
        """Add a user and email them an invite. The person adding stays signed in as themselves."""
        serializer = UserSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        inviter = request.user.name
        transaction.on_commit(lambda: send_invite_email_task.delay(user.pk, inviter))
        return Response(
            {
                'message': f'Invite sent to {user.email}.',
                'user': UserSerializer(user).data,
            },
            status=status.HTTP_201_CREATED,
        )


INVITE_GONE = 'This invite link is invalid or has expired. Ask an admin to send a new one.'


def _invited(uid, token):
    """The user an invite link is for, or None when it doesn't work (any more)."""
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uid or '')), email_verified=False)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        return None
    return user if invite_tokens.check_token(user, token or '') else None


class AcceptInviteView(APIView):
    """The page an invite links to: GET shows who it's for, POST sets the password.

    Setting it confirms the email; only then can the user sign in.
    """
    permission_classes = [PublicReads]
    authentication_classes = []

    def get(self, request):
        user = _invited(request.query_params.get('uid'), request.query_params.get('token'))
        if user is None:
            return Response({'detail': INVITE_GONE}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'name': user.name, 'email': user.email})

    def post(self, request):
        user = _invited(request.data.get('uid'), request.data.get('token'))
        if user is None:
            return Response({'detail': INVITE_GONE}, status=status.HTTP_400_BAD_REQUEST)
        new_password = request.data.get('new_password') or ''
        if new_password != (request.data.get('confirm_new_password') or ''):
            return Response({'detail': 'The passwords do not match.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            validate_password(new_password, user)
        except ValidationError as e:
            return Response({'detail': ' '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
        user.set_password(new_password)
        user.email_verified = True
        user.save(update_fields=['password', 'email_verified', 'updated_at'])
        return Response({'detail': 'Your email is confirmed. Sign in with your new password.', 'email': user.email})


class CookieTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer
    throttle_classes = [LoginThrottle]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        response = Response(
            {'message': 'Login successful', 'user': UserMiniSerializer(serializer.user).data},
            status=status.HTTP_200_OK,
        )
        set_auth_cookies(
            response, serializer.validated_data.get('access'), serializer.validated_data.get('refresh'),
        )
        return response


class CookieTokenRefreshView(TokenRefreshView):
    serializer_class = CheckedRefreshSerializer

    def post(self, request, *args, **kwargs):
        data = request.data.copy()
        if 'refresh' not in data and 'refresh_token' in request.COOKIES:
            data['refresh'] = request.COOKIES['refresh_token']

        serializer = self.get_serializer(data=data)
        try:
            serializer.is_valid(raise_exception=True)
        except TokenError as e:
            # Expired, blacklisted or malformed: 401, as simplejwt's own view does.
            raise InvalidToken(e.args[0]) from e

        response = Response(
            {'message': 'Token refreshed'},
            status=status.HTTP_200_OK,
        )
        set_auth_cookies(
            response, serializer.validated_data.get('access'), serializer.validated_data.get('refresh'),
        )
        return response


class CookieTokenBlacklistView(TokenBlacklistView):
    def post(self, request, *args, **kwargs):
        data = request.data.copy()
        if 'refresh' not in data and 'refresh_token' in request.COOKIES:
            data['refresh'] = request.COOKIES['refresh_token']

        # Validating the token is what blacklists it. Signing out always
        # clears the cookies, even when the token is missing, expired or
        # already blacklisted, as there is nothing left to blacklist then.
        serializer = self.get_serializer(data=data)
        try:
            serializer.is_valid()
        except TokenError:
            pass

        response = Response(
            {'message': 'Logged out successfully'},
            status=status.HTTP_200_OK,
        )
        response.delete_cookie('access_token', path='/')
        response.delete_cookie('refresh_token', path='/')
        return response


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        old_password = request.data.get('old_password')
        new_password = request.data.get('new_password')
        confirm_new_password = request.data.get('confirm_new_password')

        if not all([old_password, new_password, confirm_new_password]):
            return Response(
                {'detail': 'All fields are required: old_password, new_password, confirm_new_password.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if new_password != confirm_new_password:
            return Response(
                {'detail': 'New passwords do not match.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user
        if not user.check_password(old_password):
            return Response(
                {'detail': 'Old password is incorrect.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(new_password)
        user.save()
        # Every other device is signed out; this one gets new cookies.
        sign_out_everywhere(user)

        send_password_changed_email_task.delay(user.email, user.name)

        response = Response(
            {'detail': 'Password changed successfully.'},
            status=status.HTTP_200_OK,
        )
        refresh = RefreshToken.for_user(user)
        set_auth_cookies(response, refresh.access_token, refresh)
        return response


class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetThrottle]

    def post(self, request):
        email = request.data.get('email')
        if not email:
            return Response(
                {'detail': 'Email is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        response_data = {
            'detail': 'If this email exists, a password reset link has been sent.'
        }

        if User.objects.filter(email=email).exists():
            user = User.objects.get(email=email)
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_link = f"{settings.FRONTEND_URL}/reset-password?uid={uid}&token={token}"
            send_reset_link_email_task.delay(email, reset_link)

            # Reset link is never returned in the API response (security).
            # Uncomment for local debugging only.
            # if settings.DEBUG:
            #     response_data['reset_link'] = reset_link

        return Response(response_data, status=status.HTTP_200_OK)


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        uid = request.data.get('uid')
        token = request.data.get('token')
        new_password = request.data.get('new_password')
        confirm_new_password = request.data.get('confirm_new_password')

        if not all([uid, token, new_password, confirm_new_password]):
            return Response(
                {'detail': 'All fields are required: uid, token, new_password, confirm_new_password.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if new_password != confirm_new_password:
            return Response(
                {'detail': 'New passwords do not match.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user_id = force_str(urlsafe_base64_decode(uid))
            user = User.objects.get(pk=user_id)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            return Response(
                {'detail': 'Invalid reset link.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not default_token_generator.check_token(user, token):
            return Response(
                {'detail': 'Invalid or expired reset link.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(new_password)
        user.email_verified = True  # the reset link reached them, so the email is theirs
        user.save()
        sign_out_everywhere(user)
        send_password_changed_email_task.delay(user.email, user.name)

        return Response(
            {'detail': 'Password reset successfully.'},
            status=status.HTTP_200_OK,
        )
