from collections import defaultdict

from django.contrib.auth import get_user_model
from django.db import transaction

from Client.models import Client
from booking.models import Booking
from booking.one_time_charges import charge_entry
from booking.order_testing import exclude_test_orders

from .models import PayrollCourseSupplement, PayrollLine, PayrollStatement
from .payroll import (
    _money, assistance_pay_rule, lesson_award_basis, lesson_charge_keys, payroll_course_key, payroll_hours,
)
from .payroll_awards import published_reservation_awards
from .payroll_eligibility import period_bookings, settled_work


SETTLED_STATUSES = ('confirmed', 'paid')


class DuplicateCourseSupplement(ValueError):
    pass


def supplement_bookings(statement):
    return exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
        reservation__status='completed', reservation__preferred_coach_id=statement.coach_id,
        reservation__group__campus_id=statement.campus_id,
        reservation__group__client_id=statement.coach.client_id,
        is_scheduled=True, date__range=(statement.period_start, statement.period_end),
    ).select_related('reservation__group', 'reservation__shared_course_class')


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
    processed = set(existing_supplements(statement).values_list('work_key', flat=True))
    processed.update(supplement_work_key(line.booking) for line in settled_course_lines(statement))
    settled, _, _ = settled_work(bookings, statement.coach.client_id, by_hand=True)
    available = []
    for booking in bookings:
        work_key = supplement_work_key(booking)
        if booking.pk not in settled and work_key not in processed:
            available.append(booking)
            processed.add(work_key)
    return available


def _order_label(booking):
    group = booking.reservation.group
    return group.order_number or f'訂單 #{group.pk}'


def _hours_settled(statement):
    """Supplemented lessons, and shared classes already paid through another order."""
    settled = set(existing_supplements(statement).values_list('work_key', flat=True))
    return settled | {key for line in settled_course_lines(statement)
                      if (key := supplement_work_key(line.booking)).startswith('class:')}


def supplement_choices(statement):
    """Unpaid lessons, then settled lessons whose one-time charges were left out."""
    available = available_supplement_bookings(statement)
    hours_settled = _hours_settled(statement)
    by_group = {}
    if hours_settled and statement.status in SETTLED_STATUSES:
        for booking in supplement_bookings(statement).order_by('date', 'start_time', 'pk'):
            if supplement_work_key(booking) in hours_settled:
                by_group.setdefault(booking.reservation_id, booking)
    for booking in available:
        by_group.pop(booking.reservation_id, None)
    left_out = list(by_group.values())
    amounts = supplement_amounts(statement, [*available, *left_out])
    return [{
        'id': row.pk, 'date': row.date, 'start_time': row.start_time, 'name': row.course_name,
        'order_number': _order_label(row), 'fees_only': fees_only, **amounts[row.pk],
        **({'hourly_amount': None} if fees_only else {}),
    } for rows, fees_only in ((available, False), (left_out, True)) for row in rows
        if not fees_only or amounts[row.pk]['award_options']]


def supplement_records(statement):
    records = list(statement.course_supplements.order_by('pk').values(
        'id', 'booking_id', 'amount', 'note', 'verified_by_id', 'verified_at', 'source_order_id', 'included_awards',
    ))
    lessons = Booking.all_objects.select_related('reservation__group').in_bulk({row['booking_id'] for row in records})
    staff = get_user_model().objects.in_bulk({row['verified_by_id'] for row in records})
    for row in records:
        lesson, actor = lessons.get(row['booking_id']), staff.get(row['verified_by_id'])
        row['lesson'] = lesson and {
            'date': lesson.date, 'start_time': lesson.start_time, 'name': lesson.course_name,
            'order_number': _order_label(lesson),
        }
        row['verified_by'] = (actor.get_full_name() or actor.get_username()) if actor else ''
    return records


def supplement_amounts(statement, available, *, lock=False):
    """Price unclaimed charges using the same owners, service dates and rates as a payroll draft."""
    if not available:
        return {}
    rows = list(period_bookings(statement, lock=lock))
    by_id = {row.pk: row for row in rows}
    groups = {row.reservation_id for row in available}
    claimed = published_reservation_awards(statement.coach.client_id, groups)
    recorded, _, assistance_rates, rules, _, _ = lesson_award_basis(
        rows, statement.coach, statement.period_start, statement.period_end,
    )
    by_group = defaultdict(dict)
    for row in rows:
        if row.reservation_id not in groups:
            continue
        rule = rules[row.pk, row.date]
        for kind in ('specified', 'assistance'):
            for key in lesson_charge_keys(row, kind, recorded):
                if (key, kind) in claimed:
                    continue
                charge_id = charge_entry(row.reservation, kind, 0)['key'] if isinstance(key, int) else key
                if charge_id in by_group[row.reservation_id]:
                    continue
                amount = 0
                if kind == 'specified' and rule and not isinstance(rule, ValueError):
                    amount = rule.specified_fee
                if kind == 'assistance':
                    service, rate_date, _ = assistance_rates[row.pk, key]
                    service_rule = rules[service.pk, rate_date]
                    try:
                        assistance = assistance_pay_rule(service_rule, statement.coach, rate_date)
                    except ValueError:
                        assistance = None
                    if assistance and assistance.assistance_hour_factor > 0:
                        amount = _money(assistance.hourly_rate * assistance.assistance_hour_factor)
                if amount > 0:
                    by_group[row.reservation_id][charge_id] = {
                        'key': charge_id, 'kind': kind, 'amount': amount, 'reservation_id': row.reservation_id,
                    }
    amounts = {}
    for booking in available:
        row = by_id.get(booking.pk)
        rule = rules.get((booking.pk, booking.date))
        hourly = _money(payroll_hours(row) * rule.hourly_rate) if row and rule and not isinstance(rule, ValueError) else None
        amounts[booking.pk] = {
            'hourly_amount': hourly, 'award_options': list(by_group[booking.reservation_id].values()),
        }
    return amounts


@transaction.atomic
def verify_course_supplement(*, source_statement, booking_id, amount, note, actor, award_keys=(), fees_only=False):
    # The same tenant lock protects payroll calculations and serializes aliases of a shared class.
    Client.objects.select_for_update().get(pk=source_statement.coach.client_id)
    statement = PayrollStatement.objects.live().select_for_update().get(pk=source_statement.pk)
    if statement.status not in SETTLED_STATUSES:
        raise ValueError('原薪資期間尚未結算，請沿原草稿流程處理')
    booking = supplement_bookings(statement).filter(pk=booking_id).first()
    if booking is None:
        raise ValueError('這堂課不在此薪資期間，或課程尚未標記完成')
    work_key = supplement_work_key(booking)
    supplements = existing_supplements(statement).select_for_update()

    def submitted_before(rows):
        return next((row for row in rows if row.source_statement_id == statement.pk and row.amount == amount
                     and row.note == note and {award['key'] for award in row.included_awards} == set(award_keys)), None)

    if fees_only:
        if not award_keys:
            raise ValueError('請勾選這次要補的指定費或裝備協助費')
        if work_key not in _hours_settled(statement):
            raise ValueError('本堂還沒有補計紀錄，請先登記本堂補計')
        prefix = f'fees:{booking.pk}:'
        earlier = list(supplements.filter(work_key__startswith=prefix))
        if replay := submitted_before(earlier):
            return replay, False
        work_key = f'{prefix}{len(earlier) + 1}'
    else:
        existing = supplements.filter(work_key=work_key).first()
        if existing:
            if submitted_before([existing]):
                return existing, False
            raise DuplicateCourseSupplement('本堂薪資已有其他補計核對紀錄')
        lines = settled_course_lines(statement)
        kind, key = payroll_course_key(booking)
        posted = lines.filter(booking__reservation__shared_course_class_id=key) if kind == 'class' else lines.filter(booking_id=key)
        if posted.exists() or booking.pk in settled_work([booking], statement.coach.client_id, by_hand=True)[0]:
            raise DuplicateCourseSupplement('本堂已列入結算薪資，不可重複補計')
    included = []
    if award_keys:
        candidates = {item['key']: item for item in supplement_amounts(
            statement, [booking], lock=True,
        )[booking.pk]['award_options']}
        if not set(award_keys).issubset(candidates):
            raise DuplicateCourseSupplement('選取的指定費或裝備協助已計入或歸屬有變，請重新載入並核對')
        included = [candidates[key] for key in sorted(set(award_keys))]
    item = PayrollCourseSupplement.objects.create(
        source_statement=statement, booking_id=booking.pk, work_key=work_key,
        source_order_id=booking.reservation.group_id, included_awards=included,
        amount=amount, note=note, verified_by_id=actor.pk,
    )
    return item, True
