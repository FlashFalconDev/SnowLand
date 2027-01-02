"""Keep payroll draft sources and reserve work on effective payroll statements."""
from collections import defaultdict

from django.db.models import Q

from booking.models import Booking, OrderRevision
from booking.order_testing import exclude_test_orders

from .models import PayrollCourseSupplement, PayrollLine
from .payroll_awards import DUPLICATE_AWARD, PUBLISHED_STATUSES


SOURCE_KEY = 'payroll_source'
RECALCULATE = '課程資料或已結算的堂次有變更，請重新計算草稿。'

RECALCULATE_ONCE = '這張草稿是系統更新前計算的，送出前請先重新計算一次。請勾選這張草稿，再按「更新選取的草稿」。'


def period_bookings(statement, *, lock=False):
    bookings = exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
        reservation__preferred_coach_id=statement.coach_id,
        reservation__group__campus_id=statement.campus_id,
        reservation__group__client_id=statement.campus.client_id,
        reservation__status='completed',
        date__range=(statement.period_start, statement.period_end),
    ).exclude(reservation__shared_course_class__status='cancelled').select_related(
        'reservation__course_type__category', 'reservation__course_template', 'reservation__group',
        'reservation__shared_course_class',
        'reservation__equipment_assistance_time_slot', 'course_template__course_type__category',
    ).order_by('date', 'start_time', 'pk')
    if lock:
        # The tenant lock serializes payroll. Also protect the source rows from direct admin changes.
        return bookings.select_for_update(of=('self', 'reservation', 'reservation__group'))
    return bookings


def course_key(booking):
    shared_id = booking.reservation.shared_course_class_id
    return ('class', shared_id) if shared_id else ('booking', booking.pk)


def class_rosters(bookings, tenant_id):
    class_ids = {booking.reservation.shared_course_class_id for booking in bookings} - {None}
    if not class_ids:
        return {}
    aliases = exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
        reservation__shared_course_class_id__in=class_ids, reservation__group__client_id=tenant_id,
        reservation__preferred_coach_id__isnull=False,
    ).exclude(reservation__status__in=('cancelled', 'deleted')).values_list(
        'reservation__shared_course_class_id', 'pk', 'reservation__preferred_coach_id',
        'reservation_id', 'reservation__group_id', 'date', 'start_time', 'end_time', 'reservation__status',
    )
    rosters = defaultdict(dict)
    for class_id, booking_id, coach_id, reservation_id, group_id, day, start, end, status in aliases:
        rosters[class_id][str(booking_id)] = [
            coach_id, reservation_id, group_id, day.isoformat(), start.isoformat(), end.isoformat(),
            status == 'completed',
        ]
    return rosters


def booking_source(booking, rosters):
    reservation = booking.reservation
    source = {
        'booking': booking.pk, 'reservation': reservation.pk, 'order': reservation.group_id,
        'coach': reservation.preferred_coach_id, 'campus': reservation.group.campus_id,
        'coach_fee': reservation.coach_fee, 'designated': reservation.is_preferred_coach,
        'date': booking.date.isoformat(), 'start': booking.start_time.isoformat(),
        'end': booking.end_time.isoformat(), 'scheduled': booking.is_scheduled,
    }
    if reservation.shared_course_class_id:
        source['class'] = reservation.shared_course_class_id
        source['roster'] = rosters.get(source['class'], {})
    return source


def _recorded_assignment(booking, issued_at):
    """Legacy shared-class lines have no roster; read the same facts from the order history."""
    revisions = OrderRevision.all_objects.filter(
        group_id=booking.reservation.group_id, created_at__lte=issued_at,
    ).order_by('-version').values_list('snapshot', flat=True)
    for snapshot in revisions:
        for item in snapshot.get('reservations', ()):
            if item.get('id') != booking.reservation_id:
                continue
            for row in item.get('bookings', ()):
                if row.get('id') == booking.pk:
                    return [item.get('coach_id'), item.get('status') == 'completed']
    return None


def _taught_later(assignment, class_id, booking):
    """An order that was unfinished when its class was paid, and no longer sits in that class, takes another lesson."""
    shared = booking.reservation.shared_course_class
    return not assignment[-1] and (shared is None or shared.pk != class_id or booking.date != shared.date)


def settled_work(bookings, tenant_id, *, exclude_statement=None, by_hand=False):
    if not bookings:
        return set(), set(), set()
    ids = {booking.pk for booking in bookings}
    reservations = {booking.reservation_id for booking in bookings}
    class_ids = {booking.reservation.shared_course_class_id for booking in bookings} - {None}
    lines = PayrollLine.all_objects.filter(
        Q(booking_id__in=ids) | Q(booking__reservation_id__in=reservations)
        | Q(booking__reservation__shared_course_class_id__in=class_ids)
        | Q(metadata__payroll_source__has_key='class', line_type='course')
        | Q(metadata__payroll_source__booking__in=ids)
        | Q(metadata__payroll_source__reservation__in=reservations, line_type='specified'),
        line_type__in=('course', 'specified'), total_amount__gt=0,
        is_deleted=False, statement__is_deleted=False, statement__status__in=PUBLISHED_STATUSES,
        statement__coach__client_id=tenant_id,
    ).exclude(statement_id=exclude_statement).values_list(
        'line_type', 'booking_id', 'booking__reservation_id', 'booking__reservation__shared_course_class_id',
        'statement__coach_id', 'statement__published_at', 'statement__created_at', 'metadata',
    )
    course_ids, specified_ids, specified_groups = set(), set(), set()
    classes = defaultdict(list)
    by_id = {booking.pk: booking for booking in bookings}
    # A supplement settles the representative lesson and keeps the original class and coach.
    class_work_keys = {f'class:{class_id}': class_id for class_id in class_ids}
    supplements = PayrollCourseSupplement.objects.filter(
        Q(booking_id__in=ids) | Q(work_key__in=class_work_keys),
        source_statement__coach__client_id=tenant_id,
    ).exclude(work_key__startswith='fees:').values_list(
        'booking_id', 'work_key', 'source_statement__coach_id', 'verified_at',
    )
    for booking_id, work_key, coach_id, verified_at in supplements:
        course_ids.add(booking_id)
        if work_key in class_work_keys:
            classes[class_work_keys[work_key]].append((coach_id, None, verified_at))
    for kind, booking_id, reservation_id, shared_id, coach_id, published, created, metadata in lines:
        source = metadata.get(SOURCE_KEY) or {}
        anchor = source.get('booking', booking_id)
        if kind == 'specified':
            specified_ids.add(anchor)
            if not metadata.get('charge_key'):
                specified_groups.add(source.get('reservation', reservation_id))
            continue
        course_ids.add(anchor)
        roster = source.get('roster')
        class_id = source.get('class') if source else shared_id
        for key, assignment in (roster or {}).items():
            booking = by_id.get(int(key))
            if booking and assignment[0] == coach_id and not _taught_later(assignment, class_id, booking):
                course_ids.add(booking.pk)
        if class_id:
            classes[class_id].append((coach_id, roster, published or created))

    for booking in bookings:
        coach_id, class_id = booking.reservation.preferred_coach_id, booking.reservation.shared_course_class_id
        for paid_coach, roster, issued_at in classes.get(class_id, ()):
            if booking.pk in course_ids:
                break
            assignment = roster.get(str(booking.pk)) if roster is not None else _recorded_assignment(booking, issued_at)
            if assignment and _taught_later(assignment, class_id, booking):
                continue
            if by_hand and not assignment and paid_coach != coach_id:
                continue  # The records cannot tell; whoever verifies the supplement decides.
            # Another coach's part of the class stays unpaid until that part is settled, whoever takes it over.
            if paid_coach == coach_id or not assignment or assignment[0] in (None, paid_coach):
                course_ids.add(booking.pk)
    return course_ids, specified_ids, specified_groups


def validate_draft_work(statement):
    lines = list(PayrollLine.all_objects.filter(
        statement=statement, is_deleted=False, line_type__in=('course', 'specified'),
    ).filter(Q(booking__isnull=False) | Q(metadata__has_key=SOURCE_KEY)))
    if any(SOURCE_KEY not in line.metadata for line in lines):
        raise ValueError(RECALCULATE_ONCE)
    bookings = list(period_bookings(statement, lock=True))
    current = {booking.pk: booking for booking in bookings}
    tenant_id = statement.coach.client_id
    rosters = class_rosters(bookings, tenant_id)
    paid_courses, paid_specified, paid_specified_groups = settled_work(bookings, tenant_id, exclude_statement=statement.pk)
    expected_courses = {}
    for booking in bookings:
        if booking.pk not in paid_courses:
            expected_courses.setdefault(course_key(booking), booking.pk)
    actual_courses = set()
    for line in lines:
        booking = current.get(line.booking_id)
        if booking is None or line.metadata.get(SOURCE_KEY) != booking_source(booking, rosters):
            raise ValueError(RECALCULATE)
        if line.line_type == 'course':
            if booking.pk in actual_courses:
                raise ValueError(RECALCULATE)
            actual_courses.add(booking.pk)
        elif booking.pk in paid_specified or (
            not line.metadata.get('charge_key') and booking.reservation_id in paid_specified_groups
        ):
            raise ValueError(DUPLICATE_AWARD)
    if actual_courses != set(expected_courses.values()):
        raise ValueError(RECALCULATE)
