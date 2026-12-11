"""Order scheduling fallbacks using the scheduler's coach and occupancy rules."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from itertools import groupby
from time import monotonic

from django.db import OperationalError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from Client.models import Client
from Coach.models import Coach

from . import scheduler
from .assessment import UNSUBMITTED_COACH_DRAFT
from .capacity import coach_occupancy_bookings, held_coach_slots
from .models import Booking, CourseEvaluation, MemberDetail, OrderDiscountUsage, Reservation, ReservationGroup
from .operations import record_order_revision
from .season_fairness import load_season_fairness
from .schedule_publication import (
    TAIPEI, initial_publication_deadline, movable_assignments, photo_lessons, with_course_history,
)


MAX_MOVES_PER_DAY = 3
SECONDS_PER_DAY = 2
MAX_SECONDS = 10
ADJACENT_MINUTES = 60


class ReoptimizationTimedOut(Exception):
    pass


def _deadline_check(deadline):
    def check():
        if monotonic() >= deadline:
            raise ReoptimizationTimedOut

    return check


@dataclass
class CoursePart:
    reservation: Reservation
    bookings: list
    coaches: list
    existing: bool = False

    def __post_init__(self):
        self.slots = [(b.date, b.start_time, b.end_time) for b in self.bookings]
        self.days = {b.date for b in self.bookings}
        self.minutes = {} if self.reservation.group.is_test else scheduler._weekly_lesson_minutes(self.bookings)


def _reservations(ids):
    return Reservation.objects.live().filter(pk__in=ids).select_related(
        'group', 'resort', 'course_type', 'course_template', 'preferred_coach',
    ).order_by('pk')


def _bookings(ids):
    result = defaultdict(list)
    for row in Booking.objects.live().filter(reservation_id__in=ids).select_related(
        'course_template',
    ).order_by('date', 'start_time', 'pk'):
        result[row.reservation_id].append(row)
    return result


def _candidate_coaches(reservation, bookings, check, *, existing=False, selected_id=None):
    check()
    if not reservation.resort_id or scheduler.bookings_overlap(bookings):
        return []
    rejected_ids = list(reservation.rejected_coaches.values_list('pk', flat=True))
    templates = {b.course_template or reservation.course_template for b in bookings}
    if not templates:
        return []
    primary = min(templates, key=lambda template: (template is None, template.pk if template else 0))
    candidates = scheduler.get_feasible_coaches(
        reservation.language, reservation.resort, primary.course_type_id if primary else reservation.course_type_id,
        reservation.max_ability_level,
        rejected_coach_ids=rejected_ids, course_template=primary,
        automatic_only=not reservation.is_preferred_coach,
        coach_ids=[selected_id] if selected_id is not None else None,
        check=check,
    )
    covering_ids = scheduler.coaches_covering_bookings(bookings, [coach.pk for coach in candidates], check=check)
    result = []
    for coach in candidates:
        check()
        if coach.pk not in covering_ids:
            continue
        if reservation.is_preferred_coach and coach.pk != reservation.preferred_coach_id:
            continue
        if existing and coach.availability_status != 'active':
            continue
        if scheduler.coach_matches_booking_templates(coach, reservation, bookings, qualified_template=primary):
            result.append(coach)
    return result


def _daily_parts(reservation, bookings, indivisible):
    if reservation.is_preferred_coach or reservation.shared_course_class_id or reservation.pk in indivisible:
        return [bookings]
    parts = []
    for _, lessons in groupby(bookings, key=lambda booking: booking.date):
        same_day = list(lessons)
        if (len(same_day) == 2 and same_day[0].start_time < time(12) <= same_day[1].start_time
                and same_day[0].end_time <= same_day[1].start_time):
            parts.extend([lesson] for lesson in same_day)
        else:
            parts.append(same_day)
    return parts


def _new_parts(reservations, bookings, check):
    check()
    indivisible = set(with_course_history(_reservations(bookings)).values_list('pk', flat=True))
    parts = []
    for reservation in reservations:
        for lessons in _daily_parts(reservation, bookings[reservation.pk], indivisible):
            parts.append(CoursePart(reservation, lessons, _candidate_coaches(reservation, lessons, check)))
    return parts


def _nearby_assignments(parts, tenant_id, input_ids, check):
    check()
    parts = [part for part in parts if not part.reservation.shared_course_class_id]
    coaches = {coach.pk for part in parts for coach in part.coaches}
    days = {day for part in parts for day in part.days}
    nearby = Q(date__in=days, reservation__preferred_coach_id__in=coaches)
    gap = timedelta(minutes=ADJACENT_MINUTES)
    for part in parts:
        for day, start, end in part.slots:
            check()
            earliest = max(datetime.combine(day, time.min), datetime.combine(day, start) - gap)
            latest = min(datetime.combine(day, time.max), datetime.combine(day, end) + gap)
            nearby |= Q(date=day, end_time__gte=earliest.time(), start_time__lte=latest.time())
    rows = coach_occupancy_bookings().filter(
        nearby, date__in=days, is_scheduled=True,
        reservation__group__client_id=tenant_id,
        reservation__group__is_test__in={part.reservation.group.is_test for part in parts},
        reservation_id__in=movable_assignments().exclude(pk__in=input_ids).values('pk'),
    )
    ids = set(rows.values_list('reservation_id', flat=True).distinct())
    check()
    bookings = _bookings(ids)
    result = []
    for reservation in _reservations(ids):
        check()
        lessons = bookings[reservation.pk]
        coaches = _candidate_coaches(reservation, lessons, check, existing=True)
        # The current assignment is a valid unchanged choice even after later
        # changes to leave, qualifications or the coach's auto-assignment switch.
        current = reservation.preferred_coach
        result.append(CoursePart(reservation, lessons, [current] + [c for c in coaches if c != current], True))
    return result


def _occupancy(parts, tenant_id, check):
    check()
    dates = {day for part in parts for day in part.days}
    coach_ids = {coach.pk for part in parts for coach in part.coaches}
    busy = defaultdict(list)
    occupied = coach_occupancy_bookings(coach_ids).filter(date__in=dates).exclude(
        reservation_id__in={part.reservation.pk for part in parts},
    ).values_list('reservation__preferred_coach_id', 'date', 'start_time', 'end_time')
    for coach_id, day, start, end in occupied.iterator():
        check()
        busy[coach_id].append((day, start, end))
    for coach_id, slot in held_coach_slots(client_id=tenant_id, dates=dates):
        check()
        if coach_id in coach_ids:
            busy[coach_id].append(slot)
    return busy


def _has_conflict(part, coach_id, busy):
    return any(scheduler.is_conflict(*slot, busy[coach_id]) for slot in part.slots)


def _continuity_pairs(parts):
    pairs = defaultdict(list)
    by_order = defaultdict(list)
    for index, part in enumerate(parts):
        if not part.existing and not part.reservation.shared_course_class_id:
            by_order[part.reservation.group_id].append(index)
    for indices in by_order.values():
        indices.sort(key=lambda index: parts[index].slots[0])
        for first, second in zip(indices, indices[1:]):
            left, right = parts[first], parts[second]
            # Overlapping parts always switch coaches. Their constant cost
            # would delay pruning until the search had assigned both parts.
            if ((min(right.days) - max(left.days)).days <= 1
                    and not scheduler.bookings_overlap(left.bookings + right.bookings)):
                # Resort selections are fixed by the order. Preserve continuity
                # of coach and resort first when both days are at the same resort.
                same_resort = left.reservation.resort_id == right.reservation.resort_id
                pairs[first].append((second, same_resort))
                pairs[second].append((first, same_resort))
    return pairs


def _solve(parts, tenant_id, new_days, check):
    busy = _occupancy(parts, tenant_id, check)
    choices = []
    for part in parts:
        available = []
        for coach in part.coaches:
            check()
            if not _has_conflict(part, coach.pk, busy):
                available.append(coach)
        if not available:
            return None
        choices.append(available)
    check()
    load = scheduler._weekly_coach_load(
        {coach.pk for candidates in choices for coach in candidates},
        {week for part in parts for week in part.minutes},
        exclude_ids={part.reservation.pk for part in parts},
    )
    check()
    new_parts = [part for part in parts if not part.existing]
    run = defaultdict(list)
    for part in new_parts:
        run[part.reservation.pk].extend(part.bookings)
    fairness = load_season_fairness(
        tenant_id, {coach.pk for candidates in choices for coach in candidates}, run,
        designated_ids={part.reservation.pk for part in new_parts if part.reservation.is_preferred_coach},
    )
    ranks = [fairness.rank(candidates, part.bookings) for part, candidates in zip(parts, choices)]
    check()
    pairs = _continuity_pairs(parts)
    order = sorted(range(len(parts)), key=lambda index: (len(choices[index]), parts[index].existing))
    assignments = {}
    moved_by_day = defaultdict(int)
    best = best_score = None

    def assignment_cost(index, coach):
        check()
        return scheduler._weekly_assignment_cost(coach.pk, parts[index].minutes, load)

    def over_band(index, coach_id):
        return ranks[index].get(coach_id, (1,))[0] > 0

    def counted_switches(index, coach):
        # A switch is excused only when keeping one coach on both parts would use a
        # coach above the season band (or one that cannot take the other part).
        return [same_resort for other, same_resort in pairs[index]
                if other in assignments and assignments[other].pk != coach.pk
                and not (over_band(index, assignments[other].pk) and over_band(other, coach.pk))]

    def search(depth, moves, switches, resort_switches, pending, season, share, workload):
        nonlocal best, best_score
        check()
        score = (moves, switches, resort_switches, pending, season, share, workload)
        if best_score is not None:
            if score >= best_score:
                return
            if score[:6] == best_score[:6]:
                remaining_cost = sum(min(
                    assignment_cost(index, coach) for coach in choices[index]
                ) for index in order[depth:])
                if workload + remaining_cost >= best_score[6]:
                    return
        if depth == len(order):
            best, best_score = assignments.copy(), score
            return
        index = order[depth]
        part = parts[index]
        move_days = part.days & new_days
        ranked = sorted(choices[index], key=lambda coach: (
            part.existing and part.reservation.preferred_coach_id != coach.pk,
            len(counted_switches(index, coach)),
            coach.availability_status == 'passive',
            *ranks[index][coach.pk],
            assignment_cost(index, coach),
        ))
        for coach in ranked:
            check()
            moved = part.existing and coach.pk != part.reservation.preferred_coach_id
            if moved and (moves >= MAX_MOVES_PER_DAY * len(new_days) or any(
                moved_by_day[day] >= MAX_MOVES_PER_DAY for day in move_days
            )):
                continue
            if _has_conflict(part, coach.pk, busy):
                continue
            switches_here = counted_switches(index, coach)
            cost = scheduler._weekly_assignment_cost(coach.pk, part.minutes, load)
            for week, minutes in part.minutes.items():
                load[coach.pk, week] += minutes
            for day in move_days:
                moved_by_day[day] += moved
            busy[coach.pk].extend(part.slots)
            assignments[index] = coach
            band, share_penalty = ranks[index][coach.pk]
            search(depth + 1, moves + moved, switches + len(switches_here),
                   resort_switches + sum(switches_here), pending + (coach.availability_status == 'passive'),
                   season + band, share + share_penalty, workload + cost)
            del assignments[index]
            del busy[coach.pk][-len(part.slots):]
            for day in move_days:
                moved_by_day[day] -= moved
            for week, minutes in part.minutes.items():
                load[coach.pk, week] -= minutes

    try:
        search(0, 0, 0, 0, 0, 0, 0, 0)
    except ReoptimizationTimedOut:
        if best is None:
            raise
    return best


def _lock_rows(model, ids, *, nowait=False):
    list(model.objects.filter(pk__in=ids).order_by('pk').select_for_update(
        nowait=nowait and connection.features.has_select_for_update_nowait,
    ).values_list('pk', flat=True))


def _recheck(parts, solution, tenant_id, check, *, nowait=False):
    """Re-read rows in a stable order before writing any part of the solution."""
    check()
    reservation_ids = {part.reservation.pk for part in parts}
    group_ids = {part.reservation.group_id for part in parts}
    booking_ids = {b.pk for part in parts for b in part.bookings}
    coach_ids = {coach.pk for coach in solution.values()}
    for model, ids in ((ReservationGroup, group_ids), (Reservation, reservation_ids),
                       (Booking, booking_ids), (Coach, coach_ids)):
        check()
        _lock_rows(model, ids, nowait=nowait)
    check()
    current = {row.pk: row for row in _reservations(reservation_ids)}
    bookings = _bookings(reservation_ids)
    moved_ids = {part.reservation.pk for index, part in enumerate(parts)
                 if part.existing and part.reservation.preferred_coach_id != solution[index].pk}
    movable_ids = set(movable_assignments().filter(pk__in=moved_ids).values_list('pk', flat=True))
    if movable_ids != moved_ids or set(current) != reservation_ids:
        return False
    if booking_ids != {b.pk for lessons in bookings.values() for b in lessons}:
        return False
    current_bookings = {b.pk: b for lessons in bookings.values() for b in lessons}
    busy = _occupancy(parts, tenant_id, check)
    for index, part in enumerate(parts):
        check()
        original = part.reservation
        row = current[original.pk]
        if (row.status, row.preferred_coach_id, row.is_preferred_coach, row.scheduling_locked) != (
            original.status, original.preferred_coach_id, original.is_preferred_coach, original.scheduling_locked,
        ):
            return False
        refreshed = [current_bookings[b.pk] for b in part.bookings]
        if part.slots != [(b.date, b.start_time, b.end_time) for b in refreshed]:
            return False
        coach_id = solution[index].pk
        if _has_conflict(part, coach_id, busy):
            return False
        if (not part.existing or original.pk in moved_ids) and coach_id not in {
            coach.pk for coach in _candidate_coaches(row, refreshed, check, existing=part.existing,
                                                     selected_id=coach_id)
        }:
            return False
        busy[coach_id].extend(part.slots)
    check()
    return True


def _check_same_coach_assignments(reservations, bookings, tenant_id, check):
    if any(not row.preferred_coach_id or not bookings[row.pk] for row in reservations):
        return False
    _lock_rows(Coach, {row.preferred_coach_id for row in reservations})
    parts = [CoursePart(row, bookings[row.pk], [row.preferred_coach]) for row in reservations]
    busy = _occupancy(parts, tenant_id, check)
    for part in parts:
        check()
        row = part.reservation
        coach_id = row.preferred_coach_id
        if not _candidate_coaches(row, part.bookings, check, selected_id=coach_id):
            return False
        if _has_conflict(part, coach_id, busy):
            return False
        busy[coach_id].extend(part.slots)
    return True


def _reservation_fields(instance):
    return {field.attname: getattr(instance, field.attname) for field in instance._meta.concrete_fields
            if not field.primary_key and not getattr(field, 'auto_now_add', False)}


def _allocate(total, weights):
    """Integer shares with no lost rounding remainder."""
    denominator = sum(weights)
    if not denominator:
        weights, denominator = [1] * len(weights), len(weights)
    amounts = []
    accumulated = paid = 0
    for weight in weights:
        accumulated += weight
        through_here = total * accumulated // denominator
        amounts.append(through_here - paid)
        paid = through_here
    return amounts


def _split_prices(reservation, segments):
    counts = [len(bookings) for _, bookings in segments]
    prices = {}
    for field, snapshot_key in [('course_fee', 'course'), ('coach_fee', 'coach'), ('language_fee', 'language')]:
        total = getattr(reservation, field)
        snapshots = [sum((b.fee_snapshot or {}).get(snapshot_key) or 0 for b in bookings) for _, bookings in segments]
        prices[field] = snapshots if sum(snapshots) == total else _allocate(total, snapshots if sum(snapshots) else counts)
    prices['equipment_rental_fee'] = [reservation.equipment_rental_fee] + [0] * (len(segments) - 1)
    prices['addon_fee'] = [reservation.addon_fee] + [None] * (len(segments) - 1)
    gross = [sum(value or 0 for value in amounts) for amounts in zip(*prices.values())]
    prices['total_fee'] = gross if sum(gross) == reservation.total_fee else _allocate(reservation.total_fee, gross)
    prices['discount_amount'] = _allocate(reservation.discount_amount, prices['total_fee'])
    net = [max(0, total - discount) for total, discount in zip(prices['total_fee'], prices['discount_amount'])]
    prices['payment_amount'] = net if sum(net) == reservation.payment_amount else _allocate(reservation.payment_amount, net)
    return [{field: amounts[index] for field, amounts in prices.items()} for index in range(len(segments))]


def _assign_new(reservation, segments, now, new_order):
    prices = _split_prices(reservation, segments) if len(segments) > 1 else [{}]
    split_ids = []
    original_fields = _reservation_fields(reservation) if len(segments) > 1 else None
    members = list(reservation.members.live()) if original_fields else []
    rejected_ids = list(reservation.rejected_coaches.values_list('pk', flat=True)) if original_fields else []
    discounts = list(OrderDiscountUsage.objects.filter(reservation=reservation).values_list(
        'rule_id', 'checkout_key',
    )) if original_fields else []
    for index, ((coach, bookings), price) in enumerate(zip(segments, prices)):
        booking_ids = [booking.pk for booking in bookings]
        drafts = CourseEvaluation.objects.filter(UNSUBMITTED_COACH_DRAFT, booking_id__in=booking_ids)
        row = reservation
        fields = dict(price)
        if original_fields:
            templates = [b.course_template for b in bookings if b.course_template_id]
            if templates:
                representative = max(templates, key=lambda template: (
                    scheduler._price_level_rank(template.minimum_coach_price_level), template.duration_hours, template.pk,
                ))
                fields.update(course_template_id=representative.pk, course_type_id=representative.course_type_id)
            if index:
                fields.update(equipment_assistance_time_slot_id=None, equipment_assistance_time_label='')
                row = Reservation(**original_fields)
        status = scheduler._assignment_status_for_coach(coach)
        fields.update(preferred_coach_id=coach.pk, status=status, assignment_unpublished_until=(
            initial_publication_deadline(row, bookings, coach, now, status=status) if new_order else None
        ))
        if index:
            for field, value in fields.items():
                setattr(row, field, value)
            # MySQL does not populate the primary key on bulk-created rows.
            row.save(force_insert=True, recalculate_fees=False)
            copies = [MemberDetail(**{**_reservation_fields(member), 'reservation_id': row.pk}) for member in members]
            if not new_order and drafts.exists():
                # Keep drafts attached to the same lesson and the corresponding place in the new group.
                for member, copy in zip(members, copies):
                    copy.save(force_insert=True)
                    drafts.filter(member=member).update(member=copy, coach=coach)
            else:
                MemberDetail.objects.bulk_create(copies)
            if rejected_ids:
                row.rejected_coaches.set(rejected_ids)
            OrderDiscountUsage.objects.bulk_create([
                OrderDiscountUsage(reservation=row, rule_id=rule_id, checkout_key=checkout_key)
                for rule_id, checkout_key in discounts
            ])
            split_ids.append(row.pk)
        else:
            Reservation.objects.filter(pk=row.pk).update(**fields)
            if not new_order:
                drafts.exclude(coach=coach).update(coach=coach)
        Booking.objects.filter(pk__in=booking_ids).update(reservation_id=row.pk, is_scheduled=True)
    return split_ids


def _apply_solution(parts, solution, new_order, check):
    new = defaultdict(list)
    moved = defaultdict(list)
    now = timezone.now()
    for index, part in enumerate(parts):
        check()
        row, coach = part.reservation, solution[index]
        if not part.existing:
            new[row.pk].append((row, coach, part.bookings))
        elif row.preferred_coach_id != coach.pk:
            fields = {'preferred_coach_id': coach.pk}
            if coach.schedule_visibility == 'full':
                fields['assignment_unpublished_until'] = None
            Reservation.objects.filter(pk=row.pk).update(**fields)
            CourseEvaluation.objects.filter(
                UNSUBMITTED_COACH_DRAFT, booking__reservation=row,
            ).update(coach=coach)
            moved[row.group_id].append(row.pk)
    split_ids = {}
    for row_id, assigned in new.items():
        check()
        assigned.sort(key=lambda item: (item[2][0].date, item[2][0].start_time))
        segments = [(coach, [b for _, _, bookings in group for b in bookings])
                    for coach, group in groupby(assigned, key=lambda item: item[1])]
        added = _assign_new(assigned[0][0], segments, now, new_order)
        if added:
            split_ids[row_id] = added
    for group_id, ids in sorted(moved.items()):
        check()
        group = ReservationGroup.objects.get(pk=group_id)
        record_order_revision(group, reason='自動排課調整尚未公布的教練指派',
                              displaced_reservation_ids=ids)
    check()
    affected = set(new) | {pk for ids in split_ids.values() for pk in ids}
    return {
        'split_reservation_ids': split_ids,
        'displaced_reservation_ids': sorted(pk for ids in moved.values() for pk in ids),
        'pending_coach_confirmation_reservation_ids': list(Reservation.objects.filter(
            pk__in=affected, status='pending_coach_confirmation',
        ).values_list('pk', flat=True)),
    }


@transaction.atomic
def _assign_unsplit(active, bookings, tenant_id, new_order, check, *,
                    keep_group_coach=False, prefer_continuity=False):
    success, report = scheduler._assign_same_coach(
        active, keep_group_coach=keep_group_coach, prefer_continuity=prefer_continuity, check=check,
    )
    if success and tenant_id is not None:
        success = _check_same_coach_assignments(active, bookings, tenant_id, check)
        if not success:
            report = {'error': '教練或占位狀態已變更，請重新排課', 'reservation_id': active[0].pk}
    if success and new_order:
        now = timezone.now()
        for row in active:
            check()
            if row.preferred_coach_id:
                unpublished_until = initial_publication_deadline(
                    row, bookings[row.pk], row.preferred_coach, now, status=row.status,
                )
                if unpublished_until:
                    Reservation.objects.filter(pk=row.pk).update(assignment_unpublished_until=unpublished_until)
    check()
    if not success:
        transaction.set_rollback(True)
    return success, report


def _assign_in_phases(active, bookings, tenant_id, requested, days, new_order, started_at, seconds):
    # Absolute cutoffs keep a failed stage from spending the next stage's time.
    # Candidate search stops earlier still, leaving time to recheck and write a complete plan.
    split_deadline = started_at + seconds * 0.55
    nearby_deadline = started_at + seconds * 0.75
    write_reserve = min(0.25, seconds * 0.10)
    by_order = defaultdict(list)
    for row in active:
        by_order[row.group_id].extend(bookings[row.pk])
    timeout_report = None
    first_report = None
    if not any(scheduler.bookings_overlap(lessons) for lessons in by_order.values()):
        try:
            success, first_report = _assign_unsplit(
                active, bookings, tenant_id, new_order, _deadline_check(started_at + seconds * 0.25),
                keep_group_coach=True,
            )
            if success:
                return True, first_report
        except ReoptimizationTimedOut:
            timeout_report = {'error': '自動排課逾時，請由行政安排', 'reservation_id': active[0].pk}
        # The failed attempt may have mutated its ORM instances before rolling back.
        active = list(_reservations(row.pk for row in active))

    new_parts = None
    try:
        with transaction.atomic():
            search_check = _deadline_check(split_deadline - write_reserve)
            write_check = _deadline_check(split_deadline)
            new_parts = _new_parts(active, bookings, search_check)
            solution = _solve(new_parts, tenant_id, days, search_check)
            if solution is not None and _recheck(new_parts, solution, tenant_id, write_check):
                report = _apply_solution(new_parts, solution, new_order, write_check)
                write_check()
                return True, report
    except ReoptimizationTimedOut:
        timeout_report = {'error': '拆分排課逾時，請由行政安排', 'reservation_id': active[0].pk}

    try:
        with transaction.atomic():
            search_check = _deadline_check(nearby_deadline - write_reserve)
            write_check = _deadline_check(nearby_deadline)
            if new_parts is None:
                new_parts = _new_parts(active, bookings, search_check)
            parts = new_parts + _nearby_assignments(new_parts, tenant_id, requested, search_check)
            solution = _solve(parts, tenant_id, days, search_check) if len(parts) > len(new_parts) else None
            if solution is not None and _recheck(parts, solution, tenant_id, write_check, nowait=True):
                report = _apply_solution(parts, solution, new_order, write_check)
                moved = set(report['displaced_reservation_ids'])
                if any(part.reservation.pk in moved and part.reservation.assignment_unpublished_until <= timezone.now()
                       for part in parts if part.existing):
                    raise ReoptimizationTimedOut
                write_check()
                return True, report
    except ReoptimizationTimedOut:
        timeout_report = {'error': '緊鄰重排逾時，請由行政安排', 'reservation_id': active[0].pk}
    except OperationalError as exc:
        if connection.vendor != 'mysql' or exc.args[0] != 3572:
            raise
        timeout_report = {'error': '其他作業正在更新鄰近課程，請由行政安排', 'reservation_id': active[0].pk}

    # Try the original whole-reservation assignment with continuity preference.
    # Use fresh instances in case applying an earlier plan rolled back.
    active = list(_reservations(row.pk for row in active))
    try:
        success, report = _assign_unsplit(
            active, bookings, tenant_id, new_order, _deadline_check(started_at + seconds),
            prefer_continuity=True,
        )
    except ReoptimizationTimedOut:
        report = {'error': '自動排課逾時，請由行政安排', 'reservation_id': active[0].pk}
        success = False
        timeout_report = timeout_report or report
    if success:
        return True, report
    failure = first_report or report
    if timeout_report:
        failure = {**timeout_report, **failure, 'error': timeout_report['error']}
    return False, failure


@transaction.atomic
def assign_order(reservations, *, new_order, fallback):
    started_at = monotonic()
    requested = {row.pk: row for row in reservations}
    tenants = set(Reservation.objects.live().filter(pk__in=requested).values_list('group__client_id', flat=True))
    _lock_rows(Client, tenants - {None})
    group_ids = Reservation.objects.live().filter(pk__in=requested).values_list('group_id', flat=True)
    _lock_rows(ReservationGroup, set(group_ids))
    _lock_rows(Reservation, requested)
    photo_ids = set(Booking.objects.live().filter(reservation_id__in=requested).filter(photo_lessons())
                    .values_list('reservation_id', flat=True))
    if new_order:
        Reservation.objects.filter(pk__in=photo_ids, status='created', preferred_coach_id__isnull=True).update(
            status='manual_assignment_needed',
        )
    active = list(_reservations(requested).filter(status='created').exclude(pk__in=photo_ids).filter(
        Q(scheduling_locked=False) | Q(is_preferred_coach=True),
    ))
    if not active:
        return True, {}
    bookings = _bookings([row.pk for row in active])
    _lock_rows(Booking, {b.pk for lessons in bookings.values() for b in lessons})
    bookings = _bookings([row.pk for row in active])
    days = {b.date for lessons in bookings.values() for b in lessons}
    seconds = min(MAX_SECONDS, SECONDS_PER_DAY * len(days))
    tenant_id = next(iter(tenants)) if len(tenants) == 1 else None
    if fallback and tenant_id is not None and all(bookings[row.pk] for row in active):
        success, report = _assign_in_phases(active, bookings, tenant_id, requested, days, new_order, started_at, seconds)
    else:
        try:
            success, report = _assign_unsplit(
                active, bookings, tenant_id, new_order, _deadline_check(started_at + seconds),
                keep_group_coach=fallback,
            )
        except ReoptimizationTimedOut:
            return False, {'error': '自動排課逾時，請由行政安排', 'reservation_id': active[0].pk}
    if success:
        for row in active:
            requested[row.pk].refresh_from_db()
    return success, report
