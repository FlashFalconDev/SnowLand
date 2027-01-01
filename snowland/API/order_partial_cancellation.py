"""Preview and confirm cancellation of one reservation under the order lock."""
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers

from Client.models import Client
from booking.amendment_workflow import CANCELLATION_STATUSES, available_refund, original_receipt
from booking.assessment import UNSUBMITTED_COACH_DRAFT
from booking.capacity import lock_booking_resources
from booking.course_cache import clear_course_data_cache
from booking.currency import amendment_settlement, order_settlement
from booking.insurance_ledger_models import InsuranceLedgerEntry
from booking.lesson_member_origins import current_origins, live_origins
from booking.models import Booking, MemberDetail, OrderAmendment, Reservation, ReservationGroup
from booking.notification_recipients import COURSE_RECIPIENT_EVENTS
from booking.operations import (order_snapshot, outstanding_amendments, record_order_revision,
                                schedule_group_notifications, sync_group_payment_window)
from .manual_notifications import NotificationConflict
from .order_amendments import StrictInput, WholeNumber, amendment_digest, amendment_state


class PartialCancellationQuoteInput(StrictInput):
    reservation_id = WholeNumber(min_value=1)
    refund_amount = WholeNumber(min_value=0, max_value=2147483647, required=False)


class PartialCancellationConfirmInput(PartialCancellationQuoteInput):
    quote_token = serializers.CharField(max_length=4000)
    request_key = serializers.UUIDField()
    reason = serializers.CharField(max_length=1000)
    notify_customer = serializers.BooleanField(default=False)


def quote_partial_cancellation(group, data, actor):
    if group.cancellation_requests.filter(status__in=CANCELLATION_STATUSES).exists():
        raise NotificationConflict('已有整張訂單取消或退款審核，請先完成該流程。')
    if outstanding_amendments(group).exists():
        raise NotificationConflict('訂單已有未結差額，請先完成補款、折讓或退款核對，再取消此組。')
    reservations = list(group.reservations.live().exclude(status__in=('cancelled', 'deleted')).order_by('pk'))
    target = next((item for item in reservations if item.pk == data['reservation_id']), None)
    if target is None:
        raise NotificationConflict('找不到可取消的有效課程組。')
    remaining = [item for item in reservations if item.pk != target.pk]
    if not remaining:
        raise NotificationConflict('訂單至少須保留一組有效課程，請改用「取消整張訂單」。')
    if target.shared_course_class_id:
        raise NotificationConflict('此組屬於跨訂單團體班，請由整班流程處理。')
    from booking.lesson_coach_fees import imported_order, recorded_lesson_fees, snapshot_has_decision
    bookings = target.bookings.live()
    managed_fees = any(snapshot_has_decision(lesson.fee_snapshot) for lesson in bookings)
    if managed_fees and recorded_lesson_fees(target, bookings, imported=imported_order(group)) is None:
        raise NotificationConflict('缺少可核對的原堂指定費或課程費，請先核對原單。')
    now = timezone.localtime()
    if (target.status == 'completed' or not bookings.exists()
            or any((lesson.date, lesson.start_time) <= (now.date(), now.time()) for lesson in bookings)):
        raise NotificationConflict('此組已開始、已完課，或缺少可確認的上課時間。')
    if any(lesson.evaluations.exclude(UNSUBMITTED_COACH_DRAFT).exists() or lesson.payroll_lines.exists() for lesson in bookings):
        raise NotificationConflict('此組已留有評量或薪資紀錄，請先由承辦核對。')

    payment = group.latest_live_payment()
    paid = bool(payment and payment.status == 'paid')
    if not paid and (group.newebpay_form_issued or (payment and payment.status != 'unpaid')
                     or group.payments.live().filter(status__in=('paid', 'refunded')).exists()):
        raise NotificationConflict('請先核對付款狀態及已發出的刷卡付款單，再取消此組。')
    target_amount = target.payment_amount
    retained_total = sum(item.payment_amount for item in remaining)
    previous_total = retained_total + target_amount
    previous_settlement = order_settlement(group, base_amount=previous_total)
    currency = previous_settlement['currency']
    original = original_receipt(group, payment, currency) if paid else 0
    if type(original) is not int or original < 0:
        raise NotificationConflict('原實收缺少可核對的紀錄，請先人工核對原付款，才能試算退款上限。')
    cash_available = available_refund(group, payment, currency, require_receipt=managed_fees) if paid else 0
    retained_native = order_settlement(group, base_amount=retained_total)['amount']
    max_native = max(0, cash_available - retained_native) if paid else 0
    default_refund = target_amount if paid else 0
    refund = data.get('refund_amount', default_refund)

    # Use the locked rate and the difference of rounded order totals, just like other amendments.
    def native_refund(amount):
        return previous_settlement['amount'] - order_settlement(group, base_amount=previous_total - amount)['amount']

    # An integer TWD limit also needs to respect the refund cap in the receipt currency.
    low, high = 0, default_refund
    while low < high:
        mid = (low + high + 1) // 2
        if native_refund(mid) <= max_native:
            low = mid
        else:
            high = mid - 1
    max_refund = low
    native_amount = native_refund(refund) if refund <= default_refund else 0
    refund_allowed = refund <= max_refund and (not refund or native_amount > 0)
    if 'refund_amount' in data and not refund_allowed:
        raise serializers.ValidationError({'refund_amount': f'請填寫可按原幣退款的金額，可退上限為 NT$ {max_refund:,}。'})
    deduction_exists = InsuranceLedgerEntry.objects.filter(
        account__client=group.client, kind=InsuranceLedgerEntry.Kind.DEDUCTION, reversal__isnull=True,
        member_record_id__in=MemberDetail.all_objects.filter(reservation=target).values('pk'),
    ).exists()
    result = {
        'kind': 'partial_cancel', 'reservation_id': target.pk, 'lesson_count': len(bookings),
        'target_amount': target_amount, 'previous_total': previous_total, 'new_total': retained_total,
        'remaining_groups': [{'id': item.pk, 'amount': item.payment_amount} for item in remaining],
        'original_received': original, 'currency': currency, 'default_refund_amount': default_refund,
        'refund_amount': refund, 'max_refund_amount': max_refund, 'native_refund_amount': native_amount,
        'refund_allowed': refund_allowed,
        'insurance_review_required': deduction_exists, 'paid': paid,
        **({'lesson_coach_fee_adjustment': True} if managed_fees else {}),
    }
    result['quote_token'] = signing.dumps({
        'actor': actor.pk, 'group': group.pk, 'state': amendment_state(group), 'quote': amendment_digest(result),
    }, salt='snowland.partial-cancellation')
    return result


@transaction.atomic
def confirm_partial_cancellation(request, group_id, data, scope):
    actor = request.user
    Client.objects.select_for_update().get(pk=request.tenant.pk)
    group = get_object_or_404(ReservationGroup.objects.live().select_for_update(),
                              pk=group_id, client=request.tenant, pk__in=scope.values('pk'))
    fingerprint = amendment_digest({'group': group.pk, 'actor': actor.pk, 'operation': 'partial_cancel',
                                    'data': {key: value for key, value in data.items() if key != 'notify_customer'}})
    existing = OrderAmendment.all_objects.select_related('revision').filter(request_key=data['request_key']).first()
    if existing:
        if existing.is_deleted or existing.revision.is_deleted or existing.request_fingerprint != fingerprint:
            raise NotificationConflict('此取消識別碼已使用，請重新開啟修改視窗。')
        return existing, True

    target = get_object_or_404(Reservation.objects.live().select_for_update(), group=group, pk=data['reservation_id'])
    bookings = list(Booking.objects.live().select_for_update().filter(reservation=target).order_by('pk'))
    lock_booking_resources(
        template_ids={row.course_template_id or target.course_template_id for row in bookings} - {None},
        coach_ids={target.preferred_coach_id} - {None},
    )
    try:
        original = signing.loads(data['quote_token'], salt='snowland.partial-cancellation', max_age=15 * 60)
    except signing.BadSignature as error:
        raise NotificationConflict('取消試算已過期或無效，請重新試算。') from error
    draft = {key: data[key] for key in ('reservation_id', 'refund_amount') if key in data}
    quote = quote_partial_cancellation(group, draft, actor)
    quote.pop('quote_token')
    if original != {'actor': actor.pk, 'group': group.pk, 'state': amendment_state(group), 'quote': amendment_digest(quote)}:
        raise NotificationConflict('課程、付款或可退金額已更新，請重新試算。')
    if not quote['refund_allowed']:
        raise NotificationConflict('預設退費超過可退上限，請調整退費金額再確認。')

    previous, current, refund = quote['previous_total'], quote['new_total'], quote['refund_amount']
    before = order_snapshot(group)
    if quote.get('lesson_coach_fee_adjustment'):
        before['lesson_coach_fee_adjustment'] = True
    settlement = amendment_settlement(group, previous, current)
    if settlement:
        settlement['balance_amount'] = -quote['native_refund_amount']
    if not group.revisions.exists():
        record_order_revision(group, actor, change_type='create', reason='首次修改前原單留底')
    now = timezone.now()
    Reservation.objects.filter(pk=target.pk).update(status='cancelled')
    target.bookings.live().update(is_scheduled=False)
    from .split_coach_substitution import remove_cancelled_reservation_from_substitution_notices

    remove_cancelled_reservation_from_substitution_notices(group, target.pk)
    retained_evidence = live_origins().filter(original_member_id=OuterRef('pk'))
    # Revisit original places kept by an earlier cancellation if this group carried their lessons.
    retained_earlier = current_origins().filter(
        booking_id__in=[lesson.pk for lesson in bookings], revision__group=group, original_member_id=OuterRef('pk'),
    )
    members = MemberDetail.objects.live().filter(
        Q(reservation=target) | Q(Exists(retained_earlier), reservation__status='cancelled'),
        ~Exists(retained_evidence), reservation__group=group,
    )
    member_ids = list(members.values_list('pk', flat=True))
    MemberDetail.objects.filter(pk__in=member_ids).update(is_active=False, archived_at=now)

    details = {**quote, 'retained_cancellation_amount': quote['target_amount'] - refund if quote['paid'] else 0,
               'approved_by': actor.get_full_name() or actor.get_username(), 'approved_by_id': actor.pk,
               'approved_at': now.isoformat()}
    revision = record_order_revision(group, actor, change_type='reduce', reason=data['reason'],
                                     previous_total=previous, adjustment_details=details)
    try:
        with transaction.atomic():
            row = OrderAmendment.objects.create(
                group=group, revision=revision, created_by=actor, reason=data['reason'],
                request_key=data['request_key'], request_fingerprint=fingerprint, previous_total=previous,
                new_total=current, difference_amount=current - previous, balance_amount=-refund,
                status='refund_account_due' if refund else 'no_difference' if quote['paid'] else 'included_in_order',
                before_snapshot=before, currency_snapshot=settlement,
                participant_changes={str(target.pk): {'retained_ids': [], 'archived_ids': member_ids, 'created_ids': []}},
            )
    except IntegrityError as error:
        raise NotificationConflict('取消識別碼已使用，請重新載入。') from error
    if not quote['paid']:
        sync_group_payment_window(group)
    else:
        from booking.loyalty import sync_order_loyalty
        sync_order_loyalty(group)
    notify_customer = data.get('notify_customer', False)
    for event in sorted(COURSE_RECIPIENT_EVENTS):
        schedule_group_notifications(group, event, allow_new_customer_email=notify_customer)
    from booking.amendment_notifications import prepare_amendment_notice
    prepare_amendment_notice(row, actor, notify_email=notify_customer)
    transaction.on_commit(lambda: clear_course_data_cache([group.client.internal_code], legacy=True), robust=True)
    return row, False
