from rest_framework import viewsets, status
from rest_framework.generics import ListAPIView
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination

class StockMovementPagination(PageNumberPagination):
    page_size = 5
    page_size_query_param = 'page_size'
    max_page_size = 100

class ProductPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from django.db import models
from django.db.models import Sum, F
from .models import Category, Product, Batch, StockMovement, Supplier, Purchase, PriceHistory, SalesHistory, ProductHistory
from .serializers import CategorySerializer, ProductSerializer, BatchSerializer, StockMovementSerializer, SupplierSerializer, PurchaseSerializer, PriceHistorySerializer, SalesHistorySerializer, ProductHistorySerializer
from django.db.models import Q
from django.db import transaction
from rest_framework.exceptions import PermissionDenied, ValidationError
from . import stock


def _profile(user):
    return getattr(user, 'userprofile', None)


def _is_manager(user):
    from users.permissions import has_manager_rights
    return has_manager_rights(user)
from django.utils import timezone
from datetime import datetime, date

class CategoryViewSet(viewsets.ModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    filter_backends = [SearchFilter, OrderingFilter]
    search_fields = ['name', 'description']
    ordering_fields = ['name']
    ordering = ['name']

class ProductViewSet(viewsets.ModelViewSet):
    queryset = Product.objects.select_related('category')
    serializer_class = ProductSerializer
    pagination_class = ProductPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['category', 'is_active']
    search_fields = ['sku', 'name', 'description']
    ordering_fields = ['name', 'created_at', 'selling_price']
    ordering = ['name']

    @action(detail=False, methods=['get'])
    def pos_products(self, request):
        """Get all products for POS without pagination"""
        mode = request.query_params.get('mode', 'retail')

        # Get all active products for POS
        products = Product.objects.filter(is_active=True)

        # Add category information
        products = products.select_related('category')

        serializer = self.get_serializer(products, many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def recalculate_stock(self, request):
        """Compare product stock with received batches.

        Report only by default. Pass {"apply": true} (manager/admin) to set stock to the
        received-batch total for products that track batches. Products without batches
        are never changed (the old version reset them to 0).
        """
        apply = bool(request.data.get('apply')) and _is_manager(request.user)
        results = []
        with transaction.atomic():
            for product in Product.objects.all().order_by('id'):
                r = stock.reconcile(product, apply=apply, user=_profile(request.user))
                if r['difference'] or r['applied']:
                    results.append(r)
        return Response({'applied': apply, 'mismatched_products': len(results), 'results': results})

    @action(detail=True, methods=['post'])
    def sync_stock(self, request, pk=None):
        """Compare (and with {"apply": true}, reconcile) one product against its batches."""
        product = self.get_object()
        apply = bool(request.data.get('apply')) and _is_manager(request.user)
        with transaction.atomic():
            return Response(stock.reconcile(product, apply=apply, user=_profile(request.user)))

    @action(detail=True, methods=['post'])
    def adjust_stock(self, request, pk=None):
        """Manager/admin stock correction: {"delta": -3, "reason": "Breakage"}."""
        if not _is_manager(request.user):
            return Response({'error': 'Admin or Manager role required'}, status=status.HTTP_403_FORBIDDEN)
        reason = (request.data.get('reason') or '').strip()
        try:
            delta = int(request.data.get('delta'))
        except (TypeError, ValueError):
            return Response({'error': 'delta must be a whole number'}, status=status.HTTP_400_BAD_REQUEST)
        if not reason:
            return Response({'error': 'A reason is required'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                product = stock.adjust(self.get_object(), delta, user=_profile(request.user),
                                       reason=f'Manual adjustment: {reason}')
        except ValueError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ProductSerializer(product, context={'request': request}).data)

    def perform_create(self, serializer):
        """New product: opening stock is recorded as a stock movement."""
        opening = int(serializer.validated_data.pop('stock_quantity', 0) or 0)
        with transaction.atomic():
            product = serializer.save(stock_quantity=0)
            if opening:
                stock.adjust(product, opening, user=_profile(self.request.user), reason='Opening stock')
                product.refresh_from_db()

    def perform_update(self, serializer):
        """Stock can't be overwritten via product edit; changes go through stock.adjust."""
        new_qty = serializer.validated_data.pop('stock_quantity', None)
        with transaction.atomic():
            product = serializer.save()
            if new_qty is not None and int(new_qty) != int(product.stock_quantity):
                if not _is_manager(self.request.user):
                    raise PermissionDenied('Only a manager or admin can change stock quantities')
                try:
                    stock.adjust(product, int(new_qty) - int(product.stock_quantity),
                                 user=_profile(self.request.user), reason='Stock edited on product form')
                except ValueError as e:
                    raise ValidationError({'stock_quantity': str(e)})
                product.refresh_from_db()

class BatchViewSet(viewsets.ModelViewSet):
    queryset = Batch.objects.select_related('product', 'supplier')
    serializer_class = BatchSerializer
    pagination_class = ProductPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['product', 'supplier', 'status']
    search_fields = ['batch_number', 'product__name']
    ordering_fields = ['purchase_date', 'expiry_date', 'received_date']
    ordering = ['-purchase_date']

    def update(self, request, *args, **kwargs):
        """Override update to add debugging"""
        print(f"Batch update request data: {request.data}")
        try:
            response = super().update(request, *args, **kwargs)
            print(f"Batch update successful: {response.data}")
            return response
        except Exception as e:
            print(f"Batch update error: {str(e)}")
            print(f"Error type: {type(e)}")
            if hasattr(e, 'detail'):
                print(f"Error detail: {e.detail}")
            raise

    @action(detail=True, methods=['post'])
    def receive(self, request, pk=None):
        """Mark batch as received and add to stock"""
        batch = self.get_object()

        if batch.status == 'received':
            return Response({'message': 'Batch already received'}, status=status.HTTP_400_BAD_REQUEST)

        # Get receiving data from request
        actual_quantity = request.data.get('actual_quantity', batch.quantity)
        cost_price = request.data.get('cost_price')
        received_date = request.data.get('received_date')
        notes = request.data.get('notes', '')
        condition = request.data.get('condition', 'good')

        try:
            actual_quantity = int(actual_quantity)
        except (TypeError, ValueError):
            return Response({'error': 'actual_quantity must be a whole number'}, status=status.HTTP_400_BAD_REQUEST)
        if actual_quantity < 0 or actual_quantity > batch.quantity:
            return Response(
                {'error': 'Received quantity must be between 0 and the ordered quantity'},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            if cost_price is not None:
                batch.cost_price = cost_price
            if received_date:
                batch.received_date = received_date
            batch.save()
            try:
                stock.receive_batch(batch, actual_quantity, user=_profile(request.user))
            except ValueError as e:
                transaction.set_rollback(True)
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        batch.refresh_from_db()

        serializer = self.get_serializer(batch)
        return Response({
            'message': f'Batch {batch.batch_number} received successfully',
            'batch': serializer.data,
            'received_quantity': actual_quantity,
            'condition': condition
        })

class StockMovementViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = StockMovement.objects.select_related('product', 'user__user')
    serializer_class = StockMovementSerializer
    pagination_class = StockMovementPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['movement_type', 'product']
    search_fields = ['product__name', 'reason']
    ordering_fields = ['created_at']
    ordering = ['-created_at']

class LowStockView(ListAPIView):
    serializer_class = ProductSerializer
    def get_queryset(self):
        return Product.objects.filter(stock_quantity__lte=models.F('low_stock_threshold'))

class SupplierViewSet(viewsets.ModelViewSet):
    queryset = Supplier.objects.all()
    serializer_class = SupplierSerializer
    filter_backends = [SearchFilter, OrderingFilter]
    search_fields = ['name', 'contact_person', 'phone', 'email']
    ordering_fields = ['name']
    ordering = ['name']

    @action(detail=True, methods=['get'])
    def products(self, request, pk=None):
        supplier = self.get_object()
        products = Product.objects.filter(purchase__supplier=supplier).distinct()
        serializer = ProductSerializer(products, many=True)
        return Response(serializer.data)

class PurchaseViewSet(viewsets.ModelViewSet):
    queryset = Purchase.objects.all()
    serializer_class = PurchaseSerializer
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['supplier', 'product']
    search_fields = ['product__name', 'batch_number']
    ordering_fields = ['purchase_date']
    ordering = ['-purchase_date']

class PriceHistoryViewSet(viewsets.ModelViewSet):
    queryset = PriceHistory.objects.all()
    serializer_class = PriceHistorySerializer
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['supplier', 'product']
    search_fields = ['product__name', 'supplier__name']
    ordering_fields = ['date']
    ordering = ['-date']

    @action(detail=False, methods=['get'], url_path=r'product/(?P<product_id>\d+)')
    def by_product(self, request, product_id=None):
        histories = self.queryset.filter(product_id=product_id)
        serializer = self.get_serializer(histories, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path=r'supplier/(?P<supplier_id>\d+)')
    def by_supplier(self, request, supplier_id=None):
        histories = self.queryset.filter(supplier_id=supplier_id)
        serializer = self.get_serializer(histories, many=True)
        return Response(serializer.data)

class SalesHistoryViewSet(viewsets.ReadOnlyModelViewSet):
    """Sold units by batch. Read-only: rows are written by inventory.stock only.
    The list is paginated; per-product/customer/date lookups return the latest 500 rows."""
    queryset = SalesHistory.objects.select_related('product', 'customer', 'batch')
    serializer_class = SalesHistorySerializer
    pagination_class = StockMovementPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['product', 'customer']
    search_fields = ['product__name', 'receipt_number']
    ordering_fields = ['sale_date']
    ordering = ['-sale_date']
    LOOKUP_LIMIT = 500

    def _respond(self, qs):
        qs = qs.order_by('-sale_date')[:self.LOOKUP_LIMIT]
        return Response(self.get_serializer(qs, many=True).data)

    @action(detail=False, methods=['get'], url_path=r'product/(?P<product_id>\d+)')
    def by_product(self, request, product_id=None):
        return self._respond(self.get_queryset().filter(product_id=product_id))

    @action(detail=False, methods=['get'], url_path=r'customer/(?P<customer_id>\d+)')
    def by_customer(self, request, customer_id=None):
        return self._respond(self.get_queryset().filter(customer_id=customer_id))

    @action(detail=False, methods=['get'], url_path='date')
    def by_date_range(self, request):
        from_date = request.query_params.get('from')
        to_date = request.query_params.get('to')
        qs = self.get_queryset()
        if from_date and to_date:
            qs = qs.filter(sale_date__date__range=[from_date, to_date])
        return self._respond(qs)

class ProductHistoryViewSet(viewsets.ModelViewSet):
    queryset = ProductHistory.objects.all()
    serializer_class = ProductHistorySerializer
    pagination_class = StockMovementPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ['product', 'field_changed', 'change_type', 'user']
    search_fields = ['product__name', 'field_changed', 'notes']
    ordering_fields = ['changed_at']
    ordering = ['-changed_at']

    def get_queryset(self):
        queryset = super().get_queryset()
        date_from = self.request.query_params.get('date_from')
        date_to = self.request.query_params.get('date_to')
        if date_from:
            queryset = queryset.filter(changed_at__date__gte=date_from)
        if date_to:
            queryset = queryset.filter(changed_at__date__lte=date_to)
        return queryset

    @action(detail=False, methods=['get'], url_path=r'product/(?P<product_id>\d+)')
    def by_product(self, request, product_id=None):
        histories = self.queryset.filter(product_id=product_id)
        serializer = self.get_serializer(histories, many=True)
        return Response(serializer.data)

# Report Views
class StockReportView(ListAPIView):
    def get(self, request):
        products = Product.objects.all()
        data = []
        for product in products:
            data.append({
                'product': product.name,
                'sku': product.sku,
                'stock_quantity': product.stock_quantity,
                'low_stock_threshold': product.low_stock_threshold,
                'is_low_stock': product.is_low_stock,
            })
        return Response(data)

# Product Timeline - Combined history view
class ProductTimelineView(ListAPIView):
    """
    Get comprehensive timeline of all events for a product:
    - Product field changes
    - Sales history
    - Stock movements
    - End of day stock levels
    """
    def get(self, request, product_id):
        try:
            product = Product.objects.get(id=product_id)
        except Product.DoesNotExist:
            return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

        # Get date range from query params
        from_date = request.query_params.get('from_date')
        to_date = request.query_params.get('to_date')

        if not from_date or not to_date:
            # Default to last 30 days
            to_date = timezone.now().date()
            from_date = to_date - timezone.timedelta(days=30)

        # Collect all events
        events = []

        # 1. Product History (field changes)
        product_history = ProductHistory.objects.filter(
            product=product,
            changed_at__date__range=[from_date, to_date]
        ).order_by('changed_at')

        for event in product_history:
            events.append({
                'id': f'ph_{event.id}',
                'type': 'product_change',
                'timestamp': event.changed_at,
                'description': f'Product {event.field_changed} changed: {event.old_value} → {event.new_value}',
                'details': {
                    'field': event.field_changed,
                    'old_value': event.old_value,
                    'new_value': event.new_value,
                    'change_type': event.change_type,
                    'user': event.user.user.username if event.user and event.user.user else 'System',
                    'notes': event.notes
                }
            })

        # 2. Sales History
        sales_history = SalesHistory.objects.filter(
            product=product,
            sale_date__date__range=[from_date, to_date]
        ).order_by('sale_date')

        for sale in sales_history:
            events.append({
                'id': f'sh_{sale.id}',
                'type': 'sale',
                'timestamp': sale.sale_date,
                'description': f'Sold {sale.quantity} units at {sale.unit_price} each (Receipt: {sale.receipt_number})',
                'details': {
                    'quantity': sale.quantity,
                    'unit_price': float(sale.unit_price),
                    'total_price': float(sale.total_price),
                    'customer': sale.customer.name if sale.customer else 'N/A',
                    'receipt_number': sale.receipt_number,
                    'batch': sale.batch.batch_number if sale.batch else 'N/A'
                }
            })

        # 3. Stock Movements
        stock_movements = StockMovement.objects.filter(
            product=product,
            created_at__date__range=[from_date, to_date]
        ).order_by('created_at')

        for movement in stock_movements:
            events.append({
                'id': f'sm_{movement.id}',
                'type': 'stock_movement',
                'timestamp': movement.created_at,
                'description': f'Stock {movement.movement_type}: {movement.quantity} units - {movement.reason}',
                'details': {
                    'movement_type': movement.movement_type,
                    'quantity': movement.quantity,
                    'reason': movement.reason,
                    'user': movement.user.user.username if movement.user and movement.user.user else 'System'
                }
            })

        # Sort all events by timestamp
        events.sort(key=lambda x: x['timestamp'], reverse=True)

        # Calculate running stock levels
        current_stock = product.stock_quantity
        for event in reversed(events):  # Process from oldest to newest
            if event['type'] == 'stock_movement':
                if event['details']['movement_type'] == 'in':
                    current_stock -= event['details']['quantity']
                elif event['details']['movement_type'] == 'out':
                    current_stock += event['details']['quantity']
                elif event['details']['movement_type'] == 'adjustment':
                    current_stock -= event['details']['quantity']
                event['stock_after'] = current_stock
            elif event['type'] == 'sale':
                current_stock += event['details']['quantity']
                event['stock_after'] = current_stock
            else:
                event['stock_after'] = current_stock

        # Reverse back to newest first
        events.reverse()

        return Response({
            'product': {
                'id': product.id,
                'name': product.name,
                'sku': product.sku,
                'current_stock': product.stock_quantity
            },
            'date_range': {
                'from_date': from_date,
                'to_date': to_date
            },
            'events': events,
            'total_events': len(events)
        })

# End of Day Stock Report
class EndOfDayStockView(ListAPIView):
    """
    Get stock levels at the end of each day for a date range
    """
    def get(self, request):
        product_id = request.query_params.get('product_id')
        from_date = request.query_params.get('from_date')
        to_date = request.query_params.get('to_date')

        if not from_date or not to_date:
            return Response({'error': 'from_date and to_date are required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from_date = datetime.strptime(from_date, '%Y-%m-%d').date()
            to_date = datetime.strptime(to_date, '%Y-%m-%d').date()
        except ValueError:
            return Response({'error': 'Invalid date format. Use YYYY-MM-DD'}, status=status.HTTP_400_BAD_REQUEST)

        # Generate date range
        dates = []
        current_date = from_date
        while current_date <= to_date:
            dates.append(current_date)
            current_date += timezone.timedelta(days=1)

        report_data = []

        if product_id:
            # Single product report
            try:
                product = Product.objects.get(id=product_id)
                products = [product]
            except Product.DoesNotExist:
                return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)
        else:
            # All products report
            products = Product.objects.all()

        for product in products:
            # Get all stock changes from ProductHistory
            stock_changes = list(ProductHistory.objects.filter(
                product=product,
                field_changed='stock_quantity'
            ).order_by('changed_at'))

            # Initialize stock timeline
            stock_by_date = {}
            current_date = from_date
            while current_date <= to_date:
                stock_by_date[current_date] = product.stock_quantity  # Default to current
                current_date += timezone.timedelta(days=1)

            # Set initial stock (before any changes)
            initial_stock = product.stock_quantity
            if stock_changes and stock_changes[0].old_value:
                try:
                    initial_stock = int(float(stock_changes[0].old_value))
                except (ValueError, TypeError):
                    pass

            # Set stock for all dates to initial
            current_date = from_date
            while current_date <= to_date:
                stock_by_date[current_date] = initial_stock
                current_date += timezone.timedelta(days=1)

            # Apply changes forward in time
            for change in stock_changes:
                if change.new_value:
                    try:
                        new_stock = int(float(change.new_value))
                        change_date = change.changed_at.date()
                        # Update from change date onward
                        current_date = max(change_date, from_date)
                        while current_date <= to_date:
                            stock_by_date[current_date] = new_stock
                            current_date += timezone.timedelta(days=1)
                    except (ValueError, TypeError):
                        pass

            product_data = {
                'product_id': product.id,
                'product_name': product.name,
                'product_sku': product.sku,
                'daily_stock': []
            }

            current_stock = product.stock_quantity

            for report_date in dates:
                end_of_day_stock = stock_by_date.get(report_date, current_stock)

                product_data['daily_stock'].append({
                    'date': report_date,
                    'end_of_day_stock': max(0, end_of_day_stock),  # Ensure non-negative
                    'current_stock': current_stock
                })

            report_data.append(product_data)

        return Response({
            'report_type': 'end_of_day_stock',
            'date_range': {
                'from_date': from_date,
                'to_date': to_date
            },
            'products': report_data
        })

class PurchaseReportView(ListAPIView):
    def get(self, request):
        purchases = Purchase.objects.all()
        data = purchases.values('product__name').annotate(
            total_quantity=Sum('quantity'),
            total_cost=Sum(F('quantity') * F('unit_price'))
        ).order_by('product__name')
        return Response(list(data))

class SupplierPerformanceView(ListAPIView):
    def get(self, request):
        suppliers = Supplier.objects.all()
        data = []
        for supplier in suppliers:
            purchases = Purchase.objects.filter(supplier=supplier)
            total_purchases = purchases.count()
            total_value = purchases.aggregate(total=Sum(F('quantity') * F('unit_price')))['total'] or 0
            data.append({
                'supplier': supplier.name,
                'total_purchases': total_purchases,
                'total_value': total_value,
            })
        return Response(data)

class InventoryValuationView(ListAPIView):
    def get(self, request):
        products = Product.objects.all()
        total_valuation = sum(product.stock_quantity * product.cost_price for product in products)
        data = {
            'total_inventory_valuation': total_valuation,
            'products': [
                {
                    'product': product.name,
                    'valuation': product.stock_quantity * product.cost_price,
                } for product in products
            ]
        }
        return Response(data)

# Batch expiry and alerts
class ExpiringBatchesView(ListAPIView):
    """Get batches that are expiring soon"""
    def get_queryset(self):
        from django.utils import timezone
        today = timezone.now().date()
        # Batches expiring within 30 days
        return Batch.objects.filter(
            expiry_date__gte=today,
            expiry_date__lte=today + timezone.timedelta(days=30),
            status='received',
            quantity__gt=0
        ).order_by('expiry_date')

    def get(self, request):
        batches = self.get_queryset()
        data = []
        for batch in batches:
            days_until_expiry = (batch.expiry_date - timezone.now().date()).days
            data.append({
                'id': batch.id,
                'batch_number': batch.batch_number,
                'product_name': batch.product.name,
                'supplier_name': batch.supplier.name if batch.supplier else 'N/A',
                'quantity': batch.quantity,
                'expiry_date': batch.expiry_date,
                'days_until_expiry': days_until_expiry,
                'urgency': 'critical' if days_until_expiry <= 7 else 'warning' if days_until_expiry <= 14 else 'info'
            })
        return Response(data)

class ExpiredBatchesView(ListAPIView):
    """Get batches that have expired"""
    def get_queryset(self):
        from django.utils import timezone
        return Batch.objects.filter(
            expiry_date__lt=timezone.now().date(),
            status='received',
            quantity__gt=0
        ).order_by('expiry_date')

    def get(self, request):
        batches = self.get_queryset()
        data = []
        for batch in batches:
            days_expired = (timezone.now().date() - batch.expiry_date).days
            data.append({
                'id': batch.id,
                'batch_number': batch.batch_number,
                'product_name': batch.product.name,
                'supplier_name': batch.supplier.name if batch.supplier else 'N/A',
                'quantity': batch.quantity,
                'expiry_date': batch.expiry_date,
                'days_expired': days_expired
            })
        return Response(data)

# Supplier performance analytics
class SupplierPerformanceView(ListAPIView):
    def get(self, request):
        from django.db.models import Sum, Count, Avg
        from django.utils import timezone
        from decimal import Decimal

        suppliers = Supplier.objects.all()
        data = []

        for supplier in suppliers:
            # Get all batches from this supplier
            batches = Batch.objects.filter(supplier=supplier, status='received')

            # Calculate metrics
            total_batches = batches.count()
            total_quantity = batches.aggregate(Sum('quantity'))['quantity__sum'] or 0
            total_value = sum(batch.quantity * batch.cost_price for batch in batches)

            # On-time delivery (batches received on or before expected date)
            on_time_deliveries = 0
            if hasattr(supplier, 'purchaseorder_set'):
                orders = supplier.purchaseorder_set.all()
                for order in orders:
                    if order.status == 'received':
                        expected_date = order.expected_delivery_date
                        if expected_date:
                            # Check if any batch from this order was received on time
                            order_batches = Batch.objects.filter(
                                supplier=supplier,
                                purchase_order_item__purchase_order=order
                            )
                            if order_batches.exists():
                                received_dates = [b.received_date for b in order_batches if b.received_date]
                                if received_dates and max(received_dates) <= expected_date:
                                    on_time_deliveries += 1

            # Quality metrics (expired batches as percentage)
            expired_batches = batches.filter(expiry_date__lt=timezone.now().date()).count()
            quality_score = ((total_batches - expired_batches) / total_batches * 100) if total_batches > 0 else 100

            data.append({
                'supplier': supplier.name,
                'total_batches': total_batches,
                'total_quantity': total_quantity,
                'total_value': float(total_value),
                'on_time_delivery_rate': (on_time_deliveries / max(1, orders.count())) * 100 if hasattr(supplier, 'purchaseorder_set') else 0,
                'quality_score': quality_score,
                'expired_batches': expired_batches
            })

        return Response(data)

# Product recall functionality
class ProductRecallViewSet(viewsets.ModelViewSet):
    queryset = Batch.objects.all()
    serializer_class = BatchSerializer

    @action(detail=True, methods=['post'])
    def recall(self, request, pk=None):
        """Mark a batch for recall and remove from stock"""
        batch = self.get_object()

        if batch.status == 'expired':
            return Response({'message': 'Batch is already expired'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            removed = stock.remove_batch(batch, user=_profile(request.user),
                                         reason=f'Product recall - Batch {batch.batch_number}')
        if not removed:
            return Response({'message': f'Batch {batch.batch_number} marked recalled (it had not been received, no stock removed)'})
        return Response({'message': f'Batch {batch.batch_number} recalled successfully'})

# Profit analysis views
class ProfitAnalysisView(ListAPIView):
    def get(self, request):
        from django.db.models import Sum
        from django.utils import timezone

        # Get date range from query params
        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')

        if not start_date or not end_date:
            # Default to current month
            today = timezone.now().date()
            start_date = today.replace(day=1)
            end_date = today

        from sales.models import Sale, SaleItem
        from reports.views import profit_by
        from django.db.models import DecimalField, ExpressionWrapper
        from django.db.models.functions import Coalesce
        period_sales = Sale.objects.filter(sale_date__date__range=[start_date, end_date])
        p = profit_by(period_sales)
        total_sales = {'total_revenue': p['net_sales'], 'total_cost': p['cost_of_goods_sold'],
                       'total_profit': p['gross_profit']}

        # Product-wise profit (itemised sales; units kept after returns, cost at time of sale)
        money = DecimalField(max_digits=14, decimal_places=2)
        kept = F('quantity') - F('returned_quantity')
        product_profits = SaleItem.objects.filter(sale__in=period_sales.filter(voided=False)).values(
            'product__name').annotate(
            revenue=Sum(ExpressionWrapper(F('unit_price') * kept, output_field=money)),
            cost=Sum(ExpressionWrapper(Coalesce(F('cost_price'), F('product__cost_price')) * kept,
                                       output_field=money)),
            quantity_sold=Sum(kept),
        ).annotate(profit=F('revenue') - F('cost')).order_by('-profit')

        data = {
            'period': {
                'start_date': start_date,
                'end_date': end_date
            },
            'summary': {
                'total_revenue': float(total_sales['total_revenue'] or 0),
                'total_cost': float(total_sales['total_cost'] or 0),
                'total_profit': float(total_sales['total_profit'] or 0),
                'profit_margin': (total_sales['total_profit'] or 0) / (total_sales['total_revenue'] or 1) * 100,
                'unitemised_sales': p['unitemised_sales'],
            },
            'product_analysis': list(product_profits)
        }

        return Response(data)
