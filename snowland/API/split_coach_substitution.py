import json

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from Coach.employment import is_employed_on
from booking.models import OrderRevision
from booking.order_dates import BUSINESS_TZ
from booking.schedule_publication import photo_lessons
from booking.split_history import SPLIT_AUDIT_PREFIX, was_manually_split

from .manual_notifications import NotificationConflict


def coach_account_disabled(coach):
    return bool(coach.user_id and not coach.user.is_active)


def substitution_history(group):
    return list(OrderRevision.all_objects.filter(group=group).filter(
        Q(snapshot__has_key='coach_substitution') | Q(change_type='modify', reason__startswith=SPLIT_AUDIT_PREFIX),
    ).order_by('-version').values_list('snapshot__coach_substitution', 'reason'))


def latest_substitution(history, reservation, bookings):
    booking_ids = {row.pk for row in bookings}
    reservation_id = reservation.pk
    for entry, reason in history:
        if entry:
            if entry['reservation_id'] == reservation_id or not booking_ids.isdisjoint(entry['booking_ids']):
                return entry
            continue
        # A newly added lesson may not be listed in the assignment audit. Trace its
        # new group's split record back to the group that held the assignment.
        try:
            split = json.loads(reason[len(SPLIT_AUDIT_PREFIX):])
        except ValueError:
            continue
        if (isinstance(split, dict) and split.get('new_reservation_id') == reservation_id
                and type(split.get('source_reservation_id')) is int):
            reservation_id = split['source_reservation_id']
    return None


def return_declined_substitution(reservation, coach):
    """Undo the assignment only, so staff can choose again and the customer's purchase stays as it was."""
    history = substitution_history(reservation.group)
    if not any(entry for entry, _ in history):
        return False
    record = latest_substitution(history, reservation, reservation.bookings.live())
    if not record or record['replacement_coach_id'] != coach.pk:
        return False
    reservation.preferred_coach_id = record['previous_coach_id']
    reservation.status = 'manual_assignment_needed'
    reservation.save(update_fields=['preferred_coach', 'status'])
    reservation.bookings.live().update(is_scheduled=False)
    return True


def substitution_block_reason(reservation, bookings):
    if reservation.shared_course_class_id or reservation.bookings.live().filter(photo_lessons()).exists():
        return '團體班或攝影課請沿用原排課流程。'
    if reservation.status in ('completed', 'cancelled', 'deleted') or not bookings:
        return '此組已結束、取消或沒有可改派的堂次。'
    now = timezone.localtime(timezone=BUSINESS_TZ)
    if any((row.date, row.start_time) <= (now.date(), now.time()) for row in bookings):
        return '已有堂次開始上課，不能改派代班教練。'
    if reservation.scheduling_locked:
        return '此組已鎖定排課，請先解除排課鎖。'
    coach = reservation.preferred_coach
    if not coach or coach.client_id != reservation.group.client_id:
        return '此組沒有可核對的原授課教練。'
    outside_employment = any(not is_employed_on(coach, row.date) for row in bookings)
    if not (outside_employment or coach.availability_status == 'unavailable' or coach_account_disabled(coach)):
        return '原教練仍在職（本組上課日期皆在任職期間）、接課且帳號可用，不能使用代班改派。'
    return ''


def prepare_substitution(group, reservation, replacement_id, payload):
    if (not isinstance(payload, dict) or set(payload) != {'expected_coach_id', 'reason'}
            or type(payload['expected_coach_id']) is not int or payload['expected_coach_id'] < 1
            or not isinstance(payload['reason'], str) or not 0 < len(payload['reason'].strip()) <= 1000
            or not replacement_id or replacement_id == reservation.preferred_coach_id):
        raise ValidationError({'detail': '請選擇不同的代班教練，並填寫改派原因（上限 1,000 字）。'})
    if not was_manually_split(group):
        raise NotificationConflict('只有曾經拆組的訂單可以使用此代班改派。')
    if payload['expected_coach_id'] != reservation.preferred_coach_id:
        raise NotificationConflict('原授課教練已變更，請重新開啟訂單核對。')
    bookings = list(reservation.bookings.live())
    if reason := substitution_block_reason(reservation, bookings):
        raise NotificationConflict(reason)
    initial = latest_substitution(substitution_history(group), reservation, bookings)
    original = reservation.preferred_coach if reservation.is_preferred_coach else None
    return {
        'reservation_id': reservation.pk,
        'booking_ids': sorted(row.pk for row in bookings),
        'original_designated_coach_id': initial['original_designated_coach_id'] if initial else original and original.pk,
        'original_designated_coach_name': initial['original_designated_coach_name'] if initial else original and original.name,
        'previous_coach_id': reservation.preferred_coach_id,
        'previous_coach_name': reservation.preferred_coach.name,
        'replacement_coach_id': replacement_id,
        'reason': payload['reason'].strip(),
    }
