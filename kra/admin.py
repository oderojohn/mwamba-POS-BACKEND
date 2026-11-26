from django.contrib import admin

from .models import KraInvoice, KraLog


@admin.register(KraInvoice)
class KraInvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'document_type', 'status', 'customer_name', 'customer_pin',
                    'total_amount', 'created_at')
    list_filter = ('status', 'document_type')
    search_fields = ('invoice_number', 'customer_name', 'customer_pin', 'sale__receipt_number')
    readonly_fields = [f.name for f in KraInvoice._meta.fields]


@admin.register(KraLog)
class KraLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'kind', 'action', 'invoice_number', 'success', 'http_status', 'duration_ms')
    list_filter = ('kind', 'success', 'action')
    search_fields = ('invoice_number', 'message', 'endpoint')
    readonly_fields = [f.name for f in KraLog._meta.fields]
