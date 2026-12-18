"""Write off an outstanding top-up while retaining the original cash receipt."""
from django.utils import timezone
from rest_framework import serializers

from API.manual_notifications import NotificationConflict
from .amendment_workflow import active_refunds, cash_amount, matches_order_currency, original_receipt
from .currency import amendment_settlement
from .models import OrderAmendment, OrderAmendmentEvent, Reservation
from .operations import order_snapshot, outstanding_amendments, record_order_revision


def _waiver_allocation(row, reservations):
    if len(reservations) == 1:
        return {reservations[0].pk: row.balance_amount}
    before = row.before_snapshot
    amounts = before.get('lesson_receipts') or {
        str(item['id']): item['payable'] for item in before.get('reservations', [])
        if item.get('status') not in ('cancelled', 'deleted')
    }
    if set(amounts) == {str(item.pk) for item in reservations} and all(type(value) is int for value in amounts.values()):
        increases = {item.pk: max(0, item.payment_amount - amounts[str(item.pk)]) for item in reservations}
        if sum(increases.values()) == row.balance_amount:
            return {pk: value for pk, value in increases.items() if value}
    raise NotificationConflict('無法從舊版金額確認這筆待補款屬於哪些課程，請人工核對逐組應收後再處理折讓。')


def waive_topup(row, payment, actor, data, fingerprint):
    """Apply under the tenant and order locks held by process_balance."""
    group = row.group
    if row.is_resort_negotiated:
        raise serializers.ValidationError({'action': '手動協商差額不能使用確認折讓／免補。'})
    if not data.get('note'):
        raise serializers.ValidationError({'note': '請填寫折讓／免補原因'})
    if not payment or payment.status != 'paid':
        raise NotificationConflict('原付款須為已付款，請先核對付款狀態。')
    pending = list(outstanding_amendments(group))
    if any(item.status == 'topup_reported' for item in pending):
        raise NotificationConflict('會員已有補款回報待核對，請先完成核對或退回該回報。')
    if active_refunds(group).exists():
        raise NotificationConflict('已有差額退款申請或核准，請先完成或駁回退款作業。')
    if row.status != 'topup_due' or row.balance_amount <= 0:
        raise NotificationConflict('目前沒有可折讓的待補款。')
    if len(pending) != 1:
        raise NotificationConflict('有其他未結差額，請先完成差額核對。')
    currency, native_amount = cash_amount(row)
    if not matches_order_currency(group, currency) or native_amount <= 0:
        raise NotificationConflict('差額原幣資料不完整，請先核對原付款。')
    receipt = original_receipt(group, payment, currency)
    if type(receipt) is not int or receipt < 0:
        raise NotificationConflict('原實收缺少可核對的金額，請先人工核對原付款。')

    reservations = list(Reservation.objects.live().select_for_update().filter(group=group)
                        .exclude(status__in=('cancelled', 'deleted')).order_by('pk'))
    previous = sum(item.payment_amount for item in reservations)
    new = previous - row.balance_amount
    if not reservations or new < 0 or previous != row.new_total:
        raise NotificationConflict('待補款與目前應收金額不一致，請先人工核對。')
    allocation = _waiver_allocation(row, reservations)
    for item in reservations:
        if item.pk not in allocation:
            continue
        gross = item.course_fee + item.coach_fee + (item.addon_fee or 0) + item.language_fee + item.equipment_rental_fee
        if (item.total_fee != gross or item.payment_amount != max(0, gross - item.discount_amount)
                or allocation[item.pk] > item.payment_amount):
            raise NotificationConflict('這組課程缺少可核對的舊費用明細，請先人工核對應收，避免重新分攤。')
    try:
        settlement = amendment_settlement(group, previous, new, pending=[row])
    except ValueError as error:
        raise NotificationConflict(str(error)) from error
    if settlement and settlement['balance_amount'] != 0:
        raise NotificationConflict('折讓後仍有原幣差額，請先人工核對。')

    before = order_snapshot(group)
    if not group.revisions.exists():
        record_order_revision(group, user=actor, change_type='create', reason='首次修改前原單留底')
    for item in reservations:
        if amount := allocation.get(item.pk):
            Reservation.objects.filter(pk=item.pk).update(discount_amount=item.discount_amount + amount,
                                                          payment_amount=item.payment_amount - amount)
    now = timezone.now()
    details = {
        'kind': 'waive_topup', 'previous_total': previous, 'waived_amount': row.balance_amount,
        'new_total': new, 'original_received': receipt, 'currency': currency, 'remaining_due': 0,
        'allocation': allocation, 'approved_by': actor.get_full_name() or actor.get_username(),
        'approved_by_id': actor.pk, 'approved_at': now.isoformat(),
        'native_waived_amount': native_amount,
    }
    revision = record_order_revision(group, user=actor, change_type='reduce', reason=data['note'],
                                     previous_total=previous, adjustment_details=details)
    # A superseded receivable and a zero-balance amendment never enter cash rollups.
    row.status = 'superseded'
    row.updated_at = now
    row.save(update_fields=['status', 'updated_at'])
    OrderAmendment.objects.create(
        group=group, revision=revision, created_by=actor, request_key=data['request_key'],
        request_fingerprint=fingerprint, reason=data['note'], previous_total=previous, new_total=new,
        difference_amount=-row.balance_amount, balance_amount=0, status='no_difference',
        before_snapshot=before, currency_snapshot=settlement,
    )
    event = OrderAmendmentEvent.objects.create(
        amendment=row, request_key=data['request_key'], request_fingerprint=fingerprint, actor=actor,
        action='waive_topup', previous_status='topup_due', status='superseded',
        payload={'note': data['note'], 'adjustment_details': details, 'revision': revision.version},
    )
    from .amendment_notifications import prepare_amendment_notice
    prepare_amendment_notice(row, actor, event, notify_email=data.get('notify_customer', False))
    return event
