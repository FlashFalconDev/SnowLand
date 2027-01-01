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

ACCEPTED_SUBSTITUTION_STATUSES = ('manually_assigned', 'auto_assigned', 'form_filled')
SUBSTITUTION_NOTICE_CANCELLED_MESSAGE = '原本的代班通知已取消，需要的話請自行通知客人。'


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


def substitution_notice_message(group, coach, reservation_ids, role):
    lessons = Booking.objects.live().filter(reservation_id__in=reservation_ids).order_by(
        'date', 'start_time', 'pk',
    ).values_list('date', 'start_time', 'end_time', 'reservation__resort__display_name')
    schedule = '\n'.join(
        f'{day:%Y-%m-%d} {start:%H:%M}–{end:%H:%M}' + (f'　{resort}' if resort else '')
        for day, start, end, resort in lessons
    )
    closing = ('更換代班教練不影響費用；訂單金額與付款狀態請登入訂單查看。' if role == 'customer'
               else '請登入教練後台確認課程與接課狀態。')
    return f'訂單 {group.order_number}\n代班教練 {coach.name}\n{schedule}\n\n{closing}'


def queue_substitution_notices(request, group, coach, substitutions, options):
    from .manual_notifications import require_target_permission
    from .order_email_notifications import deliver_order_email, prepare_email

    require_target_permission(request, 'order')
    for role, requested in options.items():
        if not requested:
            continue
        recipient = substitution_notice_address(group, coach, role)
        if not recipient:
            target = '訂單聯絡人' if role == 'customer' else '代班教練'
            raise ValidationError({'detail': f'{target}沒有可寄送的 Email，請補上地址或取消通知勾選。'})
        delivery_id = prepare_email(request, group, {
            'recipient_email': recipient,
            'subject': 'SnowLand 課程代班安排已更新',
            'message': substitution_notice_message(group, coach, substitutions, role),
        })
        delivery = NotificationDelivery.objects.get(pk=delivery_id)
        delivery.payload['substitution_notice'] = {
            'role': role, 'coach_id': coach.pk, 'reservation_ids': sorted(substitutions),
        }
        wait_for_acceptance = role == 'customer' and coach.availability_status == 'passive'
        if wait_for_acceptance:
            delivery.payload['substitution_notice']['waiting_for_acceptance'] = True
        if role == 'coach':
            delivery.payload['intended_account_ids'] = []
        delivery.save(update_fields=['payload'])
        if not wait_for_acceptance:
            transaction.on_commit(partial(deliver_order_email, delivery_id), robust=True)


def waiting_substitution_notices(group):
    return NotificationDelivery.objects.live().filter(
        group=group, status='sending', payload__substitution_notice__waiting_for_acceptance=True,
    )


def _unclaimed_deferred_substitution_notices(group):
    return NotificationDelivery.objects.live().select_for_update().filter(
        group=group, status='sending', payload__substitution_notice__has_key='waiting_for_acceptance',
    ).exclude(payload__has_key='email_claimed', payload__email_claimed=True)


def cancel_waiting_substitution_notices(group, reservation_ids=None):
    cancelled = [delivery.pk for delivery in _unclaimed_deferred_substitution_notices(group)
                 if reservation_ids is None
                 or not reservation_ids.isdisjoint(delivery.payload['substitution_notice']['reservation_ids'])]
    return bool(NotificationDelivery.objects.filter(pk__in=cancelled).update(
        status='cancelled', error_message='代班安排已變更，未寄送待確認通知',
    ))


def remove_cancelled_reservation_from_substitution_notices(group, reservation_id):
    for delivery in _unclaimed_deferred_substitution_notices(group):
        notice = delivery.payload['substitution_notice']
        reservation_ids = notice['reservation_ids']
        if reservation_id not in reservation_ids:
            continue
        notice['reservation_ids'] = [pk for pk in reservation_ids if pk != reservation_id]
        if not notice['reservation_ids']:
            delivery.status = 'cancelled'
            delivery.error_message = '通知涵蓋的課程已取消，未寄送代班通知'
            delivery.save(update_fields=['status', 'error_message'])
            continue
        delivery.save(update_fields=['payload'])
        if notice['waiting_for_acceptance']:
            _release_substitution_notice(delivery)


def _release_substitution_notice(delivery):
    """Release a ready notice and report whether the pending notice was cancelled."""
    from .order_email_notifications import deliver_order_email

    notice = delivery.payload['substitution_notice']
    if not substitution_delivery_coach(delivery):
        delivery.status = 'cancelled'
        delivery.error_message = '代班安排或聯絡地址已更新，未寄送過期通知'
        delivery.save(update_fields=['status', 'error_message'])
        return True
    if delivery.group.reservations.live().filter(pk__in=notice['reservation_ids']).exclude(
        status__in=ACCEPTED_SUBSTITUTION_STATUSES,
    ).exists():
        return False
    notice['waiting_for_acceptance'] = False
    delivery.save(update_fields=['payload'])
    transaction.on_commit(partial(deliver_order_email, delivery.pk), robust=True)
    return False


def release_accepted_substitution_notices(reservation):
    for delivery in waiting_substitution_notices(reservation.group).select_for_update():
        if reservation.pk in delivery.payload['substitution_notice']['reservation_ids']:
            _release_substitution_notice(delivery)


def settle_waiting_substitution_notices(group):
    """Recheck held notices and report whether at least one was cancelled."""
    cancelled = False
    for delivery in waiting_substitution_notices(group).select_for_update():
        if _release_substitution_notice(delivery):
            cancelled = True
    return cancelled


def substitution_delivery_coach(delivery):
    notice = delivery.payload['substitution_notice']
    group = delivery.group
    if group.is_deleted:
        return None
    assignments = list(group.reservations.live().filter(
        pk__in=notice['reservation_ids'], preferred_coach_id=notice['coach_id'],
    ).exclude(status__in=('cancelled', 'deleted', 'completed', 'manual_assignment_needed', 'auto_assignment_failed')).select_related(
        'preferred_coach__user',
    ))
    if not assignments or len(assignments) != len(notice['reservation_ids']):
        return None
    if notice.get('waiting_for_acceptance') is False and any(
        row.status not in ACCEPTED_SUBSTITUTION_STATUSES for row in assignments
    ):
        return None
    coach = assignments[0].preferred_coach
    return coach if substitution_notice_address(group, coach, notice['role']) == delivery.recipient else None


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
    cancel_waiting_substitution_notices(reservation.group, {reservation.pk})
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


def awaiting_assignment(reservation):
    """A declined group keeps the previous coach's name but nobody is booked, so that coach can be chosen again."""
    return reservation.status in ('manual_assignment_needed', 'auto_assignment_failed')


def original_designation(reservation, prior):
    if prior:
        return prior['original_designated_coach_id'], prior['original_designated_coach_name']
    if reservation.is_preferred_coach and reservation.preferred_coach:
        return reservation.preferred_coach_id, reservation.preferred_coach.name
    return None, None


def restore_split_updates(group, reservation, coach_id, history):
    reservations = list(group.reservations.live().prefetch_related('bookings'))
    bookings = {row.pk: [lesson for lesson in row.bookings.all() if not lesson.is_deleted] for row in reservations}
    cohort = substitution_cohorts(reservations, bookings)[reservation.pk]
    updates = []
    for row in reservations:
        if row.pk not in cohort:
            continue
        original_id, _ = original_designation(row, latest_substitution(history, row, bookings[row.pk]))
        if not row.is_preferred_coach or original_id != coach_id:
            raise NotificationConflict('同日各組的原指定教練不同，請使用同日一起改派。')
        if row.preferred_coach_id == coach_id and not awaiting_assignment(row):
            raise NotificationConflict(
                '同日已有一組由原指定教練排定。請使用「只統一教練」，以已排定的那組為目標。'
                '若要更換教練，請在「付款／排課」一起改派同日兩組。'
            )
        updates.append({'reservation_id': row.pk, 'coach_id': coach_id, 'substitution': {
            'expected_coach_id': row.preferred_coach_id, 'reason': '指回原指定教練',
        }})
    return updates


def prepare_substitution(group, reservation, replacement_id, payload):
    if (not isinstance(payload, dict) or set(payload) != {'expected_coach_id', 'reason'}
            or type(payload['expected_coach_id']) is not int or payload['expected_coach_id'] < 1
            or not isinstance(payload['reason'], str) or not 0 < len(payload['reason'].strip()) <= 1000
            or not replacement_id
            or (replacement_id == reservation.preferred_coach_id and not awaiting_assignment(reservation))):
        raise ValidationError({'detail': '請選擇不同的代班教練，並填寫改派原因（上限 1,000 字）。'})
    if not was_manually_split(group):
        raise NotificationConflict('只有曾經拆組的訂單可以使用此代班改派。')
    if payload['expected_coach_id'] != reservation.preferred_coach_id:
        raise NotificationConflict('原授課教練已變更，請重新開啟訂單核對。')
    bookings = list(reservation.bookings.live())
    if reason := substitution_block_reason(reservation, bookings):
        raise NotificationConflict(reason)
    initial = latest_substitution(substitution_history(group), reservation, bookings)
    original_id, original_name = original_designation(reservation, initial)
    return {
        'reservation_id': reservation.pk,
        'booking_ids': sorted(row.pk for row in bookings),
        'original_designated_coach_id': original_id,
        'original_designated_coach_name': original_name,
        'previous_coach_id': reservation.preferred_coach_id,
        'previous_coach_name': reservation.preferred_coach.name,
        'replacement_coach_id': replacement_id,
        'reason': payload['reason'].strip(),
    }
