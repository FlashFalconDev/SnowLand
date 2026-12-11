"""Plan and restore coursework released by payment expiry, independently of payment."""
import json
from collections import Counter, defaultdict
from hashlib import sha256

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException

from Client.tenant_settings import booking_capacity_recheck_enabled
from Coach.models import Coach
from .capacity import (
    PrivateCoachAvailability, Slot, booking_slot, coach_occupancy_bookings, concurrent_requests, held_coach_slots,
    lock_booking_resources,
)
from .closures import active_booking_closures, matching_booking_closure
from .course_cache import clear_course_data_cache
from .currency import settlement_summary
from .coach_assignment import clear_designation
from .loyalty import add_entry, sync_order_loyalty
from .models import Booking, MemberLoyaltyAccount, OrderLoyalty, Reservation, ReservationGroup, SharedCourseClass
from .operations import PAYMENT_WINDOW_STATUSES
from .scheduler import check_manual_assignment

EXPIRY_KEY = 'automatic_course_expiry'
AUDIT_PREFIX = '逾期取消訂單復原 '
QUOTE_SALT = 'snowland.expired-order-recovery'
BLOCKING_REFUNDS = ('refund_account_due', 'refund_due', 'settled')


class RecoveryConflict(APIException):
    status_code = 409


def payment_data(payment):
    return payment.DataJSON if isinstance(payment.DataJSON, dict) else {}


def _manual_cancellation(group):
    return (
        group.cancellation_requests.live().exclude(status='rejected').exists()
        or group.revisions.live().filter(change_type='cancel').exists()
    )


def expiry_source(group, payment):
    """Find positive expiry evidence and the exact course groups it covers."""
    if not payment or group.is_test:
        return None
    data = payment_data(payment)
    mark = data.get(EXPIRY_KEY)
    if mark is not None:
        if (isinstance(mark, dict) and isinstance(mark.get('event'), str)
                and isinstance(mark.get('previous_statuses'), dict) and mark['previous_statuses']):
            return mark
        return None
    # Legacy expiry left the scheduled flag intact. Normal manual cancellation
    # has a request/revision or clears the scheduled flags and archives learners.
    if (not payment.expires_at or payment.expires_at > timezone.now()
            or payment.updated_at < payment.expires_at or data.get('import_source')
            or payment.status not in ('expired', 'paid') or _manual_cancellation(group)):
        return None
    if payment.status == 'paid':
        receipt = data.get('settlement')
        if not isinstance(receipt, dict) or not receipt.get('confirmed_by_id'):
            return None
        try:
            confirmed = parse_datetime(receipt.get('confirmed_at') or '')
        except (TypeError, ValueError):
            return None
        if not confirmed or timezone.is_naive(confirmed) or confirmed < payment.expires_at:
            return None
    reservations = group.reservations.live().exclude(status__in=('completed', 'deleted'))
    if not reservations.exists() or reservations.exclude(status='cancelled').exists():
        return None
    ids = list(reservations.order_by('pk').values_list('pk', flat=True))
    scheduled_ids = set(Booking.objects.live().filter(
        reservation_id__in=ids, is_scheduled=True,
    ).values_list('reservation_id', flat=True))
    if scheduled_ids != set(ids):
        return None
    return {'event': f'legacy:{payment.pk}:{payment.expires_at.isoformat()}',
            'previous_statuses': {str(pk): 'manually_assigned' for pk in ids}, 'legacy': True}


def recovery_base_amount(group, source):
    return sum(amount for pk, status, amount in group.reservations.live().values_list('pk', 'status', 'payment_amount')
               if status not in ('cancelled', 'deleted') or (
                   status == 'cancelled' and str(pk) in source['previous_statuses']
               ))


def _audit_entries(group):
    return LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(ReservationGroup), object_id=str(group.pk),
        action_flag=CHANGE, change_message__startswith=AUDIT_PREFIX,
    ).order_by('-pk')


def _previous_recovery(group, payment, source):
    for audit_id, message in _audit_entries(group).values_list('pk', 'change_message'):
        entry = json.loads(message[len(AUDIT_PREFIX):])
        if payment and entry['payment_id'] == payment.pk and (not source or entry['event'] == source['event']):
            return {**entry, 'audit_id': audit_id, 'already_restored': True}
    return None


def pending_expiry_source(group, payment):
    source = expiry_source(group, payment)
    if (source and payment.status != 'refunded' and not _manual_cancellation(group)
            and group.reservations.live().filter(
                pk__in=source['previous_statuses'], status='cancelled',
            ).count() == len(source['previous_statuses'])
            and not _previous_recovery(group, payment, source)):
        return source
    return None


def recovered_courses_await_assignment(group):
    today = timezone.localdate()
    unassigned = set(group.reservations.live().exclude(status__in=('cancelled', 'deleted', 'completed')).filter(
        preferred_coach__isnull=True, bookings__is_deleted=False, bookings__date__gte=today,
    ).values_list('pk', flat=True))
    if not unassigned:
        return False
    return any(
        row['reservation_id'] in unassigned
        for message in _audit_entries(group).values_list('change_message', flat=True)
        for row in json.loads(message[len(AUDIT_PREFIX):])['courses']
    )


def _check_refunds(group):
    if (group.payments.live().filter(status='refunded').exists()
            or group.cancellation_requests.live().filter(status='refunded').exists()
            or group.amendments.live().filter(balance_amount__lt=0, status__in=BLOCKING_REFUNDS).exists()):
        raise RecoveryConflict('已有退款或差額退款流程，請先交由財務核對。')
    if _manual_cancellation(group):
        raise RecoveryConflict('已有人工取消或取消申請，請依取消與退款流程處理。')


def _redemption(group, *, lock):
    orders = OrderLoyalty.objects.live().filter(group=group)
    if lock:
        orders = orders.select_for_update()
    order = orders.first()
    result = {'points_delta': 0, 'rewards_delta': 0}
    if not order:
        return order, None, result

    amounts = Counter()
    for kind, account_id, points, rewards in order.entries.live().filter(
        kind__in=('redemption', 'release_redemption', 'recover_redemption', 'return_redemption'),
    ).values_list('kind', 'account_id', 'points_delta', 'rewards_delta'):
        if account_id != order.account_id or points or kind == 'return_redemption':
            raise RecoveryConflict('紅利流水與原抵用紀錄不符，請交由財務核對。')
        amounts[kind] += rewards
    if (amounts['redemption'] != -order.rewards_spent
            or amounts['release_redemption'] + amounts['recover_redemption'] != order.rewards_restored
            or order.rewards_restored not in (0, order.rewards_spent)):
        raise RecoveryConflict('找不到可安全對沖的逾期紅利退回流水，請交由財務核對。')
    if not order.rewards_restored:
        return order, None, result
    accounts = MemberLoyaltyAccount.objects
    account = (accounts.select_for_update() if lock else accounts).get(pk=order.account_id)
    if account.client_id != group.client_id or account.user_id != group.user_id:
        raise RecoveryConflict('紅利帳戶與原訂購會員不符，請交由財務核對。')
    if account.reward_balance < order.rewards_restored:
        raise RecoveryConflict('會員可用紅利不足以對沖逾期退回的紅利，課程維持取消。')
    return order, account, {**result, 'rewards_delta': -order.rewards_restored}


def _capacity_plan(group, reservations, lessons, classes):
    private = defaultdict(lambda: defaultdict(set))
    shared_count = Counter()
    for reservation in reservations:
        shared_id = reservation.shared_course_class_id
        if shared_id:
            shared_count[shared_id] += reservation.number_of_people
            continue
        for lesson in lessons[reservation.pk]:
            slot = booking_slot(lesson)
            if not slot or slot.template.shared_class_enabled or slot.template.course_type.category.client_id != group.client_id:
                raise RecoveryConflict('有堂次缺少可核對名額的私人課程模板，請先核對原課程設定。')
            private[(slot.template, slot.date, slot.start_time, slot.end_time)][slot.resort_id].add(reservation.pk)

    now = timezone.localtime()
    if (any((day, start) > (now.date(), now.time()) for _, day, start, _ in private)
            and not booking_capacity_recheck_enabled(group.client)):
        raise RecoveryConflict('租戶未啟用私人課程名額重驗，請先由總部確認名額設定。')

    rows = []
    additions = {}
    for (template, day, start, end), partitions in private.items():
        for resort_id, ids in partitions.items():
            additional = ids | partitions.get(None, set())
            if resort_id is None:
                additional = set().union(*partitions.values())
            additions[Slot(template, day, start, end, resort_id)] = len(additional)
    # Overlapping or cross-template lessons of this order need coaches at the same time.
    needed = concurrent_requests(additions)
    for slot, added in additions.items():
        template, day, start, end, resort_id = slot.template, slot.date, slot.start_time, slot.end_time, slot.resort_id
        availability = PrivateCoachAvailability(template, [day], resort_id)
        free = availability.free(day, start, end)
        # The slot is bounded by free qualified coaches, not by max_capacity.
        capacity = len(availability.pool) if availability.pool is not None else added
        occupied = capacity - free if availability.pool is not None else 0
        if free < needed[slot]:
            raise RecoveryConflict(f'{day} {start:%H:%M}–{end:%H:%M} 私人課程沒有足夠可用教練（含有效暫留）。')
        rows.append({'kind': 'private', 'label': template.name, 'date': day.isoformat(),
                     'start_time': start.isoformat(), 'end_time': end.isoformat(), 'resort_id': resort_id,
                     'occupied': occupied, 'added': added, 'limit': capacity})

    for pk, students in shared_count.items():
        shared = classes[pk]
        if shared.status == 'cancelled' or shared.client_id != group.client_id:
            raise RecoveryConflict('原團體班已取消或歸屬不符，請由總部核對。')
        occupied = shared.registered_students
        if occupied + students > shared.max_capacity:
            raise RecoveryConflict(f'{shared.date} {shared.start_time:%H:%M} 團體班名額不足。')
        rows.append({'kind': 'shared', 'label': shared.template.name, 'date': shared.date.isoformat(),
                     'start_time': shared.start_time.isoformat(), 'end_time': shared.end_time.isoformat(),
                     'occupied': occupied, 'added': students, 'limit': shared.max_capacity,
                     'class_id': pk, 'before_status': shared.status,
                     'after_status': 'ready' if occupied + students >= shared.minimum_students else 'collecting'})
    return rows


def _lesson_plan(group, reservations, lessons, classes, source):
    cohort_coaches = defaultdict(set)
    for class_id, coach_id in Reservation.objects.live().filter(
        shared_course_class_id__in=classes,
    ).exclude(status__in=('cancelled', 'deleted')).values_list('shared_course_class_id', 'preferred_coach_id'):
        cohort_coaches[class_id].add(coach_id)

    dates = {lesson.date for rows in lessons.values() for lesson in rows}
    coach_ids = {row.preferred_coach_id for row in reservations} - {None}
    coaches = Coach.objects.in_bulk(coach_ids)
    busy = defaultdict(list)
    for coach_id, rid, class_id, day, start, end in coach_occupancy_bookings(coach_ids).filter(date__in=dates).values_list(
        'reservation__preferred_coach_id', 'reservation_id', 'reservation__shared_course_class_id',
        'date', 'start_time', 'end_time',
    ):
        busy[coach_id].append((rid, class_id, (day, start, end)))
    for coach_id, slot in held_coach_slots(client_id=group.client_id, dates=dates):
        busy[coach_id].append((None, None, slot))

    now = timezone.localtime()
    future_dates = {day for day in dates if day >= now.date()}
    closures = active_booking_closures(group.client, min(future_dates), max(future_dates)) if future_dates else ()
    result = []
    for reservation in reservations:
        rows = lessons[reservation.pk]
        class_id = reservation.shared_course_class_id
        shared = classes.get(class_id)
        slots = [(row.date, row.start_time, row.end_time) for row in rows]
        if not slots or any(start >= end for _, start, end in slots):
            raise RecoveryConflict('有課程缺少有效堂次或時段，請先核對原訂單。')
        if shared and (slots != [(shared.date, shared.start_time, shared.end_time)]
                       or reservation.resort_id != shared.resort_id or group.campus_id != shared.campus_id
                       or (rows[0].course_template_id or reservation.course_template_id) != shared.template_id):
            raise RecoveryConflict('訂單堂次與原團體班設定不一致，請先核對班級。')

        for lesson, (day, start, end) in zip(rows, slots):
            if (day, start) > (now.date(), now.time()) and matching_booking_closure(
                closures, day=day, resort_id=reservation.resort_id,
                template_id=lesson.course_template_id or reservation.course_template_id, start_time=start, end_time=end,
            ):
                raise RecoveryConflict(f'{day} {start:%H:%M} 時段目前暫停預約，請先核對雪場設定。')

        coach = coaches.get(reservation.preferred_coach_id)
        reasons = []
        if coach:
            # A class can share one identical lesson with its existing students.
            # Other classes, private lessons and temporary holds still conflict.
            other_slots = [(rid, slot) for rid, other, slot in busy[coach.pk]
                           if not (class_id and other == class_id and slot in slots)]
            candidates = check_manual_assignment(
                reservation, rows, [coach], {coach.pk: other_slots}, slots=slots,
            )
            reasons = list(candidates[0].reason_codes)
            if class_id and cohort_coaches[class_id] - {coach.pk}:
                reasons.append('shared_coach_changed')
        else:
            reasons.append('no_original_coach')
        kept = bool(coach and not reasons)
        if kept:
            busy[coach.pk].extend((reservation.pk, class_id, slot) for slot in slots)
        if class_id:
            cohort_coaches[class_id].add(coach.pk if kept else None)

        old_status = source['previous_statuses'][str(reservation.pk)]
        status = old_status if kept else 'manual_assignment_needed'
        result.append({
            'reservation_id': reservation.pk, 'before_status': reservation.status, 'after_status': status,
            'original_coach_id': reservation.preferred_coach_id,
            'original_coach_name': coach.name if coach and coach.client_id == group.client_id else None,
            'original_is_preferred_coach': reservation.is_preferred_coach,
            'original_scheduling_locked': reservation.scheduling_locked,
            'original_unpublished_until': reservation.assignment_unpublished_until.isoformat()
            if reservation.assignment_unpublished_until else None,
            'coach_id': coach.pk if kept else None,
            'coach_retained': kept, 'reason_codes': reasons, 'shared_class_id': class_id,
            'lessons': [{'id': row.pk, 'date': day.isoformat(), 'start_time': start.isoformat(), 'end_time': end.isoformat(),
                         'started': (day, start) <= (now.date(), now.time()),
                         'was_scheduled': row.is_scheduled, 'is_scheduled': kept}
                        for row, (day, start, end) in zip(rows, slots)],
        })
    return result


def _plan(group, *, lock=False):
    payments = group.payments.live().order_by('-created_at', '-pk')
    payment = (payments.select_for_update() if lock else payments).first()
    _check_refunds(group)
    source = expiry_source(group, payment)
    previous = _previous_recovery(group, payment, source)
    if previous:
        return previous, None, None
    if not source:
        raise RecoveryConflict('找不到符合條件的自動逾期取消紀錄。')
    ids = source['previous_statuses']
    reservations = list(group.reservations.live().filter(pk__in=ids).order_by('pk').select_related('group', 'resort'))
    if (len(reservations) != len(ids) or any(row.status != 'cancelled' for row in reservations)
            or any(status not in PAYMENT_WINDOW_STATUSES for status in ids.values())):
        raise RecoveryConflict('原逾期取消的課程已變更或封存，請先核對歷程。')

    lesson_rows = Booking.objects.live().filter(reservation_id__in=ids).order_by('pk')
    class_rows = SharedCourseClass.objects.live().filter(
        pk__in={row.shared_course_class_id for row in reservations} - {None},
    ).order_by('pk')
    if lock:
        class_rows = class_rows.select_for_update()
    classes = {row.pk: row for row in class_rows}

    if lock:
        lock_booking_resources(
            template_ids={lesson_id or res_id for lesson_id, res_id in lesson_rows.values_list(
                'course_template_id', 'reservation__course_template_id',
            )} - {None},
            coach_ids={row.preferred_coach_id for row in reservations} - {None},
        )
    # Read capacity and coach settings after acquiring their shared writer locks.
    lessons = defaultdict(list)
    for lesson in lesson_rows.select_related(
        'course_template__course_type__category', 'reservation__course_template__course_type__category',
    ):
        lessons[lesson.reservation_id].append(lesson)
    course_plan = _lesson_plan(group, reservations, lessons, classes, source)
    capacity = _capacity_plan(group, reservations, lessons, classes)
    loyalty_order, account, redemption = _redemption(group, lock=lock)
    receipt = payment_data(payment).get('settlement')
    receipt_base = receipt.get('base_amount') if isinstance(receipt, dict) and receipt.get('confirmed_at') else None
    receipt_base = receipt_base if type(receipt_base) is int and receipt_base > 0 else None
    plan = {
        'event': source['event'], 'legacy': bool(source.get('legacy')), 'payment_id': payment.pk,
        'payment_status': payment.status, 'payment_updated_at': payment.updated_at.isoformat(),
        'receipt_base': receipt_base,
        'payable': settlement_summary(group, base_amount=recovery_base_amount(group, source)),
        'courses': course_plan, 'capacity': capacity, 'redemption': redemption,
    }
    return plan, classes, (loyalty_order, account)


def _quote(group, actor, plan):
    encoded = json.dumps(plan, sort_keys=True, ensure_ascii=True).encode('utf-8')
    return {'group': group.pk, 'actor': actor.pk, 'digest': sha256(encoded).hexdigest()}


def preview_recovery(group, actor):
    plan, _, _ = _plan(group)
    if not plan.get('already_restored'):
        plan['quote_token'] = signing.dumps(_quote(group, actor, plan), salt=QUOTE_SALT)
    return plan


def _loyalty_state(order):
    return {key: getattr(order, key) for key in (
        'paid_base', 'points_earned', 'rewards_earned', 'rewards_restored', 'referral_earned',
    )}


def restore_order(group, actor, quote_token, *, legacy_verified=False):
    """Caller holds the tenant and order locks and owns the transaction."""
    plan, classes, loyalty = _plan(group, lock=True)
    if plan.get('already_restored'):
        return plan
    if plan['payment_status'] != 'paid':
        raise RecoveryConflict('請先核對原付款並標記已付款，再重新預覽。')
    if plan['legacy'] and not legacy_verified:
        raise RecoveryConflict('請先核對舊單的逾期取消、入帳與退款紀錄。')
    try:
        original = signing.loads(quote_token, salt=QUOTE_SALT, max_age=15 * 60)
    except signing.BadSignature as error:
        raise RecoveryConflict('復原預覽已過期或無效，請重新預覽。') from error
    if original != _quote(group, actor, plan):
        raise RecoveryConflict('付款、排課、名額或紅利已變動，請重新預覽。')

    for row in plan['courses']:
        changes = {'status': row['after_status'], 'assignment_unpublished_until': None}
        Booking.objects.live().filter(pk__in=[lesson['id'] for lesson in row['lessons']]).update(
            is_scheduled=row['coach_retained'],
        )
        if row['coach_retained']:
            group.reservations.live().filter(pk=row['reservation_id']).update(**changes)
        else:
            clear_designation(group.reservations.live().get(pk=row['reservation_id']),
                              scheduling_locked=False, **changes)
    for shared in classes.values():
        shared.refresh_readiness()

    loyalty_order, account = loyalty
    if loyalty_order:
        before_loyalty = _loyalty_state(loyalty_order)
        last_entry_id = loyalty_order.entries.live().order_by('-pk').values_list('pk', flat=True).first() or 0
    rewards_delta = plan['redemption']['rewards_delta']
    if rewards_delta:
        add_entry(loyalty_order, account, 'recover_redemption', rewards=rewards_delta)
        if account.reward_balance < 0:
            raise RecoveryConflict('紅利帳本餘額無法安全對沖，課程維持取消。')
        loyalty_order.rewards_restored = 0
        loyalty_order.save(update_fields=['rewards_restored'])
    if loyalty_order and plan['receipt_base'] is not None:
        sync_order_loyalty(group, confirmed_base=plan['receipt_base'])
    audit_plan = {**plan}
    if plan['legacy']:
        audit_plan['legacy_verified'] = legacy_verified
    if loyalty_order:
        loyalty_order.refresh_from_db()
        audit_plan['loyalty'] = {
            'order_id': loyalty_order.pk, 'before': before_loyalty, 'after': _loyalty_state(loyalty_order),
            'entry_ids': list(loyalty_order.entries.live().filter(pk__gt=last_entry_id).order_by('pk').values_list('pk', flat=True)),
        }
    audit = LogEntry.objects.create(
        user=actor, content_type=ContentType.objects.get_for_model(ReservationGroup), object_id=str(group.pk),
        object_repr=group.order_number, action_flag=CHANGE,
        change_message=AUDIT_PREFIX + json.dumps(audit_plan, ensure_ascii=False),
    )
    transaction.on_commit(lambda: clear_course_data_cache([group.client.internal_code], legacy=True), robust=True)
    return {**plan, 'audit_id': audit.pk}
