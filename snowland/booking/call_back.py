"""Authenticate gateway callbacks against the order's school, not a caller-selected user."""
import json
import logging
import re
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from Client.models import Client
from Client.tenant_settings import gateway_settings
from booking.capacity import record_paid_capacity_conflict
from booking.Newebpay import aes256_cbc_decrypt, sha256_hash
from booking.models import NewebpayMerchant, NewebpayReceipt, Payment, ReservationGroup
from booking.newebpay_settings import merchant_credentials, merchant_environment_allowed

logger = logging.getLogger(__name__)


def legacy_amount_matches(value, amount):
    try:
        previous = Decimal(str(value))
    except InvalidOperation:
        return False
    return previous.is_finite() and previous == amount


def reconciliation_response(receipt, reason):
    receipt.reconciliation_reason = reason
    receipt.save(update_fields=['reconciliation_reason'])
    return HttpResponse(reason, status=409)


@csrf_exempt
@transaction.atomic
def call_back(request, tunnel):
    if tunnel != 'NewebPay':
        return HttpResponse('Unknown gateway',status=404)
    if request.method != 'POST':
        return HttpResponse('Method not allowed',status=405)
    code=request.GET.get('client_code') or getattr(settings,'SNOWLAND_LEGACY_PAYMENT_CLIENT_CODE','snowland')
    school=Client.objects.filter(internal_code=code).first()
    revision = request.GET.get('merchant_revision')
    merchant = None
    if revision is not None:
        if not school or not re.fullmatch(r'[1-9][0-9]{0,17}', revision):
            return HttpResponse('Invalid merchant revision', status=400)
        merchant = NewebpayMerchant.objects.filter(pk=revision, client=school).first()
        credentials = merchant_credentials(merchant) if merchant and merchant_environment_allowed(merchant) else None
    else:
        credentials=gateway_settings(school) if school else None
    if not credentials:
        return HttpResponse('Payment gateway unavailable',status=503)
    if request.POST.get('MerchantID') != credentials['MerchantID']:
        return HttpResponse('Invalid merchant',status=400)
    info=request.POST.get('TradeInfo','');signature=request.POST.get('TradeSha','')
    if not re.fullmatch(r'[0-9A-F]{64}',signature) or not compare_digest(sha256_hash(info,credentials['HashKey'],credentials['HashIV']),signature):
        return HttpResponse('Invalid signature',status=400)
    try:
        payload=json.loads(aes256_cbc_decrypt(info,credentials['HashKey'],credentials['HashIV']))
        result=payload.get('Result') or {}
        number = str(result.get('MerchantOrderNo', ''))
        amount = Decimal(str(result.get('Amt', '')))
        if not re.fullmatch(r'[0-9]{1,19}', number) or not 0 < int(number) <= 2**63 - 1:
            raise ValueError('Invalid order')
        if not amount.is_finite() or not 0 < amount <= 2**63 - 1 or amount != amount.to_integral_value():
            raise ValueError('Invalid amount')
        amount = int(amount)
    except (ValueError,TypeError,InvalidOperation,AttributeError):
        return HttpResponse('Invalid payment data',status=400)
    if result.get('MerchantID',credentials['MerchantID']) != credentials['MerchantID']:
        return HttpResponse('Invalid merchant',status=400)
    if payload.get('Status') != 'SUCCESS':
        return HttpResponse('Payment not successful',status=400)
    Client.objects.select_for_update().get(pk=school.pk)
    group=ReservationGroup.all_objects.select_for_update().filter(pk=number,client=school).first()
    if not group:
        return HttpResponse('Order not found',status=404)
    if group.newebpay_merchant_id != (merchant.pk if merchant else None):
        return HttpResponse('Order merchant requires reconciliation', status=409)
    if group.is_deleted:
        logger.warning('Authenticated payment callback for archived order %s requires reconciliation', group.pk)
        return HttpResponse('Archived order requires reconciliation', status=409)
    if group.is_test:
        return HttpResponse('Test order requires reconciliation', status=409)
    payment = Payment.objects.live().select_for_update().filter(
        reservation_group=group,
    ).order_by('-created_at', '-pk').first()
    if not payment:
        return HttpResponse('Payment not found', status=404)

    trade_no = result.get('TradeNo')
    if not isinstance(trade_no, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', trade_no):
        return HttpResponse('Invalid payment data', status=400)
    # The tenant and order locks serialize the receipt and the existing payment transition.
    gateway_paid_at = result.get('PayTime')
    receipt, created = NewebpayReceipt.objects.get_or_create(
        client=school,
        environment=merchant.environment if merchant else 'production',
        merchant_id=credentials['MerchantID'],
        trade_no=trade_no,
        defaults={
            'merchant_order_no': number,
            'reservation_group': group,
            'amount_twd': amount,
            'gateway_paid_at': gateway_paid_at[:40] if isinstance(gateway_paid_at, str) else '',
        },
    )
    if not created:
        if receipt.reservation_group_id != group.pk or receipt.amount_twd != amount:
            return HttpResponse('Trade requires reconciliation', status=409)
        if receipt.reconciliation_reason:
            return HttpResponse(receipt.reconciliation_reason, status=409)
        return HttpResponse('OK')

    # Old bot versions wrote the authenticated success only to Payment. Import its
    # identity on replay without reapplying it, even if staff later changed the status.
    previous_gateway_payment = None
    for old_payment in Payment.all_objects.filter(
        reservation_group=group, DataJSON__gateway_response__Status='SUCCESS',
    ).order_by('pk'):
        old_result = old_payment.DataJSON['gateway_response'].get('Result')
        if not isinstance(old_result, dict):
            continue
        old_number = str(old_result.get('MerchantOrderNo', ''))
        if not re.fullmatch(r'[0-9]{1,19}', old_number) or int(old_number) != group.pk:
            continue
        previous_gateway_payment = old_payment
        if old_result.get('TradeNo') == trade_no and old_result.get('MerchantID') == receipt.merchant_id:
            if not legacy_amount_matches(old_result.get('Amt'), amount):
                return reconciliation_response(receipt, 'Trade requires reconciliation')
            receipt.applied_payment = old_payment
            receipt.save(update_fields=['applied_payment'])
            return HttpResponse('OK')

    if payment.status in {'paid', 'refunded'} or previous_gateway_payment or group.newebpay_receipts.filter(
        applied_payment__isnull=False,
    ).exists():
        return HttpResponse('OK')
    if payment.status == 'expired' or (
        payment.status == 'unpaid' and payment.expires_at and payment.expires_at <= timezone.now()
    ):
        logger.warning('Authenticated payment callback after expiry for order %s requires reconciliation', group.pk)
        return reconciliation_response(receipt, 'Payment state requires reconciliation')
    if (group.currency_snapshot or {}).get('currency', 'TWD') != 'TWD':
        return reconciliation_response(receipt, 'Currency requires reconciliation')
    expected = group.reservations.live().exclude(
        status__in=['deleted', 'cancelled'],
    ).aggregate(total=Sum('payment_amount'))['total'] or 0
    if amount != expected:
        return reconciliation_response(receipt, 'Amount requires reconciliation')
    if payment.status not in {'unpaid', 'pending'}:
        return reconciliation_response(receipt, 'Payment state requires reconciliation')

    stored = dict(payment.DataJSON) if isinstance(payment.DataJSON, dict) else {}
    if payment.payment_method == 'TT' and re.fullmatch(r'[0-9]{5}', payment.bank_account or ''):
        receipt.prior_transfer_report = {
            'payment_id': payment.pk,
            'status': payment.status,
            'bank_account': payment.bank_account,
            'payment_account_id': payment.payment_account_id,
            'user_id': payment.user_id,
            'payment_updated_at': payment.updated_at.isoformat(),
            'settlement': stored.get('settlement'),
            'rejected_at': stored.get('transfer_report_rejected_at'),
            'rejected_by_id': stored.get('transfer_report_rejected_by_id'),
        }
    stored['gateway_response'] = payload  # Used by existing settlement and refund readers.
    payment.status = 'paid'
    payment.payment_method = 'newebpay'
    payment.user_id = group.user_id
    payment.DataJSON = stored
    payment.save(update_fields=['status', 'payment_method', 'user', 'DataJSON', 'updated_at'])
    receipt.applied_payment = payment
    receipt.save(update_fields=['applied_payment', 'prior_transfer_report'])
    record_paid_capacity_conflict(group, payment)
    from .loyalty import sync_order_loyalty
    sync_order_loyalty(group, confirmed_base=amount)
    return HttpResponse('OK')
