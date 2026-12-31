"""Location, scheduling and operations checks for moving an existing order."""
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from Coach.models import CoachLeaveRequest
from Coach.vehicle_models import VehiclePolicy, VehicleTrip
from Coach.vehicle_payroll import JAPAN_TIME
from Coursekit.models import CourseTemplate
from Resorts.models import Resorts
from booking.assessment import UNSUBMITTED_COACH_DRAFT
from booking.capacity import slot_unavailable_reasons
from booking.closures import active_booking_closures
from booking.models import Booking, CourseEvaluation, Payment
from booking.operations import outstanding_amendments, resolve_payment_account
from .manual_notifications import NotificationConflict
from .order_amendment_coach_conflicts import AmendmentCoachConflict, coach_interval_conflicts, course_slot


def move_block_reason(group):
    from booking.amendment_workflow import active_refunds

    if group.is_deleted or not group.campus_id or not group.campus.is_active or group.campus.client_id != group.client_id:
        return '原校區未開放或訂單已封存，請先由行政核對'
    if group.cancellation_requests.filter(status__in=['requested', 'approved', 'refunded']).exists():
        return '訂單已有取消或退款流程，請先處理'
    if (group.payments.live().filter(
            Q(status__in=['pending', 'expired', 'refunded']) | Q(status='unpaid', expires_at__lte=timezone.now()),
        ).exists()
            or active_refunds(group).exists() or outstanding_amendments(group).exists()):
        return '請先核對付款、退款或結清原有差額，再更換雪場'
    if group.newebpay_form_issued and not group.payments.live().filter(status='paid').exists():
        return '已送出刷卡付款表單，請先從訂單對帳確認付款結果'
    active = group.reservations.live().exclude(status__in=['cancelled', 'deleted'])
    if active.filter(shared_course_class__isnull=False).exists():
        return '跨訂單團體班請使用整班調整'
    now = timezone.localtime(timezone=JAPAN_TIME)
    evaluations = CourseEvaluation.all_objects.filter(booking_id=OuterRef('pk')).exclude(UNSUBMITTED_COACH_DRAFT)
    if active.filter(status='completed').exists() or Booking.objects.live().filter(reservation__in=active).filter(
        Q(date__lt=now.date()) | Q(date=now.date(), start_time__lte=now.time())
        | Q(Exists(evaluations)) | Q(payroll_lines__isnull=False),
    ).exists():
        return '訂單已有開始、完課、評量或薪資紀錄，整組不可更換雪場'
    return ''


def move_resorts(group, reservation):
    return Resorts.objects.filter(client_id=group.client_id, campuses=group.campus_id).exclude(pk=reservation.resort_id)


def move_templates(reservation, resort):
    return CourseTemplate.objects.filter(
        course_type_id=reservation.course_type_id, is_active=True, shared_class_enabled=False,
        pricing_options__resort=resort, pricing_options__is_active=True,
    ).filter(Q(resorts=resort) | Q(resorts__isnull=True)).distinct()


def check_destination_slots(group, slots):
    days = [slot.date for slot in slots]
    closures = active_booking_closures(group.client, min(days), max(days))
    for slot in slots:
        reasons = slot_unavailable_reasons(
            slot, closures=closures, now=timezone.localtime(timezone=JAPAN_TIME), check_capacity=False,
        )
        if reasons:
            raise NotificationConflict(reasons[0].message_zh)


def choose_move_coach(group, reservation, resort, templates, courses, *, specified_coach, language, required_level):
    from booking.scheduler import can_assign_all_bookings, get_feasible_coaches, manual_assignment_occupancy

    booked = (
        reservation.preferred_coach_id or reservation.status in {
            'auto_assigned', 'manually_assigned', 'pending_coach_confirmation', 'form_filled',
        } or reservation.bookings.live().filter(is_scheduled=True).exists()
    )
    paid = group.payments.live().filter(status='paid').exists()
    if not (specified_coach or booked or paid):
        return None
    eligible = []
    for template in dict.fromkeys(templates):
        eligible.append({
            coach.pk: coach for coach in get_feasible_coaches(
                language, resort, reservation.course_type_id, required_level, course_template=template,
            ) if coach.campuses.filter(pk=group.campus_id).exists()
        })
    candidates = [coach for coach in eligible[0].values() if all(coach.pk in roster for roster in eligible)]
    if specified_coach:
        candidates = [coach for coach in candidates if coach.pk == specified_coach.pk]
    else:
        rejected = set(reservation.rejected_coaches.values_list('pk', flat=True))
        # 支援教練不由系統自動換。只有客人指定教練才走 specified_coach 路徑；
        # 原本由人工分派的支援教練換雪場時，仍走這裡而被排除，需人工重新分派。
        candidates = [coach for coach in candidates if coach.pk not in rejected and not coach.is_support_coach]
        candidates.sort(key=lambda coach: coach.pk != reservation.preferred_coach_id)
    occupancy = manual_assignment_occupancy(
        {coach.pk for coach in candidates}, {course['date'] for course in courses},
        released_reservations=[reservation.pk], hold_client_id=group.client_id,
    )
    busy = defaultdict(list, {coach_id: [slot for _, slot in rows] for coach_id, rows in occupancy.items()})
    destination = SimpleNamespace(group=group, resort=resort, resort_id=resort.pk)
    proposed = [
        SimpleNamespace(reservation=destination, date=row['date'], start_time=row['start_time'], end_time=row['end_time'])
        for row in courses
    ]
    for coach in candidates:
        if can_assign_all_bookings(proposed, coach.pk, busy):
            return coach
    message = '目標雪場沒有符合全部堂次的可排教練，請核對教練資格、到離職日期、休假與時段占用'
    if specified_coach and candidates:
        slots = [course_slot(course) for course in courses]
        days = [slot[0] for slot in slots]
        leave_periods = list(CoachLeaveRequest.objects.filter(
            coach=specified_coach, status='approved', start_date__lte=max(days), end_date__gte=min(days),
        ).values_list('start_date', 'end_date'))
        on_leave = {slot for slot in slots if any(start <= slot[0] <= end for start, end in leave_periods)}
        details = coach_interval_conflicts(reservation, courses, occupancy.get(specified_coach.pk, ()), on_leave=on_leave)
        if details:
            raise AmendmentCoachConflict(message, specified_coach.pk, details)
    raise NotificationConflict(message)


def vehicle_review(group, reservation, resort, bookings, courses, *, will_be_scheduled):
    """List possible trips by time and place. A trip has no order association."""
    periods = []
    for location_id, rows in (
        (reservation.resort_id, [(row.date, row.start_time, row.end_time) for row in bookings]),
        (resort.pk, [(row['date'], row['start_time'], row['end_time']) for row in courses]),
    ):
        periods.extend(
            (location_id, datetime.combine(day, start, JAPAN_TIME), datetime.combine(day, end, JAPAN_TIME))
            for day, start, end in rows
        )
    candidates = VehicleTrip.objects.live().filter(
        campus__client_id=group.client_id, status__in=['pending', 'approved', 'driving'],
        starts_at__lt=max(end for _, _, end in periods), ends_at__gt=min(start for _, start, _ in periods),
    )
    nearby = [
        trip for trip in candidates.filter(campus_id=group.campus_id).order_by('starts_at', 'pk')
        if any(trip.starts_at < end and trip.ends_at > start for _, start, end in periods)
    ]
    shared_occupancy = sum(
        any(trip.starts_at < end and trip.ends_at > start for _, start, end in periods)
        for trip in candidates.exclude(campus_id=group.campus_id).filter(status__in=['approved', 'driving']).filter(
            Q(vehicle__campus_id=group.campus_id) | Q(vehicle__shared_campuses__pk=group.campus_id),
        ).distinct()
    )
    trips = [
        {'id': trip.pk, 'resort_id': trip.resort_id, 'status': trip.status, 'purpose': trip.purpose,
         'start': timezone.localtime(trip.starts_at, JAPAN_TIME).isoformat(),
         'end': timezone.localtime(trip.ends_at, JAPAN_TIME).isoformat()}
        for trip in nearby
    ]
    policy = VehiclePolicy.objects.filter(client_id=group.client_id).first()
    exempt = (policy.exempt_resorts.filter(pk=resort.pk).exists() if policy
              else 'tomamu' in resort.name.lower() or '星野' in resort.display_name)
    target_needs_vehicle = will_be_scheduled and not exempt and any(
        not any(
            trip['resort_id'] == resort.pk and trip['purpose'] == 'lesson'
            and trip['status'] in {'approved', 'driving'}
            and trip['start'] <= start.isoformat() and trip['end'] >= end.isoformat()
            for trip in trips
        )
        for location_id, start, end in periods if location_id == resort.pk
    )
    return {
        'trips': trips, 'target_needs_vehicle': target_needs_vehicle, 'shared_occupancy': shared_occupancy,
        'review_required': bool(trips or shared_occupancy or will_be_scheduled or group.line_group_url),
    }


def payment_resort_review(group, resort_ids):
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if not payment or payment.status != 'unpaid':
        return False
    old = resolve_payment_account(group)
    new = resolve_payment_account(group, resort_ids=resort_ids)
    frozen = (group.currency_snapshot or {}).get('bank_info') or {}
    if (old != new or (payment.payment_account_id and payment.payment_account_id != getattr(new, 'pk', None))
            or (frozen.get('bank_account_number') and new and frozen['bank_account_number'] != new.account_number)):
        raise NotificationConflict('收款帳戶與原付款快照不一致，請先由行政從訂單對帳核對舊連結及收款資料')
    return True


def has_location_addons(group, booking_ids):
    from booking.order_import.photography import PHOTO_NOTES

    for data in Payment.all_objects.filter(reservation_group=group).values_list('DataJSON', flat=True):
        if any(entry.get('booking_id') in booking_ids for entry in data.get(PHOTO_NOTES, [])):
            return True
        if any('隨單加購，待後台補記' in str(data.get('import_lesson_notes', {}).get(str(pk), '')) for pk in booking_ids):
            return True
    return False
