from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from booking.models import Booking
from Coursekit.models import CourseCategory

from .coach_workload import photography_booking_filter


def _live_lessons():
    return Booking.objects.live().filter(reservation_id=OuterRef('pk'))


def photography_reservations(group):
    photo = CourseCategory.SERVICE_TYPE_PHOTO
    photo_lessons = _live_lessons().filter(
        photography_booking_filter()
        | Q(reservation__course_template__course_type__category__service_type=photo)
        | Q(course_template__course_type__category__service_type=photo)
        | Q(course_name__icontains='旅拍') | Q(course_type__icontains='旅拍'),
    )
    return group.reservations.live().filter(Exists(photo_lessons))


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
    unassigned = Q(preferred_coach__isnull=True, is_preferred_coach=False)
    regular = Q(status='created') & unassigned & ~Exists(imported_payments)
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
