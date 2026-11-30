"""KRA eTIMS "on request" invoicing: numbering, VAT, credit notes, Bizkit transmission (mocked)."""
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from customers.models import Customer
from inventory.models import Batch, Product
from sales.models import Sale
from shifts.models import Shift
from users.models import UserProfile

from . import bizkit, services
from .models import KraInvoice

BIZKIT_ENV = {'BIZKIT_BASE_URL': 'https://bizkit.test/v1', 'BIZKIT_TOKEN': 't0k3n', 'KRA_PIN': 'P051234567Q',
              'KRA_BUSINESS_NAME': 'MWAMBA LIQUOR', 'KRA_BRANCH_CODE': '00', 'BIZKIT_WEBHOOK_SECRET': 'hook-secret'}


def make_user(username, role='cashier'):
    user = User.objects.create_user(username=username, password='pw-123456')
    UserProfile.objects.update_or_create(user=user, defaults={'role': role})
    user.refresh_from_db()
    return user


class KraTestBase(TestCase):
    def setUp(self):
        self.cashier = make_user('cashier1')
        self.manager = make_user('manager1', 'manager')
        Shift.objects.create(cashier=self.cashier.userprofile, opening_balance=Decimal('0'))
        self.c = APIClient()
        self.c.force_authenticate(self.cashier)
        self.m = APIClient()
        self.m.force_authenticate(self.manager)
        self.beer = Product.objects.create(sku='BEER', name='Tusker 500ml', cost_price=Decimal('150'),
                                           selling_price=Decimal('250'), stock_quantity=0)
        self.water = Product.objects.create(sku='WATER', name='Water 1L', cost_price=Decimal('40'),
                                            selling_price=Decimal('100'), stock_quantity=0, kra_tax_type='A')
        for p in (self.beer, self.water):
            Batch.objects.create(product=p, batch_number=f'B-{p.sku}', quantity=50, status='received',
                                 purchase_date=date.today(), cost_price=p.cost_price)
            Product.objects.filter(pk=p.pk).update(stock_quantity=50)

    def sell(self, items, client=None, **extra):
        return (client or self.c).post('/api/sales/', {'items': items, 'payment_method': 'cash', **extra},
                                       format='json')


class IssueTests(KraTestBase):
    def test_sale_without_kra_receipt_gets_no_invoice(self):
        r = self.sell([{'product': self.beer.id, 'quantity': 1}])
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIsNone(r.data['kra_invoice'])
        self.assertEqual(KraInvoice.objects.count(), 0)

    def test_kra_receipt_splits_vat_from_inclusive_prices(self):
        r = self.sell([{'product': self.beer.id, 'quantity': 2}, {'product': self.water.id, 'quantity': 1}],
                      kra_receipt=True, kra_customer_name='ACME LTD', kra_customer_pin='p051234567q')
        self.assertEqual(r.status_code, 201, r.data)
        inv = r.data['kra_invoice']
        self.assertEqual(inv['invoice_number'], 1)
        self.assertEqual(inv['status'], 'pending')
        self.assertEqual(inv['customer_pin'], 'P051234567Q')
        self.assertEqual(inv['total_amount'], '600.00')
        bands = {b['code']: b for b in inv['tax_breakdown']}
        self.assertEqual(bands['B']['taxable_amount'], '431.03')   # 500 / 1.16
        self.assertEqual(bands['B']['tax_amount'], '68.97')
        self.assertEqual(bands['A']['taxable_amount'], '100.00')  # exempt
        self.assertEqual(bands['A']['tax_amount'], '0.00')
        self.assertEqual(inv['tax_amount'], '68.97')

    def test_invalid_pin_rejects_whole_sale(self):
        r = self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True, kra_customer_pin='12345')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['error_code'], 'invalid_kra_pin')
        self.assertEqual(Sale.objects.count(), 0)

    def test_selected_customer_pin_is_used(self):
        cust = Customer.objects.create(name='Bar One', kra_pin='A012345678Z')
        r = self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True, customer=cust.id)
        self.assertEqual(r.data['kra_invoice']['customer_pin'], 'A012345678Z')
        self.assertEqual(r.data['kra_invoice']['customer_name'], 'Bar One')

    def test_retried_checkout_does_not_take_a_second_number(self):
        body = dict(kra_receipt=True, client_txn_id='abc-1')
        self.sell([{'product': self.beer.id, 'quantity': 1}], **body)
        r = self.sell([{'product': self.beer.id, 'quantity': 1}], **body)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(KraInvoice.objects.count(), 1)

    def test_numbers_are_sequential_and_only_for_chosen_sales(self):
        self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True)
        self.sell([{'product': self.beer.id, 'quantity': 1}])
        r = self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True)
        self.assertEqual(r.data['kra_invoice']['invoice_number'], 2)

    def test_issue_later_same_day_and_rules(self):
        sale_id = self.sell([{'product': self.beer.id, 'quantity': 1}]).data['id']
        r = self.c.post(f'/api/sales/{sale_id}/kra_invoice/', {'customer_pin': 'P051234567Q'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['kra_invoice']['invoice_number'], 1)
        again = self.c.post(f'/api/sales/{sale_id}/kra_invoice/', {}, format='json')
        self.assertEqual(again.data['kra_invoice']['invoice_number'], 1)   # idempotent
        old_id = self.sell([{'product': self.beer.id, 'quantity': 1}]).data['id']
        Sale.objects.filter(pk=old_id).update(sale_date=timezone.now() - timedelta(days=2))
        r = self.c.post(f'/api/sales/{old_id}/kra_invoice/', {}, format='json')
        self.assertEqual(r.status_code, 400)


class CreditNoteTests(KraTestBase):
    def test_return_on_invoiced_sale_issues_credit_note(self):
        r = self.sell([{'product': self.beer.id, 'quantity': 3}], kra_receipt=True)
        item_id = r.data['items'][0]['id']
        rr = self.c.post('/api/returns/', {'original_sale_id': r.data['id'], 'items': [
            {'sale_item_id': item_id, 'quantity': 1, 'reason': 'Broken'}]}, format='json')
        self.assertEqual(rr.status_code, 201, rr.data)
        note = KraInvoice.objects.get(document_type='credit_note')
        self.assertEqual(note.invoice_number, 2)
        self.assertEqual(note.original.invoice_number, 1)
        self.assertEqual(note.total_amount, Decimal('250.00'))
        sale = self.c.get(f"/api/sales/{r.data['id']}/").data
        self.assertEqual(len(sale['kra_invoice']['credit_notes']), 1)

    def test_return_on_plain_sale_has_no_credit_note(self):
        r = self.sell([{'product': self.beer.id, 'quantity': 2}])
        self.c.post('/api/returns/', {'original_sale_id': r.data['id'], 'items': [
            {'sale_item_id': r.data['items'][0]['id'], 'quantity': 1, 'reason': 'x'}]}, format='json')
        self.assertEqual(KraInvoice.objects.count(), 0)

    def test_void_of_invoiced_sale_issues_full_credit_note(self):
        r = self.sell([{'product': self.beer.id, 'quantity': 2}], kra_receipt=True)
        v = self.m.post(f"/api/sales/{r.data['id']}/admin_void_sale/", {'reason': 'Wrong'}, format='json')
        self.assertEqual(v.status_code, 200, v.data)
        note = KraInvoice.objects.get(document_type='credit_note')
        self.assertEqual(note.total_amount, Decimal('500.00'))


@mock.patch.dict('os.environ', BIZKIT_ENV)
class TransmissionTests(KraTestBase):
    def _issue(self, n=1):
        for _ in range(n):
            self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True,
                      kra_customer_pin='P051234567Q')

    def test_sends_in_order_and_registers_products_once(self):
        self._issue(2)
        calls = []
        with mock.patch.object(bizkit, 'post', side_effect=lambda path, payload, **kw: calls.append((path, payload))
                               or {'success': True, 'etims_reference': 'ETIMS1'}):
            self.assertEqual(services.transmit_pending(), 2)
        paths = [p for p, _ in calls]
        self.assertEqual(paths, ['/save-item/ITEM-%d' % self.beer.id, '/save-transaction-sale/KRA-1',
                                 '/save-transaction-sale/KRA-2'])
        sale_payload = calls[1][1]
        self.assertEqual(sale_payload['invoice_number'], 1)
        self.assertEqual(sale_payload['customer_kra_pin'], 'P051234567Q')
        self.assertEqual(sale_payload['total_amount'], 250.0)
        self.assertAlmostEqual(sale_payload['taxable_amount_B'] + sale_payload['tax_amount_B'], 250.0)
        self.assertEqual(KraInvoice.objects.filter(status='sent').count(), 2)

    def test_failure_stops_the_queue_and_retry_resumes(self):
        self._issue(2)
        with mock.patch.object(bizkit, 'post', side_effect=bizkit.BizkitError('eTIMS down')):
            self.assertEqual(services.transmit_pending(), 0)
        first, second = KraInvoice.objects.order_by('invoice_number')
        self.assertEqual((first.status, second.status), ('failed', 'pending'))
        self.assertEqual(first.error, 'eTIMS down')
        with mock.patch.object(bizkit, 'post', return_value={'success': True}):
            r = self.m.post(f'/api/kra/invoices/{second.id}/retry/')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['status'], 'sent')
        first.refresh_from_db()
        self.assertEqual(first.status, 'sent')

    def test_webhook_confirms_and_builds_qr(self):
        self._issue()
        hook = {'transaction_tracking_number': 'KRA-1', 'invoice_number': '1',
                'etims_receipt_signature': 'V249J39CFJ48HE2W', 'etims_control_unit_serial_number': 'KRACU0100000001',
                'etims_control_unit_invoice_number': '152', 'etims_control_unit_date_time': '2026-11-26T10:16:00Z'}
        anon = APIClient()
        self.assertEqual(anon.post('/api/kra/webhooks/wrong/', hook, format='json').status_code, 404)
        r = anon.post('/api/kra/webhooks/hook-secret/', hook, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        inv = KraInvoice.objects.get()
        self.assertEqual(inv.status, 'confirmed')
        d = services.invoice_dict(inv)
        self.assertEqual(d['qr_url'], services.QR_BASE + 'P051234567Q00V249J39CFJ48HE2W')
        self.assertEqual(d['etims']['cu_serial_number'], 'KRACU0100000001')

    def test_config_exposes_no_secrets(self):
        r = self.c.get('/api/kra/config/')
        self.assertEqual(r.data, {'enabled': True, 'business_name': 'MWAMBA LIQUOR', 'kra_pin': 'P051234567Q',
                                  'branch_code': '00'})
        self.assertNotIn('t0k3n', str(r.content))

    def test_not_configured_keeps_documents_pending(self):
        with mock.patch.dict('os.environ', {'BIZKIT_TOKEN': ''}):
            self._issue()
            self.assertEqual(services.transmit_pending(), 0)
        self.assertEqual(KraInvoice.objects.get().status, 'pending')


class CustomerPinTests(KraTestBase):
    def test_create_search_and_validate(self):
        r = self.m.post('/api/customers/', {'name': 'Acme', 'kra_pin': 'p051234567q'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data['kra_pin'], 'P051234567Q')
        r2 = self.m.post('/api/customers/', {'name': 'NoPhone2', 'phone': ''}, format='json')
        self.assertEqual(r2.status_code, 201, r2.data)   # several customers without phone allowed
        bad = self.m.post('/api/customers/', {'name': 'Bad', 'kra_pin': '123'}, format='json')
        self.assertEqual(bad.status_code, 400)
        found = self.m.get('/api/customers/?search=P051234567Q').data['results']
        self.assertEqual([c['name'] for c in found], ['Acme'])


@mock.patch.dict('os.environ', BIZKIT_ENV)
class BuyerAndLogTests(KraTestBase):
    def test_buyer_is_remembered_and_reused(self):
        self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True,
                  kra_customer_name='Acme Bar', kra_customer_pin='P051234567Q')
        cust = Customer.objects.get(kra_pin='P051234567Q')
        self.assertEqual(cust.name, 'Acme Bar')
        self.assertIsNone(cust.phone)
        self.assertEqual(Sale.objects.get().customer_id, cust.id)
        # next time: just pick the customer, no typing
        r = self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True, customer=cust.id)
        self.assertEqual(r.data['kra_invoice']['customer_pin'], 'P051234567Q')
        self.assertEqual(r.data['kra_invoice']['customer_id'], cust.id)
        self.assertEqual(Customer.objects.filter(kra_pin='P051234567Q').count(), 1)

    def test_every_step_is_logged_with_masked_token(self):
        self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True, kra_customer_pin='P051234567Q')
        with mock.patch.object(bizkit, '_post', return_value=(200, {'success': True})):
            services.transmit_pending()
        with mock.patch.object(bizkit, '_post', side_effect=bizkit.BizkitError('timeout', status=504)):
            self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True)
            services.transmit_pending()
        APIClient().post('/api/kra/webhooks/hook-secret/', {'invoice_number': '1',
                         'etims_receipt_signature': 'SIG1'}, format='json')
        APIClient().post('/api/kra/webhooks/bad/', {}, format='json')
        logs = self.m.get('/api/kra/logs/?page_size=50').data['results']
        actions = [x['action'] for x in logs]
        for expected in ('buyer_saved', 'invoice_issued', 'save-item', 'save-transaction-sale', 'sent',
                         'send_failed', 'webhook_received', 'webhook_rejected'):
            self.assertIn(expected, actions)
        req = next(x for x in logs if x['action'] == 'save-transaction-sale' and x['success'])
        self.assertEqual(req['request']['headers']['Authorization'], 'Bearer ***')
        self.assertEqual(req['http_status'], 200)
        failed = next(x for x in logs if x['action'] == 'save-transaction-sale' and not x['success'])
        self.assertEqual(failed['http_status'], 504)
        self.assertNotIn('t0k3n', str(logs))
        # cashiers cannot read the log
        self.assertEqual(self.c.get('/api/kra/logs/').status_code, 403)


class ReplayTests(KraTestBase):
    def test_retry_with_kra_ticked_issues_the_invoice_once(self):
        self.sell([{'product': self.beer.id, 'quantity': 1}], client_txn_id='lost-1')
        r = self.sell([{'product': self.beer.id, 'quantity': 1}], client_txn_id='lost-1', kra_receipt=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['kra_invoice']['invoice_number'], 1)
        self.sell([{'product': self.beer.id, 'quantity': 1}], client_txn_id='lost-1', kra_receipt=True)
        self.assertEqual(KraInvoice.objects.count(), 1)
        self.assertEqual(Sale.objects.count(), 1)


@mock.patch.dict('os.environ', BIZKIT_ENV)
class KraResultCodeTests(KraTestBase):
    def test_http_200_with_kra_error_code_is_a_failure(self):
        self.sell([{'product': self.beer.id, 'quantity': 1}], kra_receipt=True)
        resp = mock.MagicMock()
        resp.__enter__.return_value.status = 200
        resp.__enter__.return_value.read.return_value = b'{"resultCd":"901","resultMsg":"It is not valid device"}'
        with mock.patch('urllib.request.urlopen', return_value=resp):
            self.assertEqual(services.transmit_pending(), 0)
        inv = KraInvoice.objects.get()
        self.assertEqual(inv.status, 'failed')
        self.assertIn('901', inv.error)
