from django.contrib import admin

from apps.otj.models import OtjBatch, OtjMember, OtjPayment, Partner


@admin.register(Partner)
class PartnerAdmin(admin.ModelAdmin):
    list_display = ('name', 'kind', 'phone', 'email', 'is_active')
    search_fields = ('name', 'contact_person', 'phone', 'email')


@admin.register(OtjBatch)
class OtjBatchAdmin(admin.ModelAdmin):
    list_display = ('name', 'partner', 'status', 'fee_per_student', 'start_date')
    list_filter = ('status',)


@admin.register(OtjMember)
class OtjMemberAdmin(admin.ModelAdmin):
    list_display = ('lead', 'otj_batch', 'fee', 'enrollment')
    raw_id_fields = ('lead', 'enrollment')


@admin.register(OtjPayment)
class OtjPaymentAdmin(admin.ModelAdmin):
    list_display = ('partner', 'amount', 'payment_date', 'voided_at')
    readonly_fields = [f.name for f in OtjPayment._meta.fields]
