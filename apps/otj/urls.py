from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.otj.views import OtjBatchViewSet, OtjMemberViewSet, OtjPaymentViewSet, PartnerViewSet

router = DefaultRouter()
router.register(r'otj-partners', PartnerViewSet, basename='otj-partner')
router.register(r'otj-batches', OtjBatchViewSet, basename='otj-batch')
router.register(r'otj-members', OtjMemberViewSet, basename='otj-member')
router.register(r'otj-payments', OtjPaymentViewSet, basename='otj-payment')

urlpatterns = [
    path('', include(router.urls)),
]
