"""The public certificate check: anyone with the number sees whose it is."""
from django.http import Http404
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.response import Response

from apps.course.models import Certificate
from apps.global_config.permissions import PublicReads
from apps.global_config.throttles import CertificateCheckThrottle


@api_view(['GET'])
@authentication_classes([])
@permission_classes([PublicReads])
@throttle_classes([CertificateCheckThrottle])
def verify_certificate(request, number):
    cert = Certificate._base_manager.filter(number=str(number).strip().upper()[:20]).first()
    if cert is None:
        raise Http404
    from apps.global_config.mailer import organisation

    org = organisation()
    extra = {}
    # ?html=1: the certificate itself, for skillshikshya.com/verify-certificates to show.
    if request.query_params.get('html') in ('1', 'true') and not cert.is_cancelled:
        from apps.course.certificates import web_html

        extra['html'] = web_html(cert)
    return Response({
        'organisation': {'name': org.name, 'logo_url': org.logo_url},
        'number': cert.number,
        'student_name': cert.student_name,
        'course_name': cert.course_name,
        'batch_name': cert.batch_name,
        'start_date': cert.start_date,
        'completed_on': cert.completed_on,
        'status': 'cancelled' if cert.is_cancelled else 'valid',
        **extra,
    })
