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
from booking.models import NewebpayMerchant, Payment, ReservationGroup
from booking.newebpay_settings import merchant_credentials, merchant_environment_allowed

logger = logging.getLogger(__name__)


def _trade_no(payment):
    data=payment.DataJSON if isinstance(payment.DataJSON,dict) else {}
    gateway=data.get('gateway_response') if isinstance(data.get('gateway_response'),dict) else {}
    result=gateway.get('Result') if isinstance(gateway.get('Result'),dict) else {}
    return str(result.get('TradeNo') or '')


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
        number=str(result.get('MerchantOrderNo',''))
        amount=Decimal(str(result.get('Amt','')))
        if not number.isascii() or not number.isdecimal() or not amount.is_finite() or amount<=0:
            raise ValueError('Invalid order or amount')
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
    rows=list(Payment.objects.live().select_for_update().filter(reservation_group=group).order_by('-created_at','-pk'))
    if not rows:
        return HttpResponse('Payment not found',status=404)
    payment=rows[0]
    trade_no=str(result.get('TradeNo') or '')
    if trade_no and any(_trade_no(row)==trade_no for row in rows):
        # Same gateway transaction already booked on this order: a replay must change nothing.
        return HttpResponse('OK')
    contact=next((row.DataJSON['contact'] for row in rows
                  if isinstance(row.DataJSON,dict) and isinstance(row.DataJSON.get('contact'),dict)),None)
    already_settled=payment.status in {'paid','refunded'}
    if already_settled and not trade_no:
        return HttpResponse('OK')
    if not already_settled:
        if payment.status == 'expired' or (
            payment.status == 'unpaid' and payment.expires_at and payment.expires_at <= timezone.now()
        ):
            logger.warning('Authenticated payment callback after expiry for order %s requires reconciliation', group.pk)
            return HttpResponse('Payment state requires reconciliation', status=409)
        if (group.currency_snapshot or {}).get('currency','TWD') != 'TWD':
            return HttpResponse('Currency requires reconciliation',status=409)
        expected=group.reservations.live().exclude(status__in=['deleted','cancelled']).aggregate(total=Sum('payment_amount'))['total'] or 0
        if amount != Decimal(str(expected)):
            return HttpResponse('Amount requires reconciliation',status=409)
        if payment.status not in {'unpaid','pending'}:
            return HttpResponse('Payment state requires reconciliation',status=409)
    stored=dict(payment.DataJSON) if isinstance(payment.DataJSON,dict) else {}
    if already_settled:
        # Money arrived on top of a payment that is already paid/refunded (e.g. the bank statement
        # was reconciled first). Keep the gateway receipt as its own row and flag it for staff.
        gateway={'gateway_response':payload,'needs_review':'duplicate_receipt','duplicate_of_payment_id':payment.pk}
        if contact: gateway['contact']=contact
        Payment.objects.create(reservation_group=group,user_id=group.user_id,status='paid',
                               payment_method='newebpay',DataJSON=gateway)
        logger.warning('Gateway receipt on already settled order %s stored for review',group.pk)
        return HttpResponse('OK')
    if payment.status == 'pending' and payment.payment_method == 'TT':
        # The customer already reported a bank transfer. Keep that report untouched
        # (staff verify or reject it) and book the gateway money on its own, newer paid row.
        gateway={'gateway_response':payload,'transfer_report_payment_id':payment.pk}
        if contact: gateway['contact']=contact
        if 'settlement' in stored:
            gateway['settlement']=stored['settlement']
        payment=Payment.objects.create(reservation_group=group,user_id=group.user_id,status='paid',
                                       payment_method='newebpay',DataJSON=gateway)
    else:
        stored['gateway_response']=payload
        payment.status='paid';payment.payment_method='newebpay';payment.user_id=group.user_id
        payment.DataJSON=stored
        payment.save(update_fields=['status','payment_method','user','DataJSON','updated_at'])
    record_paid_capacity_conflict(group, payment)
    from .loyalty import sync_order_loyalty
    sync_order_loyalty(group, confirmed_base=int(amount))
    return HttpResponse('OK')
