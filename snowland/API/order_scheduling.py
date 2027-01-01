from collections import defaultdict
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import APIException

from booking.capacity import coach_occupancy_bookings, held_coach_slots, lock_booking_resources
from booking.models import Booking
from booking.operations import payment_expiration_for
from booking.schedule_publication import photo_lessons
from booking.scheduler import (
    ManualAssignmentReason as Reason, check_manual_assignment, is_conflict, manual_assignment_occupancy,
)


_ASSIGNMENT_FEEDBACK = {
    Reason.TENANT_MISMATCH: ('教練不屬於此公司或已移除', '請改選本公司的教練'),
    Reason.CAMPUS_MISMATCH: ('教練未加入此校區', '請改選此校區的教練'),
    Reason.MISSING_RESORT: ('教練未開放此雪場', '請改選可在此雪場授課的教練'),
    Reason.MISSING_LANGUAGE: ('教練未開放此授課語言', '請改選符合授課語言的教練'),
    Reason.UNAVAILABLE_STATUS: ('教練目前不接課', '請改選可接課的教練'),
    Reason.OUTSIDE_EMPLOYMENT: ('教練在上課日期不在職', '請改選教練或調整時段'),
    Reason.COURSE_TYPE: ('教練沒有此課程類型的授課資格', '請核對課程類型與教練資格'),
    Reason.ABILITY_LEVEL: ('教練無法教授此學員程度', '請改選符合學員程度的教練'),
    Reason.TEMPLATE_ROSTER: ('教練未列入此課程模板的授課名單', '請從模板的授課名單改選教練'),
    Reason.MIN_COACH_LEVEL: ('教練未達此課程模板要求的等級', '請改選符合模板等級的教練'),
    Reason.REJECTED: ('教練曾拒接此組課程', '請改選其他教練'),
    Reason.ON_LEAVE: ('教練在上課日期有已核准的請假', '請改選教練或調整時段'),
    Reason.SCHEDULE_CONFLICT: ('教練的課程時段重疊', '請改選教練或調整時段'),
    Reason.STAFF_LINK_HOLD: ('代客連結已暫留此教練', '請改選教練、調整時段或等候暫留解除'),
    Reason.SAME_ORIGIN_DAY: ('同一原組同日堂次須由同一位教練授課', '請沿用同日原組教練'),
    Reason.MISSING_BOOKINGS: ('此組課程沒有上課時段', '請先核對並補齊堂次'),
}


def format_lesson_slots(slots):
    return '、'.join(f'{day:%Y-%m-%d} {start:%H:%M}–{end:%H:%M}' for day, start, end in sorted(set(slots)))


class PaymentReopenConflict(APIException):
    status_code = 409


def save_reopened_payment(group, payment):
    """Validate the final lessons held by the reopened payment in the same transaction."""
    coach_ids = set(group.reservations.live().exclude(preferred_coach_id=None).values_list('preferred_coach_id', flat=True))
    lock_booking_resources(coach_ids=coach_ids)
    if payment.expires_at is None or payment.expires_at <= timezone.now():
        payment.expires_at = payment_expiration_for(group)
    payment.save()

    occupancy = coach_occupancy_bookings(coach_ids)
    slot_fields = ('reservation__preferred_coach_id', 'reservation__shared_course_class_id', 'date', 'start_time', 'end_time')
    reopened = list(occupancy.filter(reservation__group=group).exclude(
        reservation__status='completed',
    ).values_list('pk', *slot_fields))
    if not reopened:
        return
    dates = {day for _, _, _, day, _, _ in reopened}
    busy = defaultdict(list)
    for coach_id, class_id, day, start, end in occupancy.filter(date__in=dates).exclude(
        pk__in=[booking_id for booking_id, *_ in reopened],
    ).values_list(*slot_fields):
        busy[coach_id].append((class_id, (day, start, end)))
    for coach_id, slot in held_coach_slots(client_id=group.client_id, dates=dates):
        busy[coach_id].append((None, slot))
    for _, coach_id, class_id, day, start, end in reopened:
        slot = (day, start, end)
        # Members of the same shared class and lesson use one coach slot.
        occupied = [other for other_class, other in busy[coach_id]
                    if not (class_id and class_id == other_class and slot == other)]
        if is_conflict(*slot, occupied):
            period = format_lesson_slots([slot])
            raise PaymentReopenConflict(f'{period} 教練撞期或時段已暫留。請先調整時段或改派教練，再重試。')
        busy[coach_id].append((class_id, slot))


def manual_assignment_details(reason_slots):
    details = []
    for code, slots in reason_slots.items():
        reason, next_step = _ASSIGNMENT_FEEDBACK[code]
        period = format_lesson_slots(slots)
        details.append({'code': code, 'message': f'{period}：{reason}。{next_step}。' if period else f'{reason}。{next_step}。'})
    return details


def manual_assignment_failure(reservation, reason_slots, *, status=400):
    details = manual_assignment_details(reason_slots)
    message = ' '.join(row['message'] for row in details)
    return {
        'code': status, 'msg': f'{order_reservation_label(reservation)}｜{message}',
        'reservation_id': reservation.pk, 'reason_codes': list(reason_slots), 'reason_details': details,
    }


def order_reservation_label(reservation):
    previous = reservation.group.reservations.live().filter(pk__lt=reservation.pk).count()
    return f'第 {previous + 1} 組課程'


def console_schedule_failure(reservations, report):
    by_id = {reservation.pk: reservation for reservation in reservations}
    reservation = by_id.get(report.get('reservation_id'))
    if reservation:
        reason = (report.get('conflict_details') or {}).get('reason') or report.get('error') or '找不到可用的教練與時段'
    else:
        reservation = by_id.get(report.get('request_reservation_id'))
        reason = '調整教練會影響既有課程，求解器找不到可行的改排方式'
    if reservation:
        slots = report.get('failed_slots') if reservation.pk == report.get('reservation_id') else None
        if not slots:
            slots = reservation.bookings.live().values_list('date', 'start_time', 'end_time')
        period = format_lesson_slots(slots)
        reason = reason.rstrip('。')
        return {
            'code': 400, 'reservation_id': reservation.pk,
            'msg': f'排課失敗｜{order_reservation_label(reservation)}｜{period}｜{reason}。請調整時段或改用人工指派。整批變更已回復。',
        }
    return {'code': 400, 'msg': '排課失敗，整批變更已回復。請核對這張訂單的堂次與教練後重試。'}


def _live_lessons():
    return Booking.objects.live().filter(reservation_id=OuterRef('pk'))


def photography_reservations(group):
    return group.reservations.live().filter(Exists(_live_lessons().filter(photo_lessons())))


def imported_payments(group):
    return group.payments.live().filter(DataJSON__has_keys=('import_source', 'source_order_number'))


def is_unassigned_designation(reservation):
    return (reservation.is_preferred_coach and reservation.preferred_coach_id is None
            and reservation.status == 'manual_assignment_needed' and not reservation.shared_course_class_id)


def import_manual_assignments(group):
    snapshot = group.revisions.live().filter(
        change_type='create', snapshot__has_key='import_manual_assignments',
    ).values_list('snapshot', flat=True).first()
    return snapshot['import_manual_assignments'] if snapshot else {}


def deferred_import_designation(bookings, assignments):
    reasons = {}
    coach_ids = set()
    for booking in bookings:
        entry = assignments.get(str(booking.pk), {})
        coach_id = entry.get('requested_coach_id')
        if booking.is_scheduled or entry.get('designated') is not True or type(coach_id) is not int:
            return None
        coach_ids.add(coach_id)
        reasons[str(booking.pk)] = entry['reason']
    if len(coach_ids) == 1:
        return coach_ids.pop(), reasons
    return None


def designated_restore_eligible(reservation, bookings):
    if (not reservation.is_preferred_coach or reservation.shared_course_class_id
            or reservation.status not in ('auto_assignment_failed', 'manual_assignment_needed') or not bookings):
        return False
    now = timezone.localtime(timezone=ZoneInfo('Asia/Tokyo'))
    return all(
        not booking.is_scheduled and booking.start_time < booking.end_time
        and (booking.date, booking.start_time) > (now.date(), now.time())
        for booking in bookings
    ) and not reservation.bookings.live().filter(photo_lessons()).exists()


def designated_coach_assignment(reservation, bookings, coach, *, released_cohort=()):
    slots = [(booking.date, booking.start_time, booking.end_time) for booking in bookings]
    busy = manual_assignment_occupancy(
        {coach.pk}, {day for day, _, _ in slots}, released_reservations=released_cohort or [reservation.pk],
        hold_client_id=reservation.group.client_id,
    )
    candidate, = check_manual_assignment(reservation, bookings, [coach], busy, slots=slots,
                                         origin_released_reservations=released_cohort)
    return candidate


def console_schedule_choices(group, *, edited_ids=(), retry_saved_designation=False):
    """Find explicit retry candidates for this order only."""
    now = timezone.localtime(timezone=ZoneInfo('Asia/Taipei'))
    lessons = _live_lessons()
    started_lessons = lessons.filter(
        Q(date__lt=now.date()) | Q(date=now.date(), start_time__lte=now.time()),
    )
    scheduled_lessons = lessons.filter(is_scheduled=True)
    imports = imported_payments(group)
    unassigned = Q(preferred_coach__isnull=True, is_preferred_coach=False, scheduling_locked=False)
    regular = (
        (Q(status='created') | Q(status='auto_assignment_failed', resort__auto_scheduling_enabled=True))
        & unassigned & ~Exists(imports) & ~Exists(started_lessons)
    )
    imported = (
        Q(status__in=('created', 'manual_assignment_needed', 'auto_assignment_failed'),
          resort__auto_scheduling_enabled=True)
        & unassigned & Exists(imports.filter(status='paid'))
        & ~Exists(started_lessons) & ~Exists(scheduled_lessons)
    )
    designated = Q(status='created', is_preferred_coach=True, preferred_coach__isnull=False)
    explicitly_chosen_coach = designated & Q(pk__in=edited_ids)
    if retry_saved_designation:
        explicitly_chosen_coach |= (
            designated & Q(scheduling_locked=False)
            & Exists(lessons.filter(is_scheduled=False)) & ~Exists(started_lessons)
            & (~Exists(imports) | Exists(imports.filter(status='paid')))
        )
    return group.reservations.live().filter(
        regular | imported | explicitly_chosen_coach,
        Exists(lessons), shared_course_class__isnull=True,
    ).exclude(pk__in=photography_reservations(group).values('pk')).order_by('pk')
