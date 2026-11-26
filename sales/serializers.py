from rest_framework import serializers
from .models import Cart, CartItem, Sale, SaleItem, Return, ReturnItem, Invoice, InvoiceItem, AuditLog, ExchangeItem

class CartItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)

    class Meta:
        model = CartItem
        fields = '__all__'
        read_only_fields = ('id',)

class CartSerializer(serializers.ModelSerializer):
    items = CartItemSerializer(source='cartitem_set', many=True, read_only=True)
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    cashier_name = serializers.CharField(source='cashier.user.username', read_only=True)

    class Meta:
        model = Cart
        fields = '__all__'
        read_only_fields = ('id', 'created_at', 'updated_at')

class SaleItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    returned_quantity = serializers.IntegerField(read_only=True)
    remaining_quantity = serializers.IntegerField(read_only=True)
    is_fully_returned = serializers.BooleanField(read_only=True)

    class Meta:
        model = SaleItem
        fields = '__all__'

class SaleSerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()
    payment_method = serializers.SerializerMethodField()
    split_data = serializers.SerializerMethodField()
    voided_by_name = serializers.SerializerMethodField()
    edited_by_name = serializers.SerializerMethodField()
    kra_invoice = serializers.SerializerMethodField()

    def get_kra_invoice(self, obj):
        from kra.services import sale_invoice_dict
        return sale_invoice_dict(obj)

    class Meta:
        model = Sale
        fields = ['id', 'customer', 'customer_name', 'shift', 'sale_type', 'total_amount', 
                  'tax_amount', 'discount_amount', 'final_amount', 'sale_date', 
                  'receipt_number', 'return_code_used', 'return_code_amount',
                  'voided', 'void_reason', 'voided_at', 'voided_by', 
                  'edit_reason', 'edited_at', 'edited_by', 'payment_method', 'split_data', 
                  'voided_by_name', 'edited_by_name', 'items', 'cart', 'client_txn_id', 'kra_invoice']
        read_only_fields = fields  # sales change only through checkout/void/return endpoints
    
    def get_items(self, obj):
        items = list(obj.saleitem_set.all())
        
        return [
            {
                'id': item.id,
                'product': item.product.id if item.product else None,
                'product_name': item.product.name if item.product else None,
                'quantity': item.quantity,
                'quantity_returned': item.returned_quantity,
                'quantity_remaining': item.quantity - item.returned_quantity,
                'unit_price': str(item.unit_price),
                'discount': str(item.discount)
            }
            for item in items
        ]

    def get_customer_name(self, obj):
        try:
            return obj.customer.name if obj.customer else None
        except AttributeError:
            return None

    @staticmethod
    def _payments(obj):
        """Payments from the prefetch cache (no query per sale when prefetched).
        Voided sales have refunded payments; fall back to those so the method still shows."""
        allp = list(obj.payment_set.all())
        done = [p for p in allp if p.status == 'completed']
        return done or [p for p in allp if p.status == 'refunded']

    def get_payment_method(self, obj):
        # Determine payment method based on payment records
        payments = self._payments(obj)
        if not payments:
            return 'cash'

        # Collect all payment methods from all payments, expanding split payments
        payment_methods = set()
        for payment in payments:
            if payment.payment_type == 'split' and payment.split_data:
                for method, amount in payment.split_data.items():
                    if float(amount) > 0:
                        payment_methods.add(method)
            else:
                payment_methods.add(payment.payment_type)

        # If multiple payment methods, it's a split payment
        if len(payment_methods) > 1:
            return 'split'
        elif len(payment_methods) == 1:
            return list(payment_methods)[0]
        else:
            return 'cash'

    def get_split_data(self, obj):
        # For split payments, reconstruct split_data from payment records
        payments = self._payments(obj)
        if len(payments) > 1:
            split_data = {}
            for payment in payments:
                split_data[payment.payment_type] = float(payment.amount)
            return split_data

        # Fallback to old logic for legacy split payments
        split_payment = next((p for p in obj.payment_set.all() if p.payment_type == 'split'), None)
        if split_payment and split_payment.split_data:
            # Only return if it's truly split (both amounts > 0)
            split_data = {k: v for k, v in split_payment.split_data.items() if float(v) > 0}
            if len(split_data) > 1:
                return split_data
        return None

    def get_voided_by_name(self, obj):
        try:
            return obj.voided_by.user.username if obj.voided_by else None
        except AttributeError:
            return None

    def get_edited_by_name(self, obj):
        try:
            return obj.edited_by.user.username if obj.edited_by else None
        except AttributeError:
            return None

class ReturnSerializer(serializers.ModelSerializer):
    sale_receipt = serializers.CharField(source='sale.receipt_number', read_only=True)
    processed_by_name = serializers.CharField(source='processed_by.user.username', read_only=True)
    items = serializers.SerializerMethodField()
    exchange_items = serializers.SerializerMethodField()
    return_code = serializers.SerializerMethodField()
    # Add aliases for frontend compatibility
    created_at = serializers.DateTimeField(source='return_date', read_only=True)
    total_amount = serializers.DecimalField(source='total_refund_amount', max_digits=10, decimal_places=2, read_only=True)
    returned_by_name = serializers.CharField(source='processed_by.user.username', read_only=True)

    class Meta:
        model = Return
        fields = '__all__'

    def get_items(self, obj):
        return ReturnItemSerializer(obj.items.all(), many=True).data

    def get_exchange_items(self, obj):
        # Return empty list if exchange_items doesn't exist
        if hasattr(obj, 'exchange_items'):
            return ExchangeItemSerializer(obj.exchange_items.all(), many=True).data
        return []
    
    def get_return_code(self, obj):
        codes = list(obj.return_codes.all())  # prefetched by ReturnViewSet
        return codes[0].code if codes else None


class ReturnItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='sale_item.product.name', read_only=True)
    unit_price = serializers.DecimalField(source='sale_item.unit_price', max_digits=10, decimal_places=2, read_only=True)
    quantity = serializers.IntegerField(read_only=True)

    class Meta:
        model = ReturnItem
        fields = '__all__'


class ExchangeItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)

    class Meta:
        model = ExchangeItem
        fields = '__all__'


class ValidateReturnCodeSerializer(serializers.Serializer):
    """Serializer for validating return codes"""
    code = serializers.CharField(max_length=12)
    expected_amount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False)


class GenerateReturnCodeSerializer(serializers.Serializer):
    """Serializer for generating return codes"""
    return_record_id = serializers.IntegerField()
    refund_amount = serializers.DecimalField(max_digits=10, decimal_places=2)


class InvoiceItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True)
    subtotal = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    tax_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    total = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = InvoiceItem
        fields = '__all__'

class InvoiceSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    items = InvoiceItemSerializer(many=True, read_only=True)
    is_overdue = serializers.BooleanField(read_only=True)
    created_by_name = serializers.CharField(source='created_by.user.username', read_only=True)

    class Meta:
        model = Invoice
        fields = '__all__'
        read_only_fields = ('invoice_number', 'created_at', 'updated_at')

    def create(self, validated_data):
        items_data = self.context['request'].data.get('items', [])
        invoice = super().create(validated_data)

        # Create invoice items
        for item_data in items_data:
            InvoiceItem.objects.create(
                invoice=invoice,
                product_id=item_data.get('product'),
                description=item_data['description'],
                quantity=item_data['quantity'],
                unit_price=item_data['unit_price'],
                tax_rate=item_data.get('tax_rate', 0),
                discount_amount=item_data.get('discount_amount', 0)
            )

        # Calculate totals
        invoice.subtotal = sum(item.subtotal for item in invoice.items.all())
        invoice.tax_amount = sum(item.tax_amount for item in invoice.items.all())
        invoice.discount_amount = sum(item.discount_amount for item in invoice.items.all())
        invoice.total_amount = invoice.subtotal + invoice.tax_amount - invoice.discount_amount
        invoice.save()

        return invoice


class AuditLogSerializer(serializers.ModelSerializer):
    user_name = serializers.CharField(source='user.user.username', read_only=True)
    user_role = serializers.CharField(source='user.role', read_only=True)

    class Meta:
        model = AuditLog
        fields = '__all__'
        read_only_fields = ('id', 'timestamp', 'ip_address', 'user_agent')
