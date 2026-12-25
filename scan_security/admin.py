from django.contrib import admin

from .models import ScanEvent, ScanSession, SecuritySettings


@admin.register(SecuritySettings)
class SecuritySettingsAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return not SecuritySettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ScanEvent)
class ScanEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'qr_id', 'kind', 'action', 'state', 'token_status', 'would_block')
    list_filter = ('kind', 'state', 'would_block', 'token_status')
    search_fields = ('qr_id',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(ScanSession)
class ScanSessionAdmin(ScanEventAdmin):
    list_display = ('created_at', 'qr_id', 'state', 'reasons', 'distance_m', 'accuracy_m', 'expires_at')
    list_filter = ('state',)
