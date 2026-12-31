"""Public lesson-level conflict details and the system log for blocked amendments."""
import json
import logging
from collections import defaultdict

from django.utils import timezone

from booking.scheduler import is_conflict
from .manual_notifications import NotificationConflict


logger = logging.getLogger(__name__)


class AmendmentCoachConflict(NotificationConflict):
    def __init__(self, message, coach_id, conflicts, *, validation_error=False):
        super().__init__(message)
        self.blocked_coach = {'coach_id': coach_id, 'lessons': conflicts}
        if validation_error:
            self.status_code = 400
        key = 'changes' if validation_error else 'detail'
        self.detail = {key: self.detail, 'coach_conflicts': conflicts}


def lesson_conflict(number, slot, reasons):
    date, start, end = slot
    return {
        'lesson_number': number,
        'date': date.isoformat(),
        'start_time': start.isoformat(),
        'end_time': end.isoformat(),
        'reason_codes': sorted(reasons),
    }


def course_slot(course):
    return course['date'], course['start_time'], course['end_time']


def coach_interval_conflicts(reservation, courses, occupied, *, on_leave=(), outside_employment=(), first_lesson=1):
    """Classify clashes using only the requested lessons and occupancy source IDs."""
    other_ids = {pk for pk, _ in occupied if pk is not None and pk != reservation.pk}
    same_order_ids = set(reservation.group.reservations.filter(pk__in=other_ids).values_list('pk', flat=True))
    by_reason = defaultdict(list)
    for pk, slot in occupied:
        if pk is None:
            code = 'staff_link_hold'
        elif pk == reservation.pk:
            code = 'overlapping_lessons'
        elif pk in same_order_ids:
            code = 'same_order_booking'
        else:
            code = 'other_booking'
        by_reason[code].append(slot)

    details = []
    for number, course in enumerate(courses, first_lesson):
        slot = course_slot(course)
        reasons = [code for code, busy in by_reason.items() if is_conflict(*slot, busy)]
        if slot in on_leave:
            reasons.append('on_leave')
        if slot in outside_employment:
            reasons.append('outside_employment')
        if reasons:
            details.append(lesson_conflict(number, slot, reasons))
        by_reason['overlapping_lessons'].append(slot)
    return details


def log_blocked_coaches(*, phase, actor_id, order_id, blocked):
    if blocked:
        logger.warning('order_amendment_coach_blocked %s', json.dumps({
            'occurred_at': timezone.now().isoformat(),
            'phase': phase,
            'actor_id': actor_id,
            'order_id': int(order_id),
            'blocked_coaches': blocked,
        }, separators=(',', ':')))
