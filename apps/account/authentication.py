from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, AuthenticationFailed

from apps.live.events import set_actor
from apps.workspace.access import pick_request_workspace


class CookieJWTAuthentication(JWTAuthentication):
    def authenticate(self, request):
        result = self._authenticate(request)
        if result is not None:
            # Requests work in the workspace the app picked (X-Workspace).
            pick_request_workspace(request, result[0])
            # Others see who made this request's changes (apps.live).
            set_actor(result[0])
        return result

    def _authenticate(self, request):
        raw_token = request.COOKIES.get('access_token')
        if raw_token:
            try:
                validated_token = self.get_validated_token(raw_token)
                user = self.get_user(validated_token)
                return (user, validated_token)
            except (InvalidToken, AuthenticationFailed):
                return None
        return super().authenticate(request)
