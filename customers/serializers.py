from rest_framework import serializers
from .models import Customer, LoyaltyTransaction

class CustomerSerializer(serializers.ModelSerializer):
    # declared explicitly so the PIN is upper-cased before it is validated
    kra_pin = serializers.CharField(required=False, allow_blank=True, max_length=20)

    def validate_kra_pin(self, value):
        from kra.services import clean_pin, KraError
        try:
            return clean_pin(value)
        except KraError as e:
            raise serializers.ValidationError(str(e))

    def validate_phone(self, value):
        return (value or '').strip() or None  # empty phone stored as NULL (phone is unique)

    class Meta:
        model = Customer
        fields = '__all__'

class LoyaltyTransactionSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.name', read_only=True)
    
    class Meta:
        model = LoyaltyTransaction
        fields = '__all__'