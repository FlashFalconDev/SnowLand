import json
from collections import defaultdict
from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from booking.lesson_member_origins import origin_day_keys
from booking.models import Booking, NotificationDelivery, OrderRevision
from booking.notification_recipients import account_recipient, channel_recipient
from booking.order_dates import BUSINESS_TZ
from booking.payment_confirmation_fields import computed_address
from booking.schedule_publication import photo_lessons
from booking.split_history import SPLIT_AUDIT_PREFIX, was_manually_split

from .manual_notifications import NotificationConflict


def coach_account_disabled(coach):
    return bool(coach.user_id and not coach.user.is_active)


def substitution_cohorts(reservations, bookings_by_id):
    """Group reservations that must have the same coach on an original lesson day."""
    by_day = defaultdict(set)
    cohorts = {row.pk: {row.pk} for row in reservations}
    for row in reservations:
        if row.status not in ('cancelled', 'deleted'):
            for day in origin_day_keys(row, bookings_by_id[row.pk]):
                by_day[day].add(row.pk)
    for reservation_ids in by_day.values():
        linked = set().union(*(cohorts[pk] for pk in reservation_ids))
        for pk in linked:
            cohorts[pk] = linked
    return {pk: tuple(sorted(linked)) for pk, linked in cohorts.items()}


def validate_substitution_batch(group, substitutions, expected_version):
    if expected_version is not None:
        current_version = group.revisions.order_by('-version').values_list('version', flat=True).first()
        if type(expected_version) is not int or expected_version != current_version:
            raise NotificationConflict('訂單已變更，請重新開啟訂單核對代班安排。')
    elif len(substitutions) > 1:
        raise ValidationError({'detail': '請重新開啟訂單再一起改派。'})

    reservations = list(group.reservations.live().prefetch_related('bookings'))
    bookings = {row.pk: [lesson for lesson in row.bookings.all() if not lesson.is_deleted] for row in reservations}
    cohorts = substitution_cohorts(reservations, bookings)
    if tuple(sorted(substitutions)) != cohorts[next(iter(substitutions))]:
        raise ValidationError({'detail': '同一原組同一天的課程要一起改派給同一位代班教練。'})


def substitution_notice_options(data):
    options = {role: data.get(f'notify_{role}', False) for role in ('customer', 'coach')}
    if any(type(value) is not bool for value in options.values()):
        raise ValidationError({'detail': '通知選項只接受勾選或取消勾選。'})
    return options


def substitution_notice_address(group, coach, role):
    if role == 'customer':
        return channel_recipient('email', computed_address(group)[0])
    return account_recipient(coach.user, 'email')


def queue_substitution_notices(request, group, coach, substitutions, options):
    from .manual_notifications import require_target_permission
    from .order_email_notifications import deliver_order_email, prepare_email

    require_target_permission(request, 'order')
    dates = Booking.objects.live().filter(reservation_id__in=substitutions).order_by(
        'date', 'start_time', 'pk',
    ).values_list('date', 'start_time', 'end_time')
    schedule = '\n'.join(f'{day:%Y-%m-%d} {start:%H:%M}–{end:%H:%M}' for day, start, end in dates)
    for role, requested in options.items():
        if not requested:
            continue
        recipient = substitution_notice_address(group, coach, role)
        if not recipient:
            target = '訂單聯絡人' if role == 'customer' else '代班教練'
            raise ValidationError({'detail': f'{target}沒有可寄送的 Email，請補上地址或取消通知勾選。'})
        closing = ('客人的應付與付款不變，請登入訂單查看。' if role == 'customer'
                   else '請登入教練後台確認課程與接課狀態。')
        delivery_id = prepare_email(request, group, {
            'recipient_email': recipient,
            'subject': 'SnowLand 課程代班安排已更新',
            'message': f'訂單 {group.order_number}\n代班教練 {coach.name}\n{schedule}\n\n{closing}',
        })
        delivery = NotificationDelivery.objects.get(pk=delivery_id)
        delivery.payload['substitution_notice'] = {
            'role': role, 'coach_id': coach.pk, 'reservation_ids': sorted(substitutions),
        }
        if role == 'coach':
            delivery.payload['intended_account_ids'] = []
        delivery.save(update_fields=['payload'])
        transaction.on_commit(partial(deliver_order_email, delivery_id), robust=True)


def substitution_delivery_is_current(delivery):
    notice = delivery.payload['substitution_notice']
    group = delivery.group
    if group.is_deleted:
        return False
    assignments = list(group.reservations.live().filter(
        pk__in=notice['reservation_ids'], preferred_coach_id=notice['coach_id'],
    ).exclude(status__in=('cancelled', 'deleted', 'completed', 'manual_assignment_needed')).select_related(
        'preferred_coach__user',
    ))
    if not assignments or len(assignments) != len(notice['reservation_ids']):
        return False
    return substitution_notice_address(group, assignments[0].preferred_coach, notice['role']) == delivery.recipient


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
