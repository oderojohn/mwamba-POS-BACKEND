import hmac
import logging

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from myshop.pagination import StandardResultsPagination

from . import bizkit, services
from .models import KraInvoice, KraLog

logger = logging.getLogger(__name__)


def _is_manager(user):
    p = getattr(user, 'userprofile', None)
    return user.is_superuser or bool(p and p.role in ('admin', 'manager'))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def config(request):
    """Business details for receipts and whether Bizkit is connected (no secrets)."""
    return Response(services.public_config())


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def invoice_list(request):
    if not _is_manager(request.user):
        return Response({'error': 'Admin or Manager role required'}, status=status.HTTP_403_FORBIDDEN)
    qs = KraInvoice.objects.select_related('sale', 'original').order_by('-invoice_number')
    st = request.query_params.get('status')
    if st:
        qs = qs.filter(status=st)
    doc = request.query_params.get('document_type')
    if doc:
        qs = qs.filter(document_type=doc)
    paginator = StandardResultsPagination()
    page = paginator.paginate_queryset(qs, request)
    return paginator.get_paginated_response(
        [services.invoice_dict(i, include_credit_notes=False) for i in page])


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def invoice_retry(request, pk):
    if not _is_manager(request.user):
        return Response({'error': 'Admin or Manager role required'}, status=status.HTTP_403_FORBIDDEN)
    inv = KraInvoice.objects.filter(pk=pk).first()
    if not inv:
        return Response({'error': 'KRA document not found'}, status=status.HTTP_404_NOT_FOUND)
    if not bizkit.is_configured():
        return Response({'error': 'Bizkit is not connected yet', **services.invoice_dict(inv)},
                        status=status.HTTP_400_BAD_REQUEST)
    services.log_event('retry_requested', inv, user=getattr(request.user, 'userprofile', None),
                       message=f'Retry requested by {request.user.username} (status {inv.status})')
    if inv.status in (KraInvoice.PENDING, KraInvoice.FAILED):
        # earlier documents must go first (chronological order), so send the queue up to this one
        services.transmit_pending()
    inv.refresh_from_db()
    return Response(services.invoice_dict(inv))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def log_list(request):
    """Audit log of Bizkit requests, webhooks and document events (manager/admin)."""
    if not _is_manager(request.user):
        return Response({'error': 'Admin or Manager role required'}, status=status.HTTP_403_FORBIDDEN)
    qs = KraLog.objects.select_related('user__user').all()
    p = request.query_params
    if p.get('invoice'):
        qs = qs.filter(invoice_id=p['invoice'])
    if p.get('invoice_number'):
        qs = qs.filter(invoice_number=p['invoice_number'])
    if p.get('kind'):
        qs = qs.filter(kind=p['kind'])
    if p.get('success') in ('true', 'false'):
        qs = qs.filter(success=p['success'] == 'true')
    paginator = StandardResultsPagination()
    page = paginator.paginate_queryset(qs, request)
    return paginator.get_paginated_response([{
        'id': x.id, 'created_at': x.created_at.isoformat(), 'kind': x.kind, 'action': x.action,
        'endpoint': x.endpoint, 'http_status': x.http_status, 'success': x.success,
        'duration_ms': x.duration_ms, 'message': x.message, 'invoice_id': x.invoice_id,
        'invoice_number': x.invoice_number, 'user': x.user.user.username if x.user_id else None,
        'request': x.request, 'response': x.response,
    } for x in page])


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def webhook(request, secret):
    """Bizkit webhook. The URL carries a secret (BIZKIT_WEBHOOK_SECRET) because the
    Bizkit API documents no request signing."""
    expected = bizkit.setting('BIZKIT_WEBHOOK_SECRET')
    if not expected or not hmac.compare_digest(str(secret), expected):
        services.log_event('webhook_rejected', success=False, kind=KraLog.WEBHOOK,
                           message=f'Wrong webhook secret from {request.META.get("REMOTE_ADDR")}')
        return Response({'success': False}, status=status.HTTP_404_NOT_FOUND)
    try:
        inv = services.apply_webhook(request.data)
    except services.KraError as e:
        logger.warning('KRA webhook rejected: %s', e)
        return Response({'success': False, 'message': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'success': True, 'invoice_number': inv.invoice_number, 'status': inv.status})


@api_view(['GET', 'POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def cron_transmit(request):
    """Resend waiting documents. Called by a scheduler with `Authorization: Bearer <CRON_SECRET>`."""
    expected = bizkit.setting('CRON_SECRET')
    given = request.headers.get('Authorization', '').removeprefix('Bearer ').strip()
    if not expected or not hmac.compare_digest(given, expected):
        return Response({'success': False}, status=status.HTTP_404_NOT_FOUND)
    return Response({'success': True, 'sent': services.transmit_pending()})
