"""KRA eTIMS documents (tax invoices and credit notes) sent through Bizkit.

Only sales the cashier chooses get a KRA invoice. Invoices and credit notes
share one gap-free number sequence and are transmitted strictly in number
order (eTIMS requires chronological submission).
"""
import re

from django.core.exceptions import ValidationError
from django.db import models

KRA_PIN_RE = re.compile(r'^[A-Z]\d{9}[A-Z]$')


def validate_kra_pin(value):
    if value and not KRA_PIN_RE.match(value):
        raise ValidationError('Enter a valid KRA PIN, e.g. P051234567Q')


# KRA eTIMS tax types (standard eTIMS codes) and their VAT rates
TAX_TYPES = [
    ('A', 'Exempt'),
    ('B', 'VAT 16%'),
    ('C', 'Zero-rated'),
    ('D', 'Non-VAT'),
    ('E', 'VAT 8%'),
]
TAX_RATES = {'A': 0, 'B': 16, 'C': 0, 'D': 0, 'E': 8}


class FiscalSequence(models.Model):
    """Gap-free counter for KRA document numbers (row-locked when used)."""
    name = models.CharField(max_length=30, unique=True)
    last_number = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f'{self.name}: {self.last_number}'


class KraInvoice(models.Model):
    INVOICE = 'invoice'
    CREDIT_NOTE = 'credit_note'
    DOCUMENT_TYPES = [(INVOICE, 'Tax invoice'), (CREDIT_NOTE, 'Credit note')]

    PENDING, SENT, CONFIRMED, FAILED = 'pending', 'sent', 'confirmed', 'failed'
    STATUSES = [
        (PENDING, 'Waiting to send'),
        (SENT, 'Sent to Bizkit'),
        (CONFIRMED, 'Confirmed by KRA'),
        (FAILED, 'Failed'),
    ]

    document_type = models.CharField(max_length=20, choices=DOCUMENT_TYPES, default=INVOICE)
    invoice_number = models.PositiveIntegerField(unique=True)
    sale = models.ForeignKey('sales.Sale', on_delete=models.PROTECT, related_name='kra_documents')
    return_record = models.ForeignKey('sales.Return', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='kra_credit_notes')
    original = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='credit_notes')

    customer_name = models.CharField(max_length=200, blank=True)
    customer_pin = models.CharField(max_length=11, blank=True, validators=[validate_kra_pin])

    taxable_amount = models.DecimalField(max_digits=14, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)
    tax_breakdown = models.JSONField(default=list)
    lines = models.JSONField(default=list)  # snapshot of what was invoiced

    status = models.CharField(max_length=20, choices=STATUSES, default=PENDING, db_index=True)
    error = models.TextField(blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    request_payload = models.JSONField(null=True, blank=True)
    response_payload = models.JSONField(null=True, blank=True)

    # returned by Bizkit / eTIMS
    etims_reference = models.CharField(max_length=100, blank=True)
    receipt_signature = models.CharField(max_length=200, blank=True)
    internal_data = models.CharField(max_length=200, blank=True)
    cu_serial_number = models.CharField(max_length=100, blank=True)
    cu_invoice_number = models.CharField(max_length=100, blank=True)
    cu_datetime = models.CharField(max_length=50, blank=True)
    total_receipt_number = models.CharField(max_length=100, blank=True)
    current_receipt_number = models.CharField(max_length=100, blank=True)

    created_by = models.ForeignKey('users.UserProfile', on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-invoice_number']
        constraints = [
            models.UniqueConstraint(fields=['sale'], condition=models.Q(document_type='invoice'),
                                    name='one_kra_invoice_per_sale'),
        ]

    def __str__(self):
        return f'KRA {self.document_type} #{self.invoice_number} ({self.status})'


class KraLog(models.Model):
    """Every Bizkit request/response, webhook received and document event, kept for audit."""
    REQUEST, WEBHOOK, EVENT = 'request', 'webhook', 'event'
    KINDS = [(REQUEST, 'Request to Bizkit'), (WEBHOOK, 'Webhook from Bizkit'), (EVENT, 'Document event')]

    kind = models.CharField(max_length=10, choices=KINDS, db_index=True)
    action = models.CharField(max_length=50)            # e.g. save-transaction-sale, issued, confirmed
    invoice = models.ForeignKey(KraInvoice, on_delete=models.SET_NULL, null=True, blank=True, related_name='logs')
    invoice_number = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    endpoint = models.CharField(max_length=300, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    success = models.BooleanField(default=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    message = models.TextField(blank=True)
    request = models.JSONField(null=True, blank=True)
    response = models.JSONField(null=True, blank=True)
    user = models.ForeignKey('users.UserProfile', on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.kind} {self.action} #{self.invoice_number} {"ok" if self.success else "FAILED"}'
