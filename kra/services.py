"""KRA eTIMS tax invoices "on request", transmitted through Bizkit.

Flow
----
1. Checkout (or "issue later") calls ``issue_invoice`` inside the sale's
   transaction: the next number is taken from a locked, gap-free sequence and
   a ``KraInvoice`` (status *pending*) is stored with the VAT breakdown.
2. Returns and voids of an invoiced sale call ``issue_credit_note``.
3. After the transaction commits, ``transmit_pending`` sends waiting documents
   to Bizkit strictly in number order, registering products first.
4. Bizkit's webhook (``apply_webhook``) delivers the eTIMS signature and
   control-unit numbers; the document becomes *confirmed* and the receipt can
   show the QR code.
A Bizkit/KRA outage never blocks a sale: documents stay pending and are retried.
"""
import logging
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import bizkit
from .models import TAX_RATES, TAX_TYPES, FiscalSequence, KraInvoice, KraLog, KRA_PIN_RE

logger = logging.getLogger(__name__)
CENT = Decimal('0.01')
TAX_LABELS = dict(TAX_TYPES)
QR_BASE = 'https://etims.kra.go.ke/common/link/etims/receipt/indexEtimsReceptData?'


class KraError(ValueError):
    pass


def q(v):
    return Decimal(str(v)).quantize(CENT, rounding=ROUND_HALF_UP)


# ------------------------------------------------------------------ configuration

def business():
    return {
        'name': bizkit.setting('KRA_BUSINESS_NAME', 'MWAMBA LIQUOR'),
        'kra_pin': bizkit.setting('KRA_PIN'),
        'branch_code': bizkit.setting('KRA_BRANCH_CODE', '00'),
    }


def public_config():
    b = business()
    return {'enabled': bizkit.is_configured(), 'business_name': b['name'],
            'kra_pin': b['kra_pin'], 'branch_code': b['branch_code']}


def log_event(action, invoice=None, *, message='', success=True, user=None, data=None, kind=KraLog.EVENT):
    """Audit entry for anything that happens to a KRA document. Never raises."""
    try:
        return KraLog.objects.create(
            kind=kind, action=action, invoice=invoice,
            invoice_number=getattr(invoice, 'invoice_number', None),
            success=success, message=message[:4000], user=user,
            response=data if isinstance(data, (dict, list)) else None,
        )
    except Exception:  # noqa: BLE001
        logger.exception('Could not write KRA log')


def remember_buyer(name, pin, sale=None, user=None):
    """Save the buyer's name + KRA PIN as a customer so it never has to be retyped."""
    from customers.models import Customer
    if not pin:
        return None
    cust = Customer.objects.filter(kra_pin=pin).order_by('id').first()
    if cust is None:
        cust = Customer.objects.create(name=name or pin, kra_pin=pin, phone=None)
        log_event('buyer_saved', message=f'New buyer {cust.name} ({pin}) saved', user=user)
    elif name and cust.name != name:
        Customer.objects.filter(pk=cust.pk).update(name=name)
        cust.name = name
    if sale is not None and not sale.customer_id:
        sale.customer = cust
        sale.save(update_fields=['customer'])
    return cust


def clean_pin(pin):
    pin = (pin or '').strip().upper()
    if pin and not KRA_PIN_RE.match(pin):
        raise KraError('Enter a valid KRA PIN, e.g. P051234567Q')
    return pin


# ------------------------------------------------------------------ numbering & amounts

def _next_number():
    """Next document number from a row-locked sequence (call inside a transaction)."""
    seq, _ = FiscalSequence.objects.get_or_create(name='kra_documents')
    seq = FiscalSequence.objects.select_for_update().get(pk=seq.pk)
    seq.last_number += 1
    seq.save(update_fields=['last_number'])
    return seq.last_number


def _split_vat(gross, tax_code):
    """Shelf prices include VAT: split a VAT-inclusive amount into taxable + tax."""
    rate = Decimal(TAX_RATES.get(tax_code, 0))
    gross = q(gross)
    taxable = q(gross * 100 / (100 + rate)) if rate else gross
    return taxable, gross - taxable


def _sale_lines(sale, quantities=None, refunds=None):
    """Invoice lines for a sale (or part of it).

    quantities: {sale_item_id: qty} to invoice only some units (credit notes);
    refunds: {sale_item_id: amount actually refunded} to use exact refund values.
    Discounts are applied the same way returns refund them (line discount per
    unit, order discount pro-rata), so invoice and credit note totals agree.
    """
    items = list(sale.saleitem_set.select_related('product').all())
    line_discounts = sum((i.discount for i in items), Decimal('0'))
    order_discount = max(Decimal('0'), q(sale.discount_amount) - line_discounts)
    gross_all = q(sale.total_amount) - line_discounts
    ratio = (order_discount / gross_all) if gross_all > 0 else Decimal('0')

    lines = []
    for item in items:
        qty = item.quantity if quantities is None else quantities.get(item.id, 0)
        if qty <= 0:
            continue
        p = item.product
        code = getattr(p, 'kra_tax_type', '') or 'B'
        if refunds is not None and item.id in refunds:
            amount = q(refunds[item.id])
        else:
            unit_net = q(item.unit_price) - (q(item.discount) / item.quantity)
            amount = q(unit_net * qty * (1 - ratio))
        supply = q(item.unit_price * qty)
        taxable, tax = _split_vat(amount, code)
        lines.append({
            'sale_item_id': item.id,
            'product_id': p.id,
            'item_code': p.sku,
            'item_name': p.name,
            'barcode': p.barcode or '',
            'quantity': qty,
            'unit_price': str(q(item.unit_price)),
            'supply_amount': str(supply),
            'discount_amount': str(supply - amount),
            'tax_type_code': code,
            'taxable_amount': str(taxable),
            'tax_amount': str(tax),
            'total_amount': str(amount),
        })
    return lines


def _totals(lines):
    by_code = {}
    for ln in lines:
        b = by_code.setdefault(ln['tax_type_code'], {'taxable': Decimal('0'), 'tax': Decimal('0')})
        b['taxable'] += Decimal(ln['taxable_amount'])
        b['tax'] += Decimal(ln['tax_amount'])
    breakdown = [{
        'code': code, 'label': TAX_LABELS.get(code, code), 'rate': str(q(TAX_RATES.get(code, 0))),
        'taxable_amount': str(q(v['taxable'])), 'tax_amount': str(q(v['tax'])),
    } for code, v in sorted(by_code.items())]
    taxable = sum((Decimal(b['taxable_amount']) for b in breakdown), Decimal('0'))
    tax = sum((Decimal(b['tax_amount']) for b in breakdown), Decimal('0'))
    return q(taxable), q(tax), q(taxable + tax), breakdown


# ------------------------------------------------------------------ issuing

def invoice_for(sale):
    return KraInvoice.objects.filter(sale=sale, document_type=KraInvoice.INVOICE).first()


def issue_invoice(sale, *, customer_name='', customer_pin='', user_profile=None):
    """Create the KRA tax invoice for a sale (idempotent). Call inside a transaction."""
    existing = invoice_for(sale)
    if existing:
        return existing
    if sale.voided:
        raise KraError('A voided sale cannot get a KRA receipt')
    pin = clean_pin(customer_pin)
    name = (customer_name or '').strip()[:200]
    if not name and not pin and sale.customer_id:
        cust = sale.customer
        name, pin = cust.name, (getattr(cust, 'kra_pin', '') or '')
    elif pin:
        remember_buyer(name, pin, sale=sale, user=user_profile)
    lines = _sale_lines(sale)
    if not lines:
        raise KraError('This sale has no items to invoice')
    taxable, tax, total, breakdown = _totals(lines)
    inv = KraInvoice.objects.create(
        document_type=KraInvoice.INVOICE, invoice_number=_next_number(), sale=sale,
        customer_name=name, customer_pin=pin, taxable_amount=taxable, tax_amount=tax,
        total_amount=total, tax_breakdown=breakdown, lines=lines, created_by=user_profile,
    )
    log_event('invoice_issued', inv, user=user_profile,
              message=f'Tax invoice for sale {sale.receipt_number}: total {total}, VAT {tax}'
                      + (f', buyer {name} {pin}' if (name or pin) else ''))
    transaction.on_commit(transmit_pending_safely)
    return inv


def issue_credit_note(sale, *, return_record=None, quantities=None, refunds=None, user_profile=None):
    """Credit note against the sale's KRA invoice (no-op if the sale has none)."""
    original = invoice_for(sale)
    if not original:
        return None
    lines = _sale_lines(sale, quantities=quantities, refunds=refunds)
    if not lines:
        return None
    taxable, tax, total, breakdown = _totals(lines)
    note = KraInvoice.objects.create(
        document_type=KraInvoice.CREDIT_NOTE, invoice_number=_next_number(), sale=sale,
        return_record=return_record, original=original,
        customer_name=original.customer_name, customer_pin=original.customer_pin,
        taxable_amount=taxable, tax_amount=tax, total_amount=total,
        tax_breakdown=breakdown, lines=lines, created_by=user_profile,
    )
    log_event('credit_note_issued', note, user=user_profile,
              message=f'Credit note against invoice #{original.invoice_number} '
                      f'({"return " + return_record.receipt_number if return_record else "void"}): total {total}')
    transaction.on_commit(transmit_pending_safely)
    return note


# ------------------------------------------------------------------ Bizkit payloads

def _codes():
    """eTIMS code values sent to Bizkit. Override with env vars once confirmed in the sandbox."""
    s = bizkit.setting
    return {
        'sales_type': s('KRA_SALES_TYPE_CODE', 'N'),          # N = normal sale
        'receipt_invoice': s('KRA_RECEIPT_TYPE_INVOICE', 'S'),  # S = sale
        'receipt_credit': s('KRA_RECEIPT_TYPE_CREDIT', 'R'),    # R = credit note (refund)
        'sale_status': s('KRA_SALE_STATUS_CODE', '02'),         # 02 = approved
        'credit_reason': s('KRA_CREDIT_NOTE_REASON_CODE', '06'),  # 06 = refund / return
        'item_class': s('KRA_DEFAULT_ITEM_CLASS', ''),
        'item_type': s('KRA_ITEM_TYPE_CODE', '2'),              # 2 = finished product
        'packaging_unit': s('KRA_PACKAGING_UNIT_CODE', 'BT'),   # BT = bottle
        'quantity_unit': s('KRA_QUANTITY_UNIT_CODE', 'U'),      # U = pieces/items
        'origin': s('KRA_COUNTRY_OF_ORIGIN', 'KE'),
    }


def _sent_tax_code(code):
    """Map our (standard eTIMS) tax code to what Bizkit expects, e.g. KRA_TAX_CODE_MAP='B:A,A:E'."""
    mapping = dict(pair.split(':', 1) for pair in bizkit.setting('KRA_TAX_CODE_MAP').split(',') if ':' in pair)
    return mapping.get(code, code)


def _payment_code(sale):
    types = {p.payment_type for p in sale.payment_set.all()}
    if types == {'mpesa'}:
        return '06'   # mobile money
    if len(types) > 1:
        return '03'   # cash/credit mix
    return '01'       # cash


def _fmt_dt(dt):
    return timezone.localtime(dt).strftime('%Y%m%d%H%M%S')


def build_sale_payload(inv):
    c = _codes()
    sale = inv.sale
    is_credit = inv.document_type == KraInvoice.CREDIT_NOTE
    issued = inv.created_at or timezone.now()
    bands = {b['code']: b for b in inv.tax_breakdown}
    payload = {
        'tracking_number': f'KRA-{inv.invoice_number}',
        'stock_tracking_number': f'KRA-{inv.invoice_number}',
        'invoice_number': inv.invoice_number,
        'original_invoice_number': inv.original.invoice_number if is_credit else 0,
        'customer_id': None,
        'customer_kra_pin': inv.customer_pin or None,
        'customer_name': inv.customer_name or None,
        'sales_type_code': c['sales_type'],
        'sale_status_code': c['sale_status'],
        'receipt_type_code': c['receipt_credit'] if is_credit else c['receipt_invoice'],
        'payment_type_code': _payment_code(sale),
        'validated_date': _fmt_dt(issued),
        'sale_date': timezone.localtime(issued).strftime('%Y%m%d'),
        'stock_released_date': _fmt_dt(issued),
        'cancel_requested_date': None,
        'canceled_date': None,
        'credit_note_date': _fmt_dt(issued) if is_credit else None,
        'credit_note_reason_code': c['credit_reason'] if is_credit else None,
        'total_taxable_amount': float(inv.taxable_amount),
        'total_tax_amount': float(inv.tax_amount),
        'total_amount': float(inv.total_amount),
        'purchase_acceptance_status': 'N',
        'trade_name': business()['name'],
        'remark': f'POS receipt {sale.receipt_number}',
        'item_list': [],
    }
    for code in ('A', 'B', 'C', 'D', 'E'):
        sent = _sent_tax_code(code)
        band = bands.get(code)
        payload[f'taxable_amount_{sent}'] = float(band['taxable_amount']) if band else 0.0
        payload[f'tax_amount_{sent}'] = float(band['tax_amount']) if band else 0.0
        payload[f'tax_rate_{sent}'] = TAX_RATES[code]
    for i, ln in enumerate(inv.lines, start=1):
        payload['item_list'].append({
            'item_classification_code': c['item_class'],
            'item_code': ln['item_code'],
            'tracking_number': f'KRA-{inv.invoice_number}-{i}',
            'item_name': ln['item_name'],
            'barcode': ln['barcode'] or None,
            'packaging_unit_code': c['packaging_unit'],
            'packaging_unit': 1,
            'quantity_unit_code': c['quantity_unit'],
            'quantity': ln['quantity'],
            'unit_price': float(ln['unit_price']),
            'supply_amount': float(ln['supply_amount']),
            'discount_rate': 0,
            'discount_amount': float(ln['discount_amount']),
            'insurance_company_code': None, 'insurance_company_name': None,
            'insurance_rate': None, 'insurance_amount': None,
            'tax_type_code': _sent_tax_code(ln['tax_type_code']),
            'taxable_amount': float(ln['taxable_amount']),
            'tax_amount': float(ln['tax_amount']),
            'total_amount': float(ln['total_amount']),
        })
    return payload


def build_item_payload(product):
    c = _codes()
    code = getattr(product, 'kra_tax_type', '') or 'B'
    price = q(product.selling_price)
    taxable, tax = _split_vat(price, code)
    return {
        'tracking_number': f'ITEM-{product.id}',
        'item_code': product.sku,
        'item_classification_code': getattr(product, 'kra_item_class_code', '') or c['item_class'],
        'item_type_code': c['item_type'],
        'item_name': product.name,
        'item_standard_name': product.name,
        'country_of_origin_code': c['origin'],
        'packaging_unit': 1,
        'packaging_unit_code': c['packaging_unit'],
        'quantity_unit_code': c['quantity_unit'],
        'tax_type_code': _sent_tax_code(code),
        'type': 'PRODUCT',
        'barcode': product.barcode or None,
        'default_unit_price': float(price),
        'group_1_price': float(product.wholesale_price or price),
        'additional_information': '',
        'safety_quantity': int(product.low_stock_threshold or 0),
        'insurance_applicable': 'N',
        'used_unused': 'Y',
        'opening_balance': int(product.stock_quantity or 0),
        'taxable_amount': float(taxable),
        'tax_amount': float(tax),
        'total_amount': float(price),
        'stock_tracking_number': f'ITEM-{product.id}',
        'stock_balance_reason': 'INITIAL_STOCK',
    }


# ------------------------------------------------------------------ transmission

def _register_products(inv):
    from inventory.models import Product
    ids = {ln['product_id'] for ln in inv.lines}
    for product in Product.objects.filter(id__in=ids, kra_registered_at__isnull=True):
        bizkit.post(f'/save-item/ITEM-{product.id}', build_item_payload(product), invoice=inv, action='save-item')
        Product.objects.filter(pk=product.pk).update(kra_registered_at=timezone.now())


def _apply_fiscal_data(inv, data):
    """Copy eTIMS fields from a Bizkit response/webhook onto the document."""
    if not isinstance(data, dict):
        return False
    mapping = {
        'receipt_signature': ('etims_receipt_signature', 'receipt_signature', 'rcptSign'),
        'internal_data': ('etims_internal_data', 'internal_data', 'intrlData'),
        'cu_serial_number': ('etims_control_unit_serial_number', 'sdcId'),
        'cu_invoice_number': ('etims_control_unit_invoice_number', 'cu_invoice_number'),
        'cu_datetime': ('etims_control_unit_date_time', 'vsdcRcptPbctDate'),
        'total_receipt_number': ('etims_total_receipt_number', 'totRcptNo'),
        'current_receipt_number': ('etims_current_receipt_number', 'rcptNo', 'curRcptNo'),
        'etims_reference': ('etims_reference',),
    }
    changed = False
    for field, keys in mapping.items():
        for key in keys:
            val = data.get(key)
            if val not in (None, ''):
                setattr(inv, field, str(val)[:200])
                changed = True
                break
    if inv.receipt_signature:
        inv.status = KraInvoice.CONFIRMED
        inv.confirmed_at = inv.confirmed_at or timezone.now()
        inv.error = ''
    return changed


def transmit(inv):
    """Send one document to Bizkit. Returns True when Bizkit accepted it."""
    inv.attempts += 1
    inv.last_attempt_at = timezone.now()
    payload = build_sale_payload(inv)
    inv.request_payload = payload
    try:
        _register_products(inv)
        body = bizkit.post(f'/save-transaction-sale/KRA-{inv.invoice_number}', payload, invoice=inv,
                           action='save-transaction-sale')
    except bizkit.BizkitError as e:
        inv.status = KraInvoice.FAILED
        inv.error = str(e)[:2000]
        inv.response_payload = e.body if isinstance(e.body, (dict, list)) else None
        inv.save()
        log_event('send_failed', inv, success=False, message=f'Attempt {inv.attempts}: {e}')
        logger.warning('KRA document %s failed: %s', inv.invoice_number, e)
        return False
    inv.response_payload = body
    inv.status = KraInvoice.SENT
    inv.sent_at = timezone.now()
    inv.error = ''
    _apply_fiscal_data(inv, body if isinstance(body, dict) else {})
    if isinstance(body, dict) and isinstance(body.get('data'), dict):
        _apply_fiscal_data(inv, body['data'])
    inv.save()
    log_event('sent', inv, message=f'Accepted by Bizkit on attempt {inv.attempts}'
              + (' and confirmed by KRA' if inv.status == KraInvoice.CONFIRMED else ', waiting for KRA confirmation'))
    return True


def transmit_pending(limit=50):
    """Send waiting documents in number order; stop at the first failure (order matters).

    Returns the number of documents accepted by Bizkit.
    """
    if not bizkit.is_configured():
        return 0
    sent = 0
    for _ in range(limit):
        with transaction.atomic():
            inv = (KraInvoice.objects.select_for_update(skip_locked=True)
                   .filter(status__in=[KraInvoice.PENDING, KraInvoice.FAILED])
                   .order_by('invoice_number').first())
            if not inv:
                break
            if not transmit(inv):
                break
            sent += 1
    return sent


def transmit_pending_safely():
    """on_commit hook: never let a Bizkit problem affect the sale request."""
    try:
        transmit_pending(limit=10)
    except Exception:  # noqa: BLE001
        logger.exception('KRA transmission failed')


def apply_webhook(data):
    """Bizkit webhook: attach eTIMS fiscal data to the matching document."""
    if not isinstance(data, dict):
        log_event('webhook_rejected', success=False, message='Payload is not a JSON object', kind=KraLog.WEBHOOK)
        raise KraError('Invalid webhook payload')
    number = None
    for key in ('transaction_tracking_number', 'invoice_number', 'tracking_number'):
        val = str(data.get(key) or '')
        digits = val.replace('KRA-', '').split('-')[0]
        if digits.isdigit():
            number = int(digits)
            break
    if number is None:
        log_event('webhook_rejected', success=False, message='No invoice number in payload',
                  data=data, kind=KraLog.WEBHOOK)
        raise KraError('Webhook does not identify an invoice')
    with transaction.atomic():
        inv = KraInvoice.objects.select_for_update().filter(invoice_number=number).first()
        if not inv:
            log_event('webhook_rejected', success=False, message=f'Unknown KRA document {number}',
                      data=data, kind=KraLog.WEBHOOK)
            raise KraError(f'Unknown KRA document {number}')
        _apply_fiscal_data(inv, data)
        if inv.status != KraInvoice.CONFIRMED and str(data.get('status', '')).lower() in ('failed', 'error'):
            inv.status = KraInvoice.FAILED
            inv.error = str(data.get('message') or 'Rejected by eTIMS')[:2000]
        inv.response_payload = data
        inv.save()
        log_event('webhook_received', inv, data=data, kind=KraLog.WEBHOOK,
                  success=inv.status != KraInvoice.FAILED,
                  message=(f'Confirmed by KRA (CU invoice {inv.cu_invoice_number or "-"})'
                           if inv.status == KraInvoice.CONFIRMED else f'Status {inv.status}: {inv.error}'))
    return inv


# ------------------------------------------------------------------ presentation

def qr_url(inv):
    if not inv.receipt_signature:
        return None
    b = business()
    return f"{QR_BASE}{b['kra_pin']}{b['branch_code']}{inv.receipt_signature}"


def invoice_dict(inv, include_credit_notes=True, cached_credit_notes=None):
    etims = None
    if inv.receipt_signature:
        etims = {
            'receipt_signature': inv.receipt_signature, 'internal_data': inv.internal_data,
            'cu_serial_number': inv.cu_serial_number, 'cu_invoice_number': inv.cu_invoice_number,
            'cu_datetime': inv.cu_datetime, 'total_receipt_number': inv.total_receipt_number,
            'current_receipt_number': inv.current_receipt_number,
        }
    data = {
        'id': inv.id,
        'invoice_number': inv.invoice_number,
        'document_type': inv.document_type,
        'original_invoice_number': inv.original.invoice_number if inv.original_id else None,
        'status': inv.status,
        'customer_name': inv.customer_name,
        'customer_pin': inv.customer_pin,
        'customer_id': inv.sale.customer_id if inv.sale_id else None,
        'taxable_amount': str(inv.taxable_amount),
        'tax_amount': str(inv.tax_amount),
        'total_amount': str(inv.total_amount),
        'tax_breakdown': inv.tax_breakdown,
        'business': business(),
        'etims': etims,
        'qr_url': qr_url(inv),
        'error': inv.error,
        'sale_id': inv.sale_id,
        'receipt_number': inv.sale.receipt_number if inv.sale_id else None,
        'created_at': inv.created_at.isoformat() if inv.created_at else None,
    }
    if include_credit_notes and inv.document_type == KraInvoice.INVOICE:
        notes = cached_credit_notes if cached_credit_notes is not None else list(inv.credit_notes.all())
        data['credit_notes'] = [invoice_dict(n, include_credit_notes=False) for n in notes]
    return data


def sale_invoice_dict(sale):
    """kra_invoice field for sale responses; uses prefetched kra_documents when present."""
    docs = list(sale.kra_documents.all())
    inv = next((d for d in docs if d.document_type == KraInvoice.INVOICE), None)
    if not inv:
        return None
    notes = [d for d in docs if d.document_type == KraInvoice.CREDIT_NOTE]
    return invoice_dict(inv, cached_credit_notes=sorted(notes, key=lambda n: n.invoice_number))
