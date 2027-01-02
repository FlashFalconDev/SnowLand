from datetime import datetime, time, timedelta, timezone as datetime_timezone
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from django.shortcuts import get_object_or_404

from Client.models import Client
from Client.tenant_settings import lesson_completion_first_lesson_date
from Resorts.models import Campus, OperatingPolicy, PaymentAccount, Resorts

from .course_timing import course_timezone, lesson_ends_at, lesson_starts_at
from .lesson_completion import LESSON_COMPLETION_KEY, lesson_completion_evidence, required_completion_evidence
from .models import (
    Booking, CancellationRequest, CourseEvaluation, NotificationDelivery, OrderAmendment, OrderLoyalty, OrderRevision, Payment,
    Reservation, ReservationGroup, SharedCourseClass,
)
from .schedule_publication import visible_assignments
from .split_history import legacy_completion_slots


UNREJECTED_TRANSFER_REPORT = Q(
    status__in=('pending', 'unpaid'), payment_method='TT', bank_account__regex=r'^[0-9]{5}$',
    DataJSON__transfer_report_rejected_at__isnull=True,
)
PAYMENT_RECONCILIATION = (
    Q(status__in=('paid', 'pending', 'refunded'))
    | Q(bank_posted_date__isnull=False)
    | Q(DataJSON__settlement__confirmed_at__isnull=False)
    | Q(DataJSON__gateway_response__Status='SUCCESS')
    | (Q(status='unpaid') & UNREJECTED_TRANSFER_REPORT)
)
PAYMENT_WINDOW_STATUSES = ('auto_assigned', 'manually_assigned', 'form_filled')
COURSE_COMPLETION_STATUSES = ('auto_assigned', 'manually_assigned', 'form_filled')


class CourseCompletionError(ValueError):
    pass


def transfer_report_rejection_data(payment, actor):
    return {
        **(payment.DataJSON if isinstance(payment.DataJSON, dict) else {}),
        'transfer_report_rejected_at': timezone.now().isoformat(),
        'transfer_report_rejected_by_id': actor.pk,
    }


def coach_course_reservations(tenant, actor):
    return Reservation.objects.live().filter(
        visible_assignments(),
        group__client=tenant, preferred_coach__client=tenant, preferred_coach__user=actor,
    )


def _course_completion_requirements(reservation, bookings, paid):
    if reservation.status in ('cancelled', 'deleted'):
        return '此課程已取消，無法確認完課'
    if reservation.status not in COURSE_COMPLETION_STATUSES:
        return '請先完成排課與教練確認'
    if not paid:
        return '付款尚未確認，不能標記完課'
    if not reservation.preferred_coach_id or not bookings or any(not booking.is_scheduled for booking in bookings):
        return '請先排定教練及所有課程時段'
    return ''


def course_completion_available_at(reservation, bookings, paid, course_zone):
    if _course_completion_requirements(reservation, bookings, paid):
        return None
    return max(lesson_ends_at(booking, course_zone) for booking in bookings)


def course_completion_block_reason(reservation, bookings, paid, now, course_zone):
    reason = _course_completion_requirements(reservation, bookings, paid)
    if reason:
        return reason
    if any(lesson_ends_at(booking, course_zone) > now for booking in bookings):
        return '還有課程尚未結束，不能標記完課'
    return ''


def evaluation_start_block_reason(booking, now, course_zone):
    if lesson_starts_at(booking, course_zone) > now:
        return '課程尚未開始，還不能填寫評量'
    return ''


def evaluation_end_block_reason(bookings, now, course_zone):
    if any(lesson_ends_at(booking, course_zone) > now for booking in bookings):
        return '還有課程尚未結束，不能送出評量或加入課程附件'
    return ''


def evaluation_draft_block_reason(reservation, booking, paid, now, course_zone):
    if reservation.status in ('cancelled', 'deleted'):
        return '此課程已取消，無法填寫評量'
    if reservation.status != 'completed':
        if reservation.status not in COURSE_COMPLETION_STATUSES:
            return '請先完成排課與教練確認'
        if not paid:
            return '付款尚未確認，不能填寫評量'
        if not reservation.preferred_coach_id or not booking.is_scheduled:
            return '請先排定這堂課的教練與時段'
    return evaluation_start_block_reason(booking, now, course_zone)


def sync_pending_assessment_coach(reservation):
    """Keep existing assessments with the current assignment under the order lock."""
    if reservation.status == 'completed' or not reservation.preferred_coach_id:
        return
    CourseEvaluation.objects.filter(
        booking_id__in=reservation.bookings.live().values('pk'),
    ).exclude(coach_id=reservation.preferred_coach_id).update(coach_id=reservation.preferred_coach_id)


def reset_rescheduled_assessment(booking, previous_slot):
    """Reopen the assessment when a lesson moves to a slot that has yet to end."""
    if previous_slot == (booking.date, booking.start_time, booking.end_time):
        return
    if lesson_ends_at(booking, course_timezone(booking.reservation)) > timezone.now():
        CourseEvaluation.objects.filter(booking=booking, completed_at__isnull=False).update(completed_at=None)


@transaction.atomic
def confirm_course_completion(group_id, reservation_id, *, tenant, actor, as_coach=False):
    if tenant.internal_code == 'snowland':
        Client.objects.select_for_update().get(pk=tenant.pk)
    group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=group_id, client=tenant)
    reservations = coach_course_reservations(tenant, actor) if as_coach else Reservation.objects.live()
    reservation = reservations.select_for_update().filter(group=group, pk=reservation_id).first()
    if reservation is None:
        return None
    if reservation.status == 'completed':
        return '此課程已確認完成'

    bookings = list(reservation.bookings.live().select_for_update().order_by('date', 'start_time', 'pk'))
    paid = group.payments.live().filter(status='paid').exists()
    reason = course_completion_block_reason(
        reservation, bookings, paid, timezone.now(), course_timezone(reservation),
    )
    if reason:
        raise CourseCompletionError(reason)
    cutoff = lesson_completion_first_lesson_date(tenant)
    legacy_slots = legacy_completion_slots((group.pk,), cutoff).get(group.pk, ())
    required = required_completion_evidence(bookings, cutoff, legacy_slots)
    completion_records, incomplete = [], []
    for booking in bookings:
        if booking.pk not in required:
            continue
        missing, evidence = lesson_completion_evidence(booking)
        if missing:
            incomplete.append(f'{booking.date} {booking.start_time:%H:%M} 缺少{"、".join(missing)}')
        completion_records.append(evidence)
    if incomplete:
        raise CourseCompletionError('；'.join(incomplete))

    sync_pending_assessment_coach(reservation)
    reservation.status = 'completed'
    reservation.save(update_fields=['status'])
    from .lesson_member_origins import members_for_booking
    for booking in bookings:
        for member in members_for_booking(booking):
            CourseEvaluation.objects.get_or_create(
                booking=booking, member=member, defaults={'coach': reservation.preferred_coach},
            )
    record_order_revision(
        group, user=actor, reason='教練確認課程完成' if as_coach else '後台確認課程完成',
        completed_reservation_id=reservation.pk,
        completed_lessons=completion_records or None,
    )
    from .loyalty import sync_order_loyalty
    sync_order_loyalty(group)
    return '課程已完成，評量與薪資時數已可處理'


FOREIGN_CORRECTION_BLOCK = '外幣訂單目前不支援更正實際授課雪場（收款帳戶與外幣金額依訂單付款快照固定），請改由行政人員處理'


UNSETTLED_CORRECTION_BLOCK = '請先收完款再更正：此訂單尚未付清，或還有待收款／待退款（含改單差額待補、待退）'


def completed_resort_block_reason(group):
    """Why this order cannot be corrected ('' when it can): TWD orders only, fully paid, nothing left to collect or refund."""
    from .currency import foreign_currency
    if foreign_currency((group.currency_snapshot or {}).get('currency')):
        return FOREIGN_CORRECTION_BLOCK
    payment = group.latest_live_payment()
    if (payment is None or payment.status != 'paid' or outstanding_amendments(group).exists()
            or group.cancellation_requests.filter(status__in=('requested', 'approved')).exists()):
        return UNSETTLED_CORRECTION_BLOCK
    return ''


def completed_resort_options(group, reservation, accessible_campus_ids=None):
    """Resorts a completed lesson can be corrected to (same tenant).

    The operator must manage the order's original campus *and* every campus the target resort belongs to
    (``accessible_campus_ids``); otherwise nothing is offered, so campus names of others never leak.
    Only the actual resort is recorded; the order's campus, price and payment never move.
    """
    accessible = set(accessible_campus_ids or ())
    if not group.campus_id or group.campus_id not in accessible:
        return Resorts.objects.none()
    outside = Campus.objects.filter(client_id=group.client_id).exclude(pk__in=accessible).values('pk')
    return Resorts.objects.filter(
        client_id=group.client_id, campuses__in=accessible,
    ).exclude(
        pk__in=Resorts.objects.filter(campuses__in=outside).values('pk'),
    ).exclude(pk=reservation.resort_id).order_by('display_order', 'id').distinct()


@transaction.atomic
def correct_completed_resort(group_id, reservation_id, resort_id, *, tenant, actor, reason, accessible_campus_ids=None):
    """Fix the resort a finished lesson group was really taught at.

    Only ``Reservation.resort`` changes (cross-campus allowed for operators who manage both campuses).
    The order's campus, payable, payments, bonuses, payroll, lessons, coach and template stay as they were;
    the correction is recorded as an order revision with no amount difference.

    Lock order matches the normal order amendment (tenant, group, reservations, then resort rows),
    and resort rows are taken by ascending pk, so a correction racing an amendment of the same order, or two
    orders swapping resorts, queue up instead of deadlocking. No retry is needed or added.
    """
    from Client.models import Client
    Client.objects.select_for_update().get(pk=tenant.pk)
    group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=group_id, client=tenant)
    reservations = {row.pk: row for row in group.reservations.live().select_for_update().order_by('pk')}
    reservation = reservations.get(int(reservation_id)) if str(reservation_id).isdigit() else None
    if reservation is None:
        return None
    lock_ids = sorted({value for value in (reservation.resort_id, int(resort_id) if str(resort_id).isdigit() else None) if value})
    if lock_ids:
        list(Resorts.objects.select_for_update().filter(pk__in=lock_ids).order_by('pk').values_list('pk', flat=True))
    if reservation.status != 'completed':
        raise CourseCompletionError('只有已確認完課的課程組可以更正實際雪場；未完課請用「修改排課」或改單')
    if reservation.shared_course_class_id:
        raise CourseCompletionError('跨訂單團體班請使用整班調整，不能在單一訂單更正雪場')
    blocked = completed_resort_block_reason(group)
    if blocked:
        raise CourseCompletionError(blocked)
    reason = str(reason or '').strip()
    if not reason:
        raise CourseCompletionError('請填寫更正原因')
    if len(reason) > 200:
        raise CourseCompletionError('更正原因請在200字以內')
    resort = completed_resort_options(group, reservation, accessible_campus_ids).filter(pk=resort_id).first() if str(resort_id).isdigit() else None
    if resort is None:
        raise CourseCompletionError('請選擇您有權限的校區內、且與目前不同的雪場')

    previous = reservation.resort
    update_fields = ['resort']
    if not reservation.billing_resort_fixed:
        # First correction: revenue stays booked under the resort the order was sold for (none if it had none).
        reservation.billing_resort = previous
        reservation.billing_resort_fixed = True
        update_fields += ['billing_resort', 'billing_resort_fixed']
    reservation.resort = resort
    # Prices and the completion state stay as they are, so skip the fee recalculation.
    reservation.save(update_fields=update_fields, recalculate_fees=False)
    previous_name = previous.display_name if previous else '未填雪場'
    record_order_revision(
        group, user=actor, reason=f'更正實際授課雪場：{previous_name} → {resort.display_name}（{reason}）',
        previous_total=_live_order_total(group),
        import_metadata={'resort_correction': {
            'reservation_id': reservation.pk,
            'from_resort_id': previous.pk if previous else None, 'from_resort_name': previous_name,
            'to_resort_id': resort.pk, 'to_resort_name': resort.display_name, 'reason': reason,
            'billing_resort_id': reservation.billing_resort_id,
        }},
    )
    return resort, f'已將實際授課雪場更正為 {resort.display_name}；完課、付款與金額維持原樣'


def _live_order_total(group):
    return sum(
        value for value in group.reservations.live().exclude(status__in=('deleted', 'cancelled'))
        .values_list('payment_amount', flat=True)
    )


def prefetch_order_activity(groups):
    """Populate the reverse caches used when calculating completed-order revenue."""
    reservations = Reservation.objects.live().prefetch_related(
        Prefetch('bookings', queryset=Booking.objects.live()),
    )
    return groups.prefetch_related(
        Prefetch('reservations', queryset=reservations),
        Prefetch('payments', queryset=Payment.objects.live()),
    )


def validate_class_group_url(value):
    if not isinstance(value, str):
        raise ValueError('請貼上完整的 HTTPS 群組連結')
    value = value.strip()
    if not value:
        return ''
    try:
        URLValidator(schemes=['https'])(value)
        parts = urlsplit(value)
        if len(value) > 500 or parts.username or parts.password:
            raise ValidationError('invalid')
    except (ValidationError, ValueError):
        raise ValueError('請貼上500字以內的完整 HTTPS 群組連結，不可包含帳號密碼')
    return value


def get_operating_policy(group):
    if group.campus_id:
        policy = OperatingPolicy.objects.filter(client=group.client, campus_id=group.campus_id).first()
        if policy:
            return policy
    return OperatingPolicy.objects.filter(client=group.client, campus__isnull=True).first() or OperatingPolicy.objects.create(client=group.client)


def account_resort_ids(reservations, destinations=None, *, skip_closed=False):
    """Resorts that decide the payment account.

    Uncorrected orders (``billing_resort_fixed`` False) behave exactly as before the correction feature:
    their current resort counts, ``destinations`` (reservation pk -> resort an amendment is moving it to)
    applies, and cancelled groups count unless the caller asks ``skip_closed`` (the amendment path does).
    Only corrected orders use the billing resort, never the corrected actual one.
    """
    destinations = destinations or {}
    ids = []
    for row in reservations:
        if skip_closed and row.status in ('cancelled', 'deleted'):
            continue
        if row.billing_resort_fixed:
            key = row.billing_resort_id
        elif row.resort_id:
            key = destinations.get(row.pk, row.resort_id)
        else:
            key = None
        if key:
            ids.append(key)
    return ids


def resolve_payment_account(group, *, currency=None, lock=False, resort_ids=None):
    currency = currency or (group.currency_snapshot or {}).get('currency', 'TWD')
    if resort_ids is None:
        resort_ids = account_resort_ids(group.reservations.live())
    candidates = PaymentAccount.objects.filter(client=group.client, is_active=True, currency=currency)
    if lock:
        candidates = candidates.select_for_update()
    pools = (
        (candidates.filter(campuses=group.campus), candidates.filter(campuses__isnull=True))
        if group.campus_id else (candidates,)
    )
    for pool in pools:
        if resort_ids:
            resort_match = pool.filter(resorts__id__in=resort_ids).distinct().order_by('-is_default', 'display_order', 'id').first()
            if resort_match:
                return resort_match
        general = pool.filter(resorts__isnull=True).distinct().order_by('-is_default', 'display_order', 'id').first()
        if general:
            return general
    return None


def payment_expiration_for(group):
    return timezone.now() + timedelta(days=get_operating_policy(group).unpaid_hold_days)


def _has_order_created_history(group):
    return NotificationDelivery.all_objects.filter(group=group, template__event='order_created').exists()


def _track_waiting_checkout(group, payment, active):
    # Adopt a legacy checkout only with its original waiting history and payment.
    if group.is_test or group.arrangement_tracked or group.first_arranged_at or _has_order_created_history(group):
        return
    past_payments = Payment.all_objects.filter(reservation_group=group)
    if payment is not None:
        past_payments = past_payments.exclude(pk=payment.pk)
    if past_payments.exists():
        return
    if NotificationDelivery.all_objects.filter(
        group=group, template__event='manual', template__channel='email', status__in=('sending', 'sent'),
    ).exclude(payload__has_key='in_app_mirror_of').exists():
        return
    waiting_statuses = {'created', 'manual_assignment_needed', 'auto_assignment_failed', 'pending_coach_confirmation'}
    arranged_statuses = {*PAYMENT_WINDOW_STATUSES, 'completed'}
    revisions = (OrderRevision.all_objects.filter(group=group).order_by('version')
                 .values_list('version', 'change_type', 'snapshot').iterator())
    waiting_ids = set()
    for expected_version, (version, change_type, snapshot) in enumerate(revisions, start=1):
        reservations = snapshot.get('reservations') if isinstance(snapshot, dict) else None
        if (version != expected_version or not isinstance(reservations, list)
                or any(not isinstance(item, dict) or not item.get('id') or not item.get('status')
                       for item in reservations)):
            return
        if version == 1:
            if change_type != 'create':
                return
            waiting_ids = {item['id'] for item in reservations if item['status'] in waiting_statuses}
            if not waiting_ids:
                return
        elif any(item['id'] in waiting_ids and item['status'] in arranged_statuses for item in reservations):
            return
    if waiting_ids and active.filter(pk__in=waiting_ids, requires_support_confirmation=True).exists():
        group.arrangement_tracked = True
        group.save(update_fields=['arrangement_tracked'])


@transaction.atomic
def sync_group_payment_window(group):
    """Start once when scheduling is confirmed; never restart a running deadline.

    Callers changing scheduling acquire the tenant lock before course locks.
    Reported/received money and expired historical orders are never reopened.
    """
    from Client.models import Client
    from .models import Payment
    Client.objects.select_for_update().get(pk=group.client_id)
    group = ReservationGroup.objects.live().select_for_update().get(pk=group.pk)
    payment = group.payments.live().select_for_update().order_by('-created_at', '-pk').first()
    if payment and payment.status != 'unpaid':
        return payment
    if group.payments.live().filter(status__in=['paid', 'pending', 'refunded', 'expired']).exists():
        return payment
    active = group.reservations.live().exclude(status__in=['cancelled', 'deleted'])
    blocked = active.exclude(status__in=(*PAYMENT_WINDOW_STATUSES, 'completed')).exists()
    blocked = blocked or active.filter(shared_course_class__status='collecting').exists()
    if not active.exists() or blocked:
        if payment and payment.expires_at is not None:
            payment.expires_at = None
            payment.save(update_fields=['expires_at'])
        return payment
    if payment is None:
        support_arranged = active.filter(requires_support_confirmation=True).exists()
        if support_arranged:
            _track_waiting_checkout(group, None, active)
        payment = Payment.objects.create(reservation_group=group, user=group.user,
            status='unpaid', payment_method='TT', payment_account=resolve_payment_account(group),
            expires_at=payment_expiration_for(group), DataJSON={'contact': group.booking_contact})
        if support_arranged:
            schedule_group_notifications(group, 'order_created')
        return payment
    if payment.expires_at is None:
        payment.expires_at = payment_expiration_for(group)
        payment.save(update_fields=['expires_at'])
        if active.filter(requires_support_confirmation=True).exists():
            # This is the same transition that starts the payment deadline.
            _track_waiting_checkout(group, payment, active)
            schedule_group_notifications(group, 'order_created')
    return payment


def order_snapshot(group):
    return {
        'order_number': group.order_number,
        'campus_id': group.campus_id,
        'name': group.name,
        'marketing_source': group.marketing_source,
        'reservations': [
            {
                'id': reservation.id,
                'resort_id': reservation.resort_id,
                'resort_name': reservation.resort.display_name if reservation.resort else '',
                'course_type_id': reservation.course_type_id,
                'course_type_name': reservation.course_type.name if reservation.course_type else '',
                'course_template_id': reservation.course_template_id,
                'course_template_name': reservation.course_template.name if reservation.course_template else '',
                'coach_id': reservation.preferred_coach_id,
                'coach_name': reservation.preferred_coach.name if reservation.preferred_coach else '',
                'people': reservation.number_of_people,
                'course_fee': reservation.course_fee,
                'coach_fee': reservation.coach_fee,
                'addon_fee': reservation.addon_fee,
                'language_fee': reservation.language_fee,
                'equipment_fee': reservation.equipment_rental_fee,
                'discount': reservation.discount_amount,
                'payable': reservation.payment_amount,
                'status': reservation.status,
                'bookings': [
                    {
                        'id': booking.id,
                        'course_template_id': booking.course_template_id,
                        'date': str(booking.date),
                        'start_time': booking.start_time.strftime('%H:%M'),
                        'end_time': booking.end_time.strftime('%H:%M'),
                        'course_name': booking.course_name,
                        'fee_snapshot': booking.fee_snapshot,
                    }
                    for booking in reservation.bookings.live().all().order_by('date', 'start_time')
                ],
            }
            for reservation in group.reservations.live().select_related(
                'resort', 'course_type', 'course_template', 'preferred_coach',
            ).prefetch_related('bookings')
        ],
    }


def record_order_revision(
    group, user=None, change_type='modify', reason='', previous_total=None, *, test_override_reasons=(),
    import_metadata=None, adjustment_details=None, displaced_reservation_ids=(), completed_reservation_id=None,
    coach_substitution=None,
    completed_lessons=None,
):
    if group.is_deleted:
        raise ValueError('封存訂單不能新增版本')
    snapshot = order_snapshot(group)
    if import_metadata:
        snapshot.update(import_metadata)
    if displaced_reservation_ids:
        snapshot['displaced_reservation_ids'] = sorted(displaced_reservation_ids)
    if adjustment_details:
        snapshot['adjustment_details'] = adjustment_details
    if coach_substitution:
        snapshot['coach_substitution'] = {
            **coach_substitution, 'actor_id': user.pk, 'recorded_at': timezone.now().isoformat(),
        }
    if completed_reservation_id is not None:
        snapshot['completed_reservation_id'] = completed_reservation_id
    if completed_lessons is not None:
        snapshot[LESSON_COMPLETION_KEY] = completed_lessons
    current_total = sum(item['payable'] for item in snapshot['reservations'] if item.get('status') not in {'deleted', 'cancelled'})
    if change_type in ('mark_test', 'unmark_test'):
        snapshot['is_test'] = group.is_test
        snapshot['test_actor_name'] = user.get_username()
        if test_override_reasons:
            snapshot['test_override_reasons'] = test_override_reasons
        previous_total = current_total
    latest = group.revisions.order_by('-version').first()
    last_version = OrderRevision.all_objects.filter(group=group).order_by('-version').values_list('version', flat=True).first()
    version = (last_version or 0) + 1
    if previous_total is None and latest:
        previous_total = sum(item.get('payable', 0) for item in latest.snapshot.get('reservations', []) if item.get('status') not in {'deleted', 'cancelled'})
    difference = current_total - int(current_total if previous_total is None else previous_total)
    return OrderRevision.objects.create(
        group=group,
        version=version,
        change_type=change_type,
        snapshot=snapshot,
        difference_amount=difference,
        reason=reason,
        created_by=user if getattr(user, 'is_authenticated', False) else None,
    )


def outstanding_amendments(group):
    return group.amendments.filter(status__in=['topup_due','topup_reported','refund_account_due','refund_due'])


def admin_cancellation_mode(group):
    payment = group.latest_live_payment()
    if payment and payment.status == 'paid':
        return 'refund'
    if (group.newebpay_form_issued
            or group.payments.live().filter(PAYMENT_RECONCILIATION).exists()
            or group.amendments.filter(status__in=('topup_reported', 'settled'), balance_amount__gt=0).exists()
            or OrderLoyalty.objects.filter(group=group, paid_base__gt=0).exists()):
        return 'reconcile'
    return 'direct'


def admin_cancellation_preview(group):
    mode = admin_cancellation_mode(group)
    if mode == 'refund':
        return {**calculate_refund(group), 'cancellation_mode': mode}
    now = timezone.localtime()
    first_course = first_course_start(group)
    active = group.reservations.live().exclude(status__in=('cancelled', 'deleted'))
    return {
        'cancellation_mode': mode,
        'course_started': active.filter(status='completed').exists()
        or bool(first_course and first_course <= (now.date(), now.time())),
        'days_before': (first_course[0] - now.date()).days if first_course else 0,
        'original_amount': sum(active.values_list('payment_amount', flat=True)),
        'refund_amount': None,
        'requires_cash_review': False,
        'refund_percent': 0,
        'handling_fee_percent': 0,
        'available_rules': [],
    }


@transaction.atomic
def cancel_unpaid_order(group, *, reason, reason_note, user):
    """Cancel an order with no receipt while the caller holds the tenant and order locks."""
    if not isinstance(reason_note, str) or len(reason_note) > 1000:
        raise ValueError('補充說明請使用 1000 字以內的文字')
    if group.cancellation_requests.filter(status__in=('requested', 'approved', 'refunded')).exists():
        raise ValueError('這張訂單已有取消或退款紀錄，請先確認處理狀態')
    from .amendment_workflow import active_refunds
    if active_refunds(group).exists():
        raise ValueError('請先完成或駁回差額退款，再取消整張訂單')
    active = group.reservations.live().exclude(status__in=('cancelled', 'deleted'))
    if not active.exists():
        raise ValueError('這張訂單已無有效課程')
    now = timezone.localtime()
    first_course = first_course_start(group)
    if active.filter(status='completed').exists() or (first_course and first_course <= (now.date(), now.time())):
        raise ValueError('首堂課程已開始或已過，請聯繫行政處理')

    previous_total = sum(active.values_list('payment_amount', flat=True))
    shared_ids = list(active.exclude(shared_course_class__isnull=True).values_list(
        'shared_course_class_id', flat=True,
    ).distinct())
    shared_classes = list(SharedCourseClass.objects.select_for_update().filter(pk__in=shared_ids).order_by('pk'))
    Booking.objects.live().filter(reservation_id__in=active.values('pk')).update(is_scheduled=False)
    active.update(status='cancelled')
    from API.split_coach_substitution import cancel_waiting_substitution_notices
    cancel_waiting_substitution_notices(group)
    for shared in shared_classes:
        shared.refresh_readiness()
    group.payments.live().filter(status='unpaid').update(status='expired', updated_at=now)
    outstanding_amendments(group).update(status='cancelled', updated_at=now)
    from .loyalty import release_unpaid_redemption
    release_unpaid_redemption(group)
    record_order_revision(group, user=user, change_type='cancel', reason=reason_note.strip() or reason,
                          previous_total=previous_total, adjustment_details={'kind': 'unpaid_cancellation', 'reason': reason})


def first_course_start(group):
    return group.reservations.live().exclude(status__in=['deleted', 'cancelled']).filter(
        bookings__is_deleted=False, bookings__date__isnull=False).order_by('bookings__date', 'bookings__start_time').values_list(
        'bookings__date', 'bookings__start_time').first()


def settled_resort_negotiations(group):
    return group.amendments.filter(
        status='settled', revision__snapshot__adjustment_details__kind=OrderAmendment.NEGOTIATED_RESORT_DIFFERENCE,
    )


def calculate_refund(group):
    active_courses = group.reservations.live().exclude(status__in=['deleted', 'cancelled'])
    now = timezone.localtime()
    first_course = first_course_start(group)
    days_before = (first_course[0] - now.date()).days if first_course else 0
    course_started = first_course is not None and first_course <= (now.date(), now.time())
    policy = get_operating_policy(group)
    rules = sorted(policy.cancellation_rules or [], key=lambda item: int(item.get('days_before', 0)), reverse=True)
    refund_percent = 0
    for rule in rules:
        if days_before >= int(rule.get('days_before', 0)):
            refund_percent = int(rule.get('refund_percent', 0))
            break
    original_amount = sum(active_courses.values_list('payment_amount', flat=True))
    refundable = Decimal(original_amount) * Decimal(refund_percent) / Decimal(100)
    handling_fee = Decimal(original_amount) * Decimal(policy.cancellation_fee_percent) / Decimal(100)
    refund_amount = max(Decimal(0), refundable - handling_fee).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    has_settled_resort_negotiations = settled_resort_negotiations(group).exists()
    requires_cash_review = has_settled_resort_negotiations or outstanding_amendments(group).exists()
    from .currency import foreign_currency, received_settlement_summary
    if foreign_currency((group.currency_snapshot or {}).get('currency')):
        receipt=received_settlement_summary(group)
        requires_cash_review=requires_cash_review or receipt is None or receipt['base_amount'] != original_amount
    result = {
        'original_amount': original_amount,
        'days_before': days_before,
        'course_started': course_started,
        'refund_percent': refund_percent,
        'handling_fee_percent': policy.cancellation_fee_percent,
        'refund_amount': None if requires_cash_review else int(refund_amount),
        'requires_cash_review': requires_cash_review,
        'available_rules': rules,
    }
    if has_settled_resort_negotiations:
        result['has_settled_resort_negotiations'] = True
    from .currency import cancellation_settlement
    settlement=cancellation_settlement(group,original_amount,result['refund_amount'])
    if settlement and 'refund_base_amount' in settlement:
        result['refund_amount']=settlement['refund_base_amount']
    if settlement:result['settlement']=settlement
    return result


@transaction.atomic
def request_cancellation(group, *, reason, reason_note='', bank=None, user=None,
                         selected_rule_days_before=None, manual_refund_amount=None,
                         expected_user_id=None, expected_client_id=None, require_paid=False,
                         currency=None,expected_refund_amount=None):
    # Serialize with refund processing; never trust a caller's cached order/payment.
    group = ReservationGroup.objects.live().select_for_update().get(pk=group.pk)
    if ((expected_user_id is not None and group.user_id != expected_user_id)
            or (expected_client_id is not None and group.client_id != expected_client_id)):
        from django.http import Http404
        raise Http404('找不到您的訂單')
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if require_paid and (not payment or payment.status != 'paid'):
        raise ValueError('目前僅已付款訂單可申請退款，其他情況請聯絡客服')
    if group.cancellation_requests.filter(status='refunded').exists() or (payment and payment.status == 'refunded'):
        raise ValueError('這張訂單已完成退款，不能再次提出退款申請')
    if group.cancellation_requests.filter(status__in=['requested', 'approved']).exists():
        raise ValueError('這張訂單已有待處理的取消申請')
    from .amendment_workflow import active_refunds
    if active_refunds(group).exists():
        raise ValueError('已有差額退款處理中，請先完成或駁回再申請取消訂單')
    if not isinstance(reason, str) or reason not in dict(CancellationRequest.REASON_CHOICES):
        raise ValueError('請選擇取消原因')
    if not isinstance(reason_note, str) or len(reason_note) > 1000:
        raise ValueError('取消說明須為1000字以內的文字')
    if bank is not None and not isinstance(bank, dict):
        raise ValueError('退款銀行資料格式錯誤')
    bank = bank or {}
    for key in ('bank_name', 'account_number', 'account_holder'):
        value = bank.get(key, '')
        if not isinstance(value, str) or len(value) > 100:
            raise ValueError('退款銀行、帳號及戶名須為100字以內的文字')
    overseas=bank.get('overseas_details','')
    if not isinstance(overseas,str) or len(overseas)>1000:raise ValueError('海外退款資料須為1000字以內的文字')
    overseas=overseas.strip()
    bank = {key: bank.get(key, '').strip() for key in ('bank_name', 'account_number', 'account_holder')}
    preview = calculate_refund(group)
    has_settled_resort_negotiations = preview.pop('has_settled_resort_negotiations', False)
    if preview.pop('course_started'):
        raise ValueError('首堂課已開始或已過，無法申請取消，請聯絡客服')
    quoted_settlement = preview.pop('settlement', None)
    rules = preview.pop('available_rules')
    values = preview
    if preview['requires_cash_review']:
        if manual_refund_amount is not None or selected_rule_days_before is not None:
            if has_settled_resort_negotiations:
                raise ValueError('訂單有已結清的協商差額，請先建立取消申請，再由行政核對實收款及退款金額')
            raise ValueError('訂單有未結清差額，請先建立取消申請，再由行政核對實收款及退款金額')
        # Zero is only a storage placeholder, never a quoted or approved refund.
        values['refund_amount'] = 0
        values['cash_review_snapshot'] = {'outstanding_amendments': list(
            outstanding_amendments(group).values('id','balance_amount','status','currency_snapshot'))}
        if has_settled_resort_negotiations:
            values['cash_review_snapshot']['settled_resort_negotiations'] = [
                {'id': pk, 'balance_amount': amount}
                for pk, amount in settled_resort_negotiations(group).values_list('id', 'balance_amount')
            ]
    calculation_mode = 'auto'
    if manual_refund_amount is not None and selected_rule_days_before is not None:
        raise ValueError('指定方案與手動金額只能選一種')
    if selected_rule_days_before is not None:
        try:
            parsed_days = int(selected_rule_days_before)
        except (TypeError, ValueError):
            raise ValueError('退費方案格式錯誤')
        if isinstance(selected_rule_days_before, bool) or str(parsed_days) != str(selected_rule_days_before).strip():
            raise ValueError('退費方案格式錯誤')
        selected_rule_days_before = parsed_days
        selected = next((rule for rule in rules if int(rule['days_before']) == selected_rule_days_before), None)
        if selected is None:
            raise ValueError('退費方案不在目前營運規則中')
        percent = int(selected['refund_percent'])
        fee = Decimal(preview['original_amount']) * Decimal(preview['handling_fee_percent']) / 100
        amount = Decimal(preview['original_amount']) * Decimal(percent) / 100 - fee
        values['refund_percent'] = percent
        values['refund_amount'] = int(max(Decimal(0), amount).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        calculation_mode = 'rule'
    elif manual_refund_amount is not None:
        try:
            amount = int(manual_refund_amount)
        except (TypeError, ValueError):
            raise ValueError('手動退款金額須為整數')
        if str(amount) != str(manual_refund_amount).strip() or not 0 <= amount <= preview['original_amount']:
            raise ValueError('手動退款金額不可超過訂單金額，也不可小於 0')
        values['refund_amount'] = amount
        values['handling_fee_percent'] = 0
        values['refund_percent'] = 0
        calculation_mode = 'manual'
    if payment and (preview['requires_cash_review'] or payment.payment_method not in ('newebpay', 'credit_card', 'apple_pay', 'google_pay')):
        if not all(bank.get(key) for key in ('bank_name', 'account_number', 'account_holder')):
            raise ValueError('匯款訂單必須填寫退款銀行、帳號與戶名')
    from .currency import cancellation_settlement
    # Keep the quoted native amount; converting the rounded proportional TWD
    # reversal back to the original currency could change its smallest unit.
    settlement=(quoted_settlement if quoted_settlement is not None and manual_refund_amount is None and selected_rule_days_before is None
        else cancellation_settlement(group,values['original_amount'],None if values['requires_cash_review'] else values['refund_amount']))
    if settlement and 'refund_base_amount' in settlement:
        values['refund_amount']=settlement['refund_base_amount']
    if settlement:
        native_refund=settlement['refund_amount']
        if currency!=settlement['currency'] or expected_refund_amount!=native_refund or (native_refund is not None and type(expected_refund_amount) is not int):
            raise ValueError('原幣退款金額或幣別尚未確認，請重新載入最新試算後送出；這次未建立取消申請')
    elif currency not in (None,'TWD'):
        raise ValueError('此訂單是台幣，請重新確認退款幣別')
    cancellation = CancellationRequest.objects.create(
        group=group,
        reason=reason,
        reason_note=reason_note,
        refund_bank_name=bank.get('bank_name', ''),
        refund_account_number=bank.get('account_number', ''),
        refund_account_holder=bank.get('account_holder', ''),
        calculation_mode=calculation_mode,
        selected_rule_days_before=selected_rule_days_before if calculation_mode == 'rule' else None,
        currency_snapshot=settlement,refund_overseas_details=overseas,
        **values,
    )
    record_order_revision(group, user=user, change_type='cancel', reason=reason_note or reason)
    if require_paid:
        from .order_management_notices import prepare_management_notice
        prepare_management_notice(group, event='cancellation_requested', event_id=cancellation.pk,
                                  subject='收到取消申請', instruction='請到後台訂單管理審核取消申請。')
    return cancellation


def notification_template_matches_group(template, group):
    if not template.is_active or template.client_id != group.client_id:
        return False
    if template.campus_id and template.campus_id != group.campus_id:
        return False
    return not template.course_templates.exists() or group.reservations.live().exclude(
        status__in=['cancelled', 'deleted'],
    ).filter(course_template__in=template.course_templates.all()).exists()


def pending_pre_course_email_schedule(group):
    """Resolve due dates for existing, still applicable scheduled Email reminders."""
    from .notification_recipients import channel_recipient, course_notification_recipients

    if group.is_test:
        return {}
    deliveries = NotificationDelivery.objects.filter(
        group=group, status='scheduled', template__event='pre_course',
        template__channel='email', template__days_before__gt=0,
    ).select_related('template')
    recipients_by_template = {}
    schedule = {}
    for delivery in deliveries:
        if (delivery.payload or {}).get('repeat_of'):
            continue
        if delivery.template_id not in recipients_by_template:
            recipients_by_template[delivery.template_id] = course_notification_recipients(group, delivery.template)
        context = recipients_by_template[delivery.template_id].get(channel_recipient('email', delivery.recipient))
        if context and context['first_course']:
            try:
                reminder_date = context['first_course'] - timedelta(days=delivery.template.days_before)
                schedule[delivery.pk] = timezone.make_aware(datetime.combine(reminder_date, time.min))
            except OverflowError:
                continue
    return schedule


def advance_existing_pre_course_emails(group, previous_schedule):
    # The amendment holds the order lock. Only advance existing future due dates changed by this edit.
    if not previous_schedule:
        return
    now = timezone.now()
    for delivery_id, scheduled_at in pending_pre_course_email_schedule(group).items():
        previous_at = previous_schedule.get(delivery_id)
        if previous_at and now < scheduled_at < previous_at:
            NotificationDelivery.objects.filter(
                pk=delivery_id, group=group, status='scheduled', scheduled_at__gt=scheduled_at,
            ).update(scheduled_at=scheduled_at)


def payment_confirmation_timestamp(confirmed_at):
    """Encode the confirmed event as UTC microseconds for exact database comparisons."""
    return (confirmed_at - datetime(1970, 1, 1, tzinfo=datetime_timezone.utc)) // timedelta(microseconds=1)


@transaction.atomic
def schedule_group_notifications(
    group, event, *, rearm_booking_ids=(), allow_new_customer_email=True,
    payment_was_already_confirmed=False, payment_confirmed_at=None,
):
    # Serialize scheduling for the same order so concurrent callers cannot add duplicate recipients.
    group = ReservationGroup.objects.live().select_for_update().get(pk=group.pk)
    if group.is_test:
        return []
    from .notification_recipients import COURSE_RECIPIENT_EVENTS, course_notification_recipients
    templates = group.client.notification_templates.filter(is_active=True, event=event).filter(
        campus__isnull=True
    ) | group.client.notification_templates.filter(is_active=True, event=event, campus=group.campus)
    first_course = Booking.objects.live().filter(reservation__group=group).exclude(
        reservation__status__in=['cancelled', 'deleted'],
    ).order_by('date').values_list('date', flat=True).first()
    payment = group.payments.live().order_by('-created_at').first()
    payment_data = payment.DataJSON if payment and isinstance(payment.DataJSON, dict) else {}
    contact = payment_data.get('contact') if isinstance(payment_data.get('contact'), dict) else {}
    if event == 'payment_confirmed':
        from .payment_confirmation_fields import computed_address
        email = computed_address(group)[0]
    else:
        booking_contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
        email = contact.get('email') or booking_contact.get('email') or (group.user.email if group.user_id else '')
    recipient_by_channel = {'email': email, 'line': contact.get('messenger_id', ''), 'in_app': str(group.user_id or '')}
    deliveries = []
    # The order's first arrangement is recorded once, under the order lock taken above.
    first_arranged_at_us = None
    if event == 'payment_confirmed' and payment_confirmed_at is not None:
        # A sent pre-marker payment confirmation is evidence, even if its template was replaced.
        if NotificationDelivery.all_objects.filter(
            group=group, template__event=event, template__channel='email', status='sent',
        ).exclude(Q(payload__has_key='payment_confirmed_at_us') | Q(payload__has_key='in_app_mirror_of')).exists():
            payment_was_already_confirmed = True
    if (event == 'order_created' and group.arrangement_tracked and group.first_arranged_at is None
            and not _has_order_created_history(group)):
        group.first_arranged_at = timezone.now()
        group.save(update_fields=['first_arranged_at'])
        first_arranged_at_us = payment_confirmation_timestamp(group.first_arranged_at)
    for template in templates.distinct():
        if not notification_template_matches_group(template, group):
            continue
        payment_email = event == 'payment_confirmed' and template.channel == 'email'
        if payment_email and payment_was_already_confirmed:
            continue  # An already-paid save is not a new confirmation.
        confirmed_at_us = None
        if payment_email and payment_confirmed_at is not None:
            confirmed_at_us = payment_confirmation_timestamp(payment_confirmed_at)
            if NotificationDelivery.all_objects.filter(
                template=template, group=group, payload__payment_confirmed_at_us=confirmed_at_us,
            ).exists():
                continue  # The same confirmation is never moved or re-created for another address.
        scheduled_at = timezone.now()
        if template.days_before and first_course and event not in {'order_created', 'shared_class_ready', 'payment_confirmed'}:
            scheduled_at = timezone.make_aware(datetime.combine(first_course - timedelta(days=template.days_before), time.min))
        recipients = {
            recipient_by_channel.get(template.channel, ''): {'first_course': first_course, 'payload': {}},
        }
        if event in COURSE_RECIPIENT_EVENTS:
            recipients = course_notification_recipients(group, template, rearm_booking_ids=rearm_booking_ids)
            NotificationDelivery.objects.filter(template=template, group=group, status='scheduled').exclude(
                recipient__in=recipients,
            ).update(status='cancelled')
        allow_new_delivery = allow_new_customer_email or template.channel != 'email'
        initial_scheduled_at = scheduled_at
        for recipient, context in recipients.items():
            if not recipient:
                continue
            scheduled_at = initial_scheduled_at
            recipient_date = context['first_course']
            if template.days_before and recipient_date and event not in {'order_created', 'shared_class_ready', 'payment_confirmed'}:
                scheduled_at = timezone.make_aware(datetime.combine(recipient_date - timedelta(days=template.days_before), time.min))
            previous_deliveries = NotificationDelivery.objects.filter(
                template=template, group=group, recipient=recipient,
            ).exclude(status='cancelled')
            payload = dict(context['payload'])
            if template.channel == 'email' and event in ('order_created', 'payment_confirmed'):
                closures = NotificationDelivery.all_objects.filter(
                    group=group, template__event=event, template__channel='email', status='cancelled',
                    error_message='cutover:manual_replacement',
                )
                if closures.exists():
                    continue
            if confirmed_at_us is not None:
                if previous_deliveries.filter(payload__has_key='payment_confirmed_at_us').exists():
                    continue  # Keep the first confirmation for this template and recipient.
                previous_deliveries = previous_deliveries.none()  # Legacy rows cannot prove a confirmation.
                payload['payment_confirmed_at_us'] = confirmed_at_us
                scheduled_at = payment_confirmed_at
            if first_arranged_at_us is not None and template.channel == 'email':
                payload['first_arranged_at_us'] = first_arranged_at_us
            delivery = previous_deliveries.order_by('-id').first()
            if event == 'order_created' and delivery and 'first_arranged_at_us' in (delivery.payload or {}):
                continue  # Saving or rebuilding again never moves or rewrites the first notice.
            if (
                payment_email and payment_confirmed_at is None and delivery
                and 'payment_confirmed_at_us' in (delivery.payload or {})
            ):
                continue
            if delivery and delivery.status == 'sent' and context.get('rearm_course'):
                # A newly added date can require fresh course documents or a
                # new pre-course reminder even after an earlier reminder was sent.
                # Preserve the sent delivery and the shared class-group invitation.
                delivery = None
            elif delivery and delivery.status == 'sent' and event == 'missing_documents' and template.repeat_interval_days:
                next_reminder = (delivery.sent_at or delivery.scheduled_at) + timedelta(days=template.repeat_interval_days)
                if next_reminder <= timezone.now():
                    payload['repeat_of'] = delivery.pk
                    scheduled_at = max(scheduled_at, next_reminder)
                    delivery = None
            elif delivery and delivery.status == 'scheduled' and (delivery.payload or {}).get('repeat_of'):
                if event != 'missing_documents' or not template.repeat_interval_days:
                    delivery.status = 'cancelled'
                    delivery.save(update_fields=['status'])
                    continue
                payload['repeat_of'] = delivery.payload['repeat_of']
                previous = NotificationDelivery.objects.filter(pk=payload['repeat_of'], template=template,
                    group=group, recipient=recipient, status='sent').first()
                if previous:
                    scheduled_at = max(scheduled_at, (previous.sent_at or previous.scheduled_at) + timedelta(days=template.repeat_interval_days))
            if delivery is None:
                if not allow_new_delivery:
                    continue
                reason = ''
                if event == 'order_created' and template.channel == 'email' and first_arranged_at_us is None:
                    reason = 'first_arrangement_unproven'
                delivery = NotificationDelivery.objects.create(
                    template=template, group=group, recipient=recipient, scheduled_at=scheduled_at, payload=payload,
                    error_message=reason,
                )
                deliveries.append(delivery)
            elif delivery.status == 'scheduled':
                if not allow_new_delivery:
                    # A silent edit may clean up reminders, but cannot make them due earlier.
                    scheduled_at = max(scheduled_at, delivery.scheduled_at)
                if ((template.days_before and recipient_date and delivery.scheduled_at != scheduled_at)
                        or delivery.payload != payload):
                    delivery.scheduled_at = scheduled_at
                    delivery.payload = payload
                    delivery.save(update_fields=['scheduled_at', 'payload'])
    return deliveries
