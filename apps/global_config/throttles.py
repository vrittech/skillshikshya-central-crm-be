"""Rate limits for the doors anyone can knock on: sign in, password reset, the lead intake
and the student fee page.

Rates are in REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']. Behind the frontend's
nginx, set NUM_PROXIES=1 so the client's own address is used, not nginx's.
Sign in and password reset count per address and email, so one office
sharing an address isn't locked out by one person's typos.
"""
from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle


class _PerAddress(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


class _PerAddressAndEmail(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        email = str(request.data.get('email', '')).strip().lower()
        return self.cache_format % {'scope': self.scope, 'ident': f'{self.get_ident(request)}:{email}'}


class LoginThrottle(_PerAddressAndEmail):
    scope = 'login'


class PasswordResetThrottle(_PerAddressAndEmail):
    scope = 'password_reset'


class LeadIntakeThrottle(_PerAddress):
    """Per address, except for callers with a right token: the website's
    server and Google's form scripts send many leads from one address."""
    scope = 'lead_intake'

    def allow_request(self, request, view):
        from apps.lead.intake import token_ok

        if (settings.LEAD_INTAKE_TOKEN or settings.FORM_INTAKE_TOKEN) and token_ok(request):
            return True
        return super().allow_request(request, view)


class FeePageThrottle(_PerAddress):
    scope = 'fee_page'


class FeePayThrottle(_PerAddress):
    """Starting an online payment on the fee page."""
    scope = 'fee_pay'


class CertificateCheckThrottle(_PerAddress):
    scope = 'certificate_check'
