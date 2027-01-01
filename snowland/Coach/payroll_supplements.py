from django.db import transaction

from Client.models import Client
from booking.lesson_completion import LESSON_COMPLETION_KEY
from booking.models import Booking, OrderRevision
from booking.order_testing import exclude_test_orders

from .models import PayrollCourseSupplement, PayrollLine, PayrollStatement
from .payroll import payroll_course_key
from .payroll_eligibility import settled_work


SETTLED_STATUSES = ('confirmed', 'paid')


class DuplicateCourseSupplement(ValueError):
    pass


def supplement_bookings(statement):
    return exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
        reservation__status='completed', reservation__preferred_coach_id=statement.coach_id,
        reservation__group__campus_id=statement.campus_id,
        reservation__group__client_id=statement.coach.client_id,
        is_scheduled=True, date__range=(statement.period_start, statement.period_end),
    ).select_related('reservation__shared_course_class')


def sealed_booking_ids(bookings):
    group_ids = {booking.reservation.group_id for booking in bookings}
    if not group_ids:
        return set()
    snapshots = OrderRevision.objects.filter(
        group_id__in=group_ids, snapshot__has_key=LESSON_COMPLETION_KEY,
    ).values_list('group_id', 'snapshot')
    sealed = {(group_id, snapshot['completed_reservation_id'], row['booking_id'])
              for group_id, snapshot in snapshots for row in snapshot[LESSON_COMPLETION_KEY]}
    return {booking.pk for booking in bookings if (booking.reservation.group_id, booking.reservation_id, booking.pk) in sealed}


def supplement_work_key(booking):
    kind, key = payroll_course_key(booking)
    return f'{kind}:{key}'


def settled_course_lines(statement):
    return PayrollLine.objects.filter(
        line_type='course', booking__isnull=False, is_deleted=False, statement__is_deleted=False,
        statement__coach_id=statement.coach_id, statement__campus_id=statement.campus_id,
        statement__status__in=SETTLED_STATUSES,
        booking__date__range=(statement.period_start, statement.period_end),
    ).select_related('booking__reservation')


def existing_supplements(statement):
    return PayrollCourseSupplement.objects.filter(
        source_statement__coach_id=statement.coach_id, source_statement__campus_id=statement.campus_id,
    )


def available_supplement_bookings(statement):
    if statement.status not in SETTLED_STATUSES:
        return []
    bookings = list(supplement_bookings(statement).order_by('date', 'start_time', 'pk'))
    sealed = sealed_booking_ids(bookings)
    processed = set(existing_supplements(statement).values_list('work_key', flat=True))
    processed.update(supplement_work_key(line.booking) for line in settled_course_lines(statement))
    settled, _, _ = settled_work(bookings, statement.coach.client_id, by_hand=True)
    available = []
    for booking in bookings:
        work_key = supplement_work_key(booking)
        if booking.pk in sealed and booking.pk not in settled and work_key not in processed:
            available.append(booking)
            processed.add(work_key)
    return available


@transaction.atomic
def verify_course_supplement(*, source_statement, booking_id, amount, note, actor):
    # The same tenant lock protects payroll calculations and serializes aliases of a shared class.
    Client.objects.select_for_update().get(pk=source_statement.coach.client_id)
    statement = PayrollStatement.objects.live().select_for_update().get(pk=source_statement.pk)
    if statement.status not in SETTLED_STATUSES:
        raise ValueError('原薪資期間尚未結算，請沿原草稿流程處理')
    booking = supplement_bookings(statement).filter(pk=booking_id).first()
    if booking is None or booking.pk not in sealed_booking_ids([booking]):
        raise ValueError('這堂課不在此薪資期間或未完成本堂資料封存')
    work_key = supplement_work_key(booking)
    existing = existing_supplements(statement).select_for_update().filter(work_key=work_key).first()
    if existing:
        if existing.source_statement_id == statement.pk and existing.amount == amount and existing.note == note:
            return existing, False
        raise DuplicateCourseSupplement('本堂薪資已有其他補計核對紀錄')
    lines = settled_course_lines(statement)
    kind, key = payroll_course_key(booking)
    posted = lines.filter(booking__reservation__shared_course_class_id=key) if kind == 'class' else lines.filter(booking_id=key)
    if posted.exists() or booking.pk in settled_work([booking], statement.coach.client_id, by_hand=True)[0]:
        raise DuplicateCourseSupplement('本堂已列入結算薪資，不可重複補計')
    item = PayrollCourseSupplement.objects.create(source_statement=statement, booking_id=booking.pk, work_key=work_key,
        amount=amount, note=note, verified_by_id=actor.pk)
    return item, True
