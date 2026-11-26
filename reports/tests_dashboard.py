from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from payments.models import Payment
from sales.models import Cart, Sale


class DashboardSummaryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('boss', 'b@example.com', 'pw')
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def sale(self, amount, days_ago=0, voided=False, method='cash'):
        s = Sale(cart=Cart.objects.create(status='closed'), receipt_number=f'R{Sale.objects.count() + 1}',
                 total_amount=amount, final_amount=amount, voided=voided)
        s._skip_default_payment = True  # checkout records its own payment
        s.save()
        when = timezone.now() - timedelta(days=days_ago)
        Sale.objects.filter(pk=s.pk).update(sale_date=when)
        p = Payment.objects.create(sale=s, payment_type=method, amount=amount, status='completed')
        Payment.objects.filter(pk=p.pk).update(created_at=when)
        return s

    def test_dashboard_returns_real_trend_and_payments(self):
        self.sale(Decimal('100'), days_ago=0, method='cash')
        self.sale(Decimal('250'), days_ago=2, method='mpesa')
        self.sale(Decimal('999'), days_ago=1, voided=True)   # voided: ignored
        self.sale(Decimal('500'), days_ago=10)               # outside 7 days

        r = self.client.get('/api/reports/sales-summary/', {'dashboard': 1})
        self.assertEqual(r.status_code, 200, r.content)
        trend = r.data['sales_data']
        self.assertEqual(len(trend), 7)
        self.assertEqual(trend[-1]['amount'], 100.0)
        self.assertEqual(trend[-3]['amount'], 250.0)
        self.assertEqual(trend[-2]['amount'], 0.0)
        methods = {m['method']: m['amount'] for m in r.data['payment_methods']}
        self.assertEqual(methods, {'Cash': 100.0, 'M-Pesa': 250.0})
        self.assertIn('gross_profit', r.data)
