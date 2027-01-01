from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery

from Client.models import Client
from booking.models import Booking, Payment, Reservation, ReservationGroup
from booking.one_time_charges import (
    awaiting_split, payroll_sources, period_charge_candidates, published_charge_records, select_owned_charges,
)
from booking.order_testing import exclude_test_orders

from .models import Coach, CoachPayRule, PayrollLine, PayrollStatement
from .payroll_awards import (
    assistance_service_date, award_line_details, earlier_assistance_lessons, published_reservation_awards,
    reservation_lesson_spans, split_assistance_rate_date,
)
from .payroll_eligibility import (
    SOURCE_KEY, booking_source, class_rosters, course_key as payroll_course_key, period_bookings, settled_work,
)


def _lesson_course_type(booking):
    template = booking.course_template
    return template.course_type if template else booking.reservation.course_type


def discipline_for(booking):
    category = getattr(_lesson_course_type(booking), 'category', None)
    service_type = getattr(category, 'service_type', '')
    category = getattr(category, 'name', '')
    text = f'{category} {booking.course_type} {booking.course_name}'.lower()
    if service_type == 'photo' or '攝影' in text or 'photo' in text:
        return 'photo'
    if '單板' in text or 'snowboard' in text:
        return 'snowboard'
    return 'ski'


def _hours(booking):
    start_minutes = booking.start_time.hour * 60 + booking.start_time.minute
    end_minutes = booking.end_time.hour * 60 + booking.end_time.minute
    return Decimal(max(end_minutes - start_minutes, 0)) / Decimal(60)


def _money(value):
    return int(Decimal(value).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _payroll_template(booking):
    individual = booking.course_template
    if individual and individual.course_type_id != booking.reservation.course_type_id:
        return individual
    return booking.reservation.course_template


def payroll_hours(booking):
    template = _payroll_template(booking)
    if template is not None and template.payroll_hours is not None:
        return template.payroll_hours
    return _hours(booking)


def pay_rule_for(booking, discipline, *, coach=None):
    coach = coach or booking.reservation.preferred_coach
    rules = CoachPayRule.objects.filter(
        coach=coach,
        discipline=discipline,
        is_active=True,
    ).filter(Q(effective_from__isnull=True) | Q(effective_from__lte=booking.date))
    course_type = _lesson_course_type(booking)
    specific = rules.filter(course_type=course_type)
    applicable = specific if course_type and specific.exists() else rules.filter(course_type__isnull=True)
    matches = list(applicable.order_by(F('effective_from').desc(nulls_last=True), 'pk')[:2])
    if len(matches) > 1 and matches[0].effective_from == matches[1].effective_from:
        raise ValueError(f'{coach.name} 的同一工作類型及適用課程有多筆啟用薪資規則，請先停用不適用的規則再結算')
    return matches[0] if matches else None


def pay_rules_by_date(booking_dates, coach):
    rules = list(CoachPayRule.objects.filter(coach=coach, is_active=True).order_by(
        F('effective_from').desc(nulls_last=True), 'pk',
    ))
    result = {}
    unique = {(booking.pk, effective_date): booking for booking, effective_date in booking_dates}
    for key, booking in unique.items():
        discipline = discipline_for(booking)
        course_type = _lesson_course_type(booking)
        _, applicable_date = key
        applicable = [rule for rule in rules if rule.discipline == discipline
                      and (rule.effective_from is None or rule.effective_from <= applicable_date)]
        matches = ([rule for rule in applicable if rule.course_type_id == course_type.pk] if course_type else []) or [
            rule for rule in applicable if rule.course_type_id is None
        ]
        if len(matches) > 1 and matches[0].effective_from == matches[1].effective_from:
            result[key] = ValueError(
                f'{coach.name} 的同一工作類型及適用課程有多筆啟用薪資規則，請先停用不適用的規則再結算',
            )
        else:
            result[key] = matches[0] if matches else None
    return result


def lesson_pay_rules(bookings, coach):
    rules = pay_rules_by_date(((booking, booking.date) for booking in bookings), coach)
    return {booking_id: rule for (booking_id, _), rule in rules.items()}


def _assistance_pay_rule(rules, coach, lesson, rate_date):
    rule = rules[lesson.pk, rate_date]
    if isinstance(rule, ValueError):
        raise rule
    if rule is None:
        raise ValueError(f'{coach.name} 的裝備協助尚未設定薪資規則（{rate_date}），請先設定時薪再結算')
    return rule


def has_payroll_award(reservation, kind):
    return reservation.coach_fee > 0 if kind == 'specified' else bool(reservation.equipment_assistance_time_slot_id)


def lesson_charge_keys(booking, kind, recorded):
    if booking.one_time_charge_allocations is not None and not awaiting_split(booking):
        return recorded.get((booking.pk, kind), ())
    reservation = booking.reservation
    return (reservation.pk,) if has_payroll_award(reservation, kind) else ()


def specified_payroll_fee(booking, rule, used_reservations):
    reservation = booking.reservation
    if reservation.pk in used_reservations or reservation.coach_fee <= 0 or not rule or rule.specified_fee <= 0:
        return 0
    used_reservations.add(reservation.pk)
    return rule.specified_fee


def eligible_referral_coaches(tenant):
    return Coach.objects.filter(client=tenant, user__is_active=True).filter(
        Exists(CoachPayRule.objects.filter(coach_id=OuterRef('pk'), is_active=True)),
    )


def referral_reservations():
    return Reservation.objects.live().exclude(status__in=['cancelled', 'deleted']).exclude(
        shared_course_class__status='cancelled',
    )


def referral_bookings():
    return Booking.objects.live().filter(reservation__in=referral_reservations())


def referral_orders(queryset=None):
    if queryset is None:
        queryset = ReservationGroup.objects.live()
    reservations = referral_reservations().filter(group_id=OuterRef('pk'))
    bookings = referral_bookings().filter(reservation__group_id=OuterRef('pk'))
    return exclude_test_orders(queryset).filter(Exists(reservations)).annotate(
        referral_completion_date=Subquery(bookings.order_by('-date').values('date')[:1]),
        referral_pending=Exists(reservations.exclude(status='completed')),
        referral_import_review=Exists(Payment.objects.live().filter(
            reservation_group_id=OuterRef('pk'), DataJSON__has_key='import_source',
        )),
    )


def coach_referral_orders(coach, campus, period_start, period_end):
    orders = referral_orders()
    if not coach.user_id:
        return orders.none()
    return orders.filter(
        client=coach.client_id, campus=campus, referral_user_id=coach.user_id,
        referral_pending=False, referral_completion_date__range=(period_start, period_end),
    )


def referral_breakdown(group, coach):
    """Use the first live booking of each completed reservation and round each commission."""
    if group.referral_pending or not group.referral_completion_date:
        return []
    if not coach or not coach.user_id or not coach.user.is_active:
        raise ValueError('介紹人須為同租戶且帳號有效的教練，請由財務核對')
    if group.referral_import_review:
        raise ValueError(f'匯入訂單 {group.order_number} 的課程費與加購或指定費須由財務核對')

    lines = []
    seen = set()
    bookings = referral_bookings().filter(reservation__group=group).select_related(
        'reservation__course_type__category',
    ).order_by('date', 'start_time', 'pk')
    for booking in bookings:
        if booking.reservation_id in seen:
            continue
        seen.add(booking.reservation_id)
        rule = pay_rule_for(booking, discipline_for(booking), coach=coach)
        if not rule or not 0 <= rule.referral_percent <= 100:
            raise ValueError(f'{coach.name} 的介紹費比例尚未正確設定（{booking.date}），請先設定介紹教練的薪資規則再結算')
        base = max(booking.reservation.course_fee - booking.reservation.discount_amount, 0)
        lines.append((booking, base, rule.referral_percent, _money(base * rule.referral_percent / 100)))
    return lines


@transaction.atomic
def calculate_payroll_statement(*, coach, campus, period_start, period_end):
    Client.objects.select_for_update().get(pk=campus.client_id)
    # Serialize creation/recalculation for this coach, including overlapping periods.
    coach = Coach.objects.select_for_update().get(pk=coach.pk)
    from booking.order_archive import payroll_draft_restore_batches

    overlaps = list(PayrollStatement.all_objects.filter(
        coach=coach, campus=campus,
        period_start__lte=period_end, period_end__gte=period_start,
    ).exclude(period_start=period_start, period_end=period_end).order_by('pk'))
    ignored = payroll_draft_restore_batches(campus.client_id, overlaps)
    overlap = next((row for row in overlaps if row.pk not in ignored), None)
    if overlap:
        raise ValueError(
            f'此教練已有 {overlap.period_start}～{overlap.period_end} 的薪資單，'
            '結算期間不能重疊；請用相同期間重新計算，或選擇不重疊的日期'
        )
    statement, _ = PayrollStatement.all_objects.select_for_update().get_or_create(
        coach=coach,
        campus=campus,
        period_start=period_start,
        period_end=period_end,
    )
    if statement.is_deleted:
        raise ValueError('此期間已有封存薪資單，須先由平台管理者還原該批次')
    if statement.status != 'draft':
        raise ValueError('已送交確認、已確認或已發放的薪資單不能重新計算')
    bookings = list(period_bookings(statement))
    rosters = class_rosters(bookings, coach.client_id)
    paid_courses, paid_specified, paid_specified_groups = settled_work(bookings, coach.client_id)
    reservation_ids = {row.reservation_id for row in bookings}
    published_awards = published_reservation_awards(coach.client_id, reservation_ids)
    spans = reservation_lesson_spans(reservation_ids)
    cross_month = {key for key, (first, last) in spans.items() if first.replace(day=1) != last.replace(day=1)}
    sources = payroll_sources(bookings)
    claimed = published_charge_records(sources, coach.client_id)
    payable = period_charge_candidates(sources, period_start, period_end)
    recorded = select_owned_charges(sources, claimed, {row.pk for row in bookings}, coach, period_candidates=payable)
    service_anchors = {(row.pk, key): entry['service_booking'] for key, candidates in payable.items()
                       for row, entry in candidates if 'service_booking' in entry}
    earlier_assistance = earlier_assistance_lessons([
        row for row in bookings if row.reservation.equipment_assistance_time_slot_id
        and spans[row.reservation_id][0] < period_start
    ], period_start)
    service_anchors.update({key: row for key, row in earlier_assistance.items()
                            if row.reservation_id in cross_month})
    cross_month_keys = {key for key, candidates in sources.items()
                        if len({(row.date.year, row.date.month) for row, _ in candidates}) > 1}
    assistance_rates = {}
    prior_service_rates = {}
    for booking in bookings:
        slot = booking.reservation.equipment_assistance_time_slot
        for key in lesson_charge_keys(booking, 'assistance', recorded):
            anchor = service_anchors.get((booking.pk, key))
            service_lesson = anchor or booking
            rate_date = service_lesson.date
            if key in sources:
                rate_date = split_assistance_rate_date(rate_date, slot, period_start)
            elif anchor or spans[booking.reservation_id][0] >= period_start:
                rate_date = assistance_service_date(rate_date, slot)
            elif earlier_lesson := earlier_assistance.get((booking.pk, key)):
                # Same-month carryovers keep their existing rate only if the service day earned assistance.
                prior_service_rates[booking.pk, key] = (
                    earlier_lesson, assistance_service_date(earlier_lesson.date, slot),
                )
            assistance_rates[booking.pk, key] = (service_lesson, rate_date)
    rate_lookups = [(row, row.date) for row in bookings]
    rate_lookups.extend(assistance_rates.values())
    rate_lookups.extend(prior_service_rates.values())
    rules = pay_rules_by_date(rate_lookups, coach)
    for booking in bookings:
        discipline = discipline_for(booking)
        rule = rules[booking.pk, booking.date]
        if isinstance(rule, ValueError):
            raise rule
        if not rule:
            raise ValueError(f'{coach.name} 的 {discipline} 課程尚未設定薪資規則（{booking.date}），請先設定時薪再結算')
        if not 0 <= rule.referral_percent <= 100 or rule.assistance_hour_factor < 0:
            raise ValueError(f'{coach.name} 的薪資規則有不合法的介紹費百分比或裝備協助時數，請先編輯原規則再結算')
    published_referrals = PayrollLine.all_objects.filter(
        is_deleted=False, line_type='referral', statement__is_deleted=False,
        statement__campus=campus, statement__coach__client_id=coach.client_id,
        booking__reservation__group_id=OuterRef('pk'),
    ).exclude(statement__status='draft')
    referrals = []
    # MySQL can repeat an order when the EXISTS and NOT EXISTS filters use semijoin optimization.
    for group in coach_referral_orders(coach, campus, period_start, period_end).filter(
        ~Exists(published_referrals), referral_import_review=False,
    ).distinct():
        details = referral_breakdown(group, coach)
        if any(percent > 0 for _, _, percent, _ in details):
            referrals.extend((group, *line) for line in details)
    statement.lines.exclude(line_type='adjustment').delete()

    totals = {'course': 0, 'specified': 0, 'referral': 0, 'assistance': 0, 'allowance': 0}

    used_allowance_rules = set()
    used_specified_reservations = paid_specified_groups | {
        key for key, kind in published_awards if kind == 'specified'
    }
    used_assistance_reservations = {key for key, kind in published_awards if kind == 'assistance'}
    used_courses = set()
    for booking in bookings:
        discipline = discipline_for(booking)
        rule = rules[booking.pk, booking.date]
        hours = payroll_hours(booking)
        payroll_template = _payroll_template(booking)
        course_total = _money(hours * rule.hourly_rate)
        reservation = booking.reservation
        course_key = payroll_course_key(booking)
        if course_key not in used_courses and booking.pk not in paid_courses:
            PayrollLine.objects.create(
                statement=statement, booking=booking, line_type='course',
                description=f'{booking.date} {booking.course_name} {discipline}',
                quantity=hours, unit_amount=rule.hourly_rate, total_amount=course_total,
                metadata={'discipline': discipline, 'certification_level': rule.certification_level,
                          'scheduled_hours': str(_hours(booking)),
                          'payroll_hours_source': 'template' if payroll_template and payroll_template.payroll_hours is not None else 'schedule',
                          SOURCE_KEY: booking_source(booking, rosters)},
            )
            totals['course'] += course_total
            used_courses.add(course_key)
        for key in lesson_charge_keys(booking, 'specified', recorded):
            if booking.pk in paid_specified or key in used_specified_reservations or rule.specified_fee <= 0:
                continue
            specified_fee = rule.specified_fee
            description, dates = award_line_details(booking, 'specified',
                                                    dated=reservation.pk in cross_month or key in cross_month_keys)
            PayrollLine.objects.create(
                statement=statement, booking=booking, line_type='specified', description=description,
                quantity=1, unit_amount=specified_fee, total_amount=specified_fee,
                metadata={'discipline': discipline, **_charge_metadata(booking, key), **dates,
                          SOURCE_KEY: booking_source(booking, rosters)},
            )
            totals['specified'] += specified_fee
            used_specified_reservations.add(key)

        for assistance_key in lesson_charge_keys(booking, 'assistance', recorded):
            if assistance_key in used_assistance_reservations:
                continue
            prior_service = prior_service_rates.get((booking.pk, assistance_key))
            if prior_service and _assistance_pay_rule(rules, coach, *prior_service).assistance_hour_factor <= 0:
                used_assistance_reservations.add(assistance_key)
                continue
            anchor = service_anchors.get((booking.pk, assistance_key))
            assistance_rule = _assistance_pay_rule(rules, coach, *assistance_rates[booking.pk, assistance_key])
            if assistance_key in sources or anchor or spans[reservation.pk][0] >= period_start:
                # The service day decides the award. A later lesson cannot generate pay for it.
                used_assistance_reservations.add(assistance_key)
            if assistance_rule.assistance_hour_factor <= 0:
                continue
            assistance_pay = _money(assistance_rule.hourly_rate * assistance_rule.assistance_hour_factor)
            dated = bool(anchor) or reservation.pk in cross_month or assistance_key in cross_month_keys
            if assistance_pay <= 0 and anchor:
                continue
            description, dates = award_line_details(booking, 'assistance',
                dated=dated,
                service_lesson_date=anchor.date if anchor else None, assistance_slot=reservation.equipment_assistance_time_slot)
            PayrollLine.objects.create(
                statement=statement, booking=booking, line_type='assistance', description=description,
                quantity=assistance_rule.assistance_hour_factor, unit_amount=assistance_rule.hourly_rate, total_amount=assistance_pay,
                metadata={**_charge_metadata(booking, assistance_key), **dates},
            )
            totals['assistance'] += assistance_pay
            used_assistance_reservations.add(assistance_key)

        allowance_scope = (rule.discipline, rule.course_type_id)
        if rule.supervisor_allowance and booking.pk not in paid_courses and allowance_scope not in used_allowance_rules:
            PayrollLine.objects.create(
                statement=statement, line_type='allowance', description='當期主管加給',
                quantity=1, unit_amount=rule.supervisor_allowance, total_amount=rule.supervisor_allowance,
            )
            totals['allowance'] += rule.supervisor_allowance
            used_allowance_rules.add(allowance_scope)

    for group, booking, base, percent, commission in referrals:
        PayrollLine.objects.create(
            statement=statement, booking=booking, line_type='referral', description='介紹訂單抽成',
            quantity=percent, unit_amount=base, total_amount=commission,
            metadata={
                'referral_user_id': coach.user_id, 'referral_name': coach.name or coach.user.get_username(),
                'referral_completion_date': group.referral_completion_date.isoformat(),
                'booking_date': booking.date.isoformat(), 'course_name': booking.course_name,
                'discipline': discipline_for(booking),
            },
        )
        totals['referral'] += commission

    statement.course_pay = totals['course']
    statement.specified_fees = totals['specified']
    statement.referral_commission = totals['referral']
    statement.assistance_pay = totals['assistance']
    statement.supervisor_allowance = totals['allowance']
    statement.adjustment = sum(statement.lines.filter(line_type='adjustment').values_list('total_amount', flat=True))
    statement.total_amount = sum(totals.values()) + statement.adjustment
    if statement.total_amount < 0:
        raise ValueError('既有手動扣款超過重新計算後的薪資，請先核對')
    statement.save()
    return statement


def _charge_metadata(booking, key):
    if isinstance(key, int):
        return {}
    return {'charge_key': key, 'charge_order_id': booking.reservation.group_id}


@transaction.atomic
def add_payroll_adjustment(*, statement, description, amount):
    statement = PayrollStatement.objects.live().select_for_update().get(pk=statement.pk)
    if statement.status != 'draft':
        raise ValueError('僅草稿薪資單可新增手動項目')
    description, amount = _adjustment_values(description, amount)
    if statement.total_amount + amount < 0:
        raise ValueError('調整後應付薪資不可小於 0')
    line = PayrollLine.objects.create(
        statement=statement, line_type='adjustment', description=description,
        quantity=1, unit_amount=amount, total_amount=amount,
    )
    statement.adjustment += amount
    statement.total_amount += amount
    statement.save(update_fields=['adjustment', 'total_amount', 'updated_at'])
    return line


def _adjustment_values(description, amount):
    description = str(description).strip()
    if not description or len(description) > 200:
        raise ValueError('請填寫 200 字以內的項目說明')
    try:
        raw_amount = amount
        amount = int(raw_amount)
    except (TypeError, ValueError):
        raise ValueError('金額須為整數')
    if isinstance(raw_amount, bool) or str(amount) != str(raw_amount).strip():
        raise ValueError('金額須為整數')
    if amount == 0 or abs(amount) > 10000000:
        raise ValueError('金額須介於 -1000 萬至 1000 萬，且不可為 0')
    return description, amount


@transaction.atomic
def change_payroll_adjustment(*, statement, line_id, description='', amount=None, delete=False):
    statement = PayrollStatement.objects.live().select_for_update().get(pk=statement.pk)
    if statement.status != 'draft':
        raise ValueError('僅草稿薪資單可修改或刪除手動項目')
    line = statement.lines.filter(pk=line_id, line_type='adjustment').first()
    if not line:
        raise ValueError('此薪資單找不到可修改的手動項目')
    if delete:
        new_amount = 0
    else:
        description, new_amount = _adjustment_values(description, amount)
    difference = new_amount - line.total_amount
    if statement.total_amount + difference < 0:
        raise ValueError('調整後應付薪資不可小於 0')
    if delete:
        line.delete()
    else:
        line.description = description
        line.unit_amount = line.total_amount = new_amount
        line.save(update_fields=['description', 'unit_amount', 'total_amount'])
    statement.adjustment += difference
    statement.total_amount += difference
    statement.save(update_fields=['adjustment', 'total_amount', 'updated_at'])
    return statement
