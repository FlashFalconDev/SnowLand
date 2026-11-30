from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from booking.models import Booking
from booking.schedule_publication import photo_lessons


def _live_lessons():
    return Booking.objects.live().filter(reservation_id=OuterRef('pk'))


def photography_reservations(group):
    return group.reservations.live().filter(Exists(_live_lessons().filter(photo_lessons())))


def console_schedule_choices(group, *, edited_ids=()):
    """Find explicit retry candidates for this order only."""
    now = timezone.localtime(timezone=ZoneInfo('Asia/Taipei'))
    lessons = _live_lessons()
    started_lessons = lessons.filter(
        Q(date__lt=now.date()) | Q(date=now.date(), start_time__lte=now.time()),
    )
    scheduled_lessons = lessons.filter(is_scheduled=True)
    imported_payments = group.payments.live().filter(
        DataJSON__has_keys=('import_source', 'source_order_number'),
    )
    unassigned = Q(preferred_coach__isnull=True, is_preferred_coach=False, scheduling_locked=False)
    regular = (
        (Q(status='created') | Q(status='auto_assignment_failed', resort__auto_scheduling_enabled=True))
        & unassigned & ~Exists(imported_payments) & ~Exists(started_lessons)
    )
    imported = (
        Q(status__in=('created', 'manual_assignment_needed', 'auto_assignment_failed'),
          resort__auto_scheduling_enabled=True)
        & unassigned & Exists(imported_payments.filter(status='paid'))
        & ~Exists(started_lessons) & ~Exists(scheduled_lessons)
    )
    explicitly_chosen_coach = Q(pk__in=edited_ids, status='created', is_preferred_coach=True,
                               preferred_coach__isnull=False)
    return group.reservations.live().filter(
        regular | imported | explicitly_chosen_coach,
        Exists(lessons), shared_course_class__isnull=True,
    ).exclude(pk__in=photography_reservations(group).values('pk')).order_by('pk')
