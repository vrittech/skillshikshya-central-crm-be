from django.contrib import admin

from apps.orbitchat.models import OrbitChatContact


@admin.register(OrbitChatContact)
class OrbitChatContactAdmin(admin.ModelAdmin):
    list_display = ('orbit_id', 'lead', 'made_lead', 'created_at')
    list_filter = ('made_lead',)
    search_fields = ('orbit_id', 'lead__full_name', 'lead__phone')
    readonly_fields = ('orbit_id', 'lead', 'made_lead', 'created_at')
