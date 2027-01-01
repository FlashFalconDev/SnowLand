from decimal import Decimal

from booking.order_testing import exclude_test_orders
from booking.one_time_charges import owned_charges

from .models import CoachPayRule
from .payroll import (
    discipline_for, lesson_charge_keys, lesson_pay_rules, payroll_course_key, payroll_hours,
)
from .payroll_awards import published_reservation_awards


def summarize_course_payroll(bookings, *, coach):
    """Summarize visible lessons and awards without calculating or creating a statement."""
    bookings = list(exclude_test_orders(bookings, 'reservation__group'))
    recorded, history = owned_charges(bookings, coach, include_history=True)
    summary = {
        period: {
            'total_hours': Decimal(0),
            'disciplines': {
                discipline: {'hours': Decimal(0), 'specified_count': 0, 'specified_amount': 0}
                for discipline, _ in CoachPayRule.DISCIPLINE_CHOICES
            },
        }
        for period in ('actual', 'estimated')
    }
    unresolved_fees = {period: set() for period in summary}
    used_courses = set()
    used_specified_reservations = {key for key, kind in published_reservation_awards(
        coach.client_id, {row.reservation_id for row in bookings}, visible_booking_ids=[row.pk for row in bookings],
    ) if kind == 'specified'}
    rules = lesson_pay_rules(bookings, coach)
    # A completed booking takes precedence if another order in the same class is still open.
    for booking in sorted(bookings, key=lambda item: item.reservation.status != 'completed'):
        reservation = booking.reservation
        period = 'actual' if reservation.status == 'completed' else 'estimated'
        discipline = discipline_for(booking)
        totals = summary[period]
        discipline_totals = totals['disciplines'][discipline]
        course_key = payroll_course_key(booking)
        if course_key not in used_courses:
            # Match the two decimal places stored in each payroll line.
            hours = payroll_hours(booking).quantize(Decimal('0.01'))
            totals['total_hours'] += hours
            discipline_totals['hours'] += hours
            used_courses.add(course_key)

        rule = rules[booking.pk]
        for key, amount in history.get((booking.pk, 'specified'), ()):
            used_specified_reservations.add(key)
            discipline_totals['specified_count'] += 1
            discipline_totals['specified_amount'] += amount
        for award in lesson_charge_keys(booking, 'specified', recorded):
            if award in used_specified_reservations:
                continue
            if rule is None or isinstance(rule, ValueError):
                unresolved_fees[period].add(award)
                continue
            if rule.specified_fee > 0:
                used_specified_reservations.add(award)
                discipline_totals['specified_count'] += 1
                discipline_totals['specified_amount'] += rule.specified_fee

    for period, totals in summary.items():
        totals['unresolved_specified_count'] = len(unresolved_fees[period])
    return summary
