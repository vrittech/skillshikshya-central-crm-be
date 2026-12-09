from django.urls import path, include
from rest_framework.routers import DefaultRouter
from apps.course.public import verify_certificate
from apps.course.views import BatchViewSet, CertificateViewSet, CourseBatchViewSet, CourseCategoryViewSet, CourseViewSet

router = DefaultRouter()
router.register(r'courses', CourseViewSet)
router.register(r'batches', BatchViewSet)
router.register(r'course-batches', CourseBatchViewSet)
router.register(r'course-categories', CourseCategoryViewSet)
router.register(r'certificates', CertificateViewSet)

urlpatterns = [
    path('public/certificates/<str:number>/', verify_certificate, name='certificate-verify'),
    path('', include(router.urls)),
]