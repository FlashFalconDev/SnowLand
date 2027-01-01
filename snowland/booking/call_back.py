"""Authenticate gateway callbacks against the order's school, not a caller-selected user."""
import json
import logging
import re
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from django.conf import settings
from django.db import transaction
from django.db.models import Q, Sum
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

ARCHIVED_ORDER = 'Archived order requires reconciliation'
PAYMENT_NOT_FOUND = 'Payment not found'
TRADE_CONFLICT = 'Trade requires reconciliation'
RECORDED_PAYMENT = 'Order already has a recorded payment'
FINAL_PAYMENT_REASONS = {
    'paid': 'Order payment already paid',
    'refunded': 'Order payment already refunded',
}


def legacy_amount_matches(value, amount):
    try:
        previous = Decimal(str(value))
    except InvalidOperation:
        return False
    return previous.is_finite() and previous == amount


def receipt_response(reason):
    if not reason or reason == RECORDED_PAYMENT or reason in FINAL_PAYMENT_REASONS.values():
        return HttpResponse('OK')
    return HttpResponse(reason, status=404 if reason == PAYMENT_NOT_FOUND else 409)


def reconciliation_response(receipt, reason):
    receipt.reconciliation_reason = reason
    receipt.save(update_fields=['reconciliation_reason'])
    return receipt_response(reason)


def gateway_order_matches(number, order_id):
    number = str(number)
    return bool(re.fullmatch(r'[0-9]{1,19}', number)) and int(number) == order_id


def normalize_trade_number(value):
    return str(value) if type(value) is int else value


def legacy_trade_belongs_to_another_order(group, environment, merchant_id, trade_no):
    # Issued forms pin a merchant revision. Forms without a revision used production.
    environment_match = Q(
        reservation_group__newebpay_merchant__environment=environment,
        reservation_group__newebpay_merchant__client_id=group.client_id,
    )
    if environment == 'production':
        environment_match |= Q(reservation_group__newebpay_merchant__isnull=True)
    trade_match = Q(DataJSON__gateway_response__Result__TradeNo=trade_no)
    # Legacy payments kept the gateway JSON, where a serial could be an integer.
    if re.fullmatch(r'0|-?[1-9][0-9]*', trade_no):
        trade_match |= Q(DataJSON__gateway_response__Result__TradeNo=int(trade_no))
    candidates = Payment.all_objects.filter(
        environment_match,
        trade_match,
        reservation_group__client_id=group.client_id,
        reservation_group__is_test=False,
        DataJSON__gateway_response__Status='SUCCESS',
        DataJSON__gateway_response__Result__MerchantID=merchant_id,
    ).exclude(reservation_group=group).values_list(
        'reservation_group_id', 'DataJSON__gateway_response__Result__MerchantOrderNo',
    )
    # A moved payment row does not establish the original order's merchant revision.
    return any(gateway_order_matches(number, order_id) for order_id, number in candidates)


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
    if group.is_test:
        return receipt_response(ARCHIVED_ORDER if group.is_deleted else 'Test order requires reconciliation')
    if group.is_deleted:
        payment = None
        unavailable_reason = ARCHIVED_ORDER
    else:
        payment = Payment.objects.live().select_for_update().filter(
            reservation_group=group,
        ).order_by('-created_at', '-pk').first()
        unavailable_reason = PAYMENT_NOT_FOUND if payment is None else ''

    trade_no = normalize_trade_number(result.get('TradeNo'))
    if not isinstance(trade_no, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', trade_no):
        if unavailable_reason:
            return receipt_response(unavailable_reason)
        return HttpResponse('Invalid payment data', status=400)

    # The tenant and order locks serialize the receipt and the existing payment transition.
    identity = {
        'client': school,
        'environment': merchant.environment if merchant else 'production',
        'merchant_id': credentials['MerchantID'],
        'trade_no': trade_no,
    }
    receipt = NewebpayReceipt.objects.filter(**identity).first()
    created = False
    if receipt is None:
        if legacy_trade_belongs_to_another_order(group, identity['environment'], identity['merchant_id'], trade_no):
            return receipt_response(TRADE_CONFLICT)
        gateway_paid_at = result.get('PayTime')
        receipt, created = NewebpayReceipt.objects.get_or_create(
            **identity,
            defaults={
                'merchant_order_no': number,
                'reservation_group': group,
                'amount_twd': amount,
                'gateway_paid_at': gateway_paid_at[:40] if isinstance(gateway_paid_at, str) else '',
            },
        )
    if not created:
        if unavailable_reason:
            return receipt_response(unavailable_reason)
        if receipt.reservation_group_id != group.pk or receipt.amount_twd != amount:
            return receipt_response(TRADE_CONFLICT)
        if payment.status in FINAL_PAYMENT_REASONS:
            return HttpResponse('OK')  # Staff settled the order; a resend has nothing left to do.
        return receipt_response(receipt.reconciliation_reason)
    if unavailable_reason:
        return reconciliation_response(receipt, unavailable_reason)

    # Old bot versions wrote the authenticated success only to Payment. Import its
    # identity on replay without reapplying it, even if staff later changed the status.
    previous_gateway_payment = None
    for old_payment in Payment.all_objects.filter(
        reservation_group=group, DataJSON__gateway_response__Status='SUCCESS',
    ).order_by('pk'):
        old_result = old_payment.DataJSON['gateway_response'].get('Result')
        if not isinstance(old_result, dict):
            continue
        if not gateway_order_matches(old_result.get('MerchantOrderNo'), group.pk):
            continue
        previous_gateway_payment = old_payment
        old_trade_no = normalize_trade_number(old_result.get('TradeNo'))
        if old_trade_no == trade_no and old_result.get('MerchantID') == receipt.merchant_id:
            if not legacy_amount_matches(old_result.get('Amt'), amount):
                return reconciliation_response(receipt, TRADE_CONFLICT)
            if NewebpayReceipt.objects.filter(applied_payment=old_payment).exists():
                return reconciliation_response(receipt, RECORDED_PAYMENT)
            receipt.applied_payment = old_payment
            receipt.save(update_fields=['applied_payment'])
            return HttpResponse('OK')

    if payment.status in FINAL_PAYMENT_REASONS:
        return reconciliation_response(receipt, FINAL_PAYMENT_REASONS[payment.status])
    if previous_gateway_payment or group.newebpay_receipts.filter(applied_payment__isnull=False).exists():
        return reconciliation_response(receipt, RECORDED_PAYMENT)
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
    bank_account = payment.bank_account or ''
    reported_digits = payment.payment_method == 'TT' and len(bank_account) == 5 and bank_account.isdigit()
    if reported_digits or stored.get('transfer_report_rejected_at'):
        receipt.prior_transfer_report = {
            'payment_id': payment.pk,
            'status': payment.status,
            'payment_method': payment.payment_method,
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
