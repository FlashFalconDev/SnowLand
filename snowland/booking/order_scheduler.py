"""Order scheduling fallbacks using the scheduler's coach and occupancy rules.

規則 1A（小陌 2026-12-11）：同一張訂單全程盡量同一位教練；真的必須換時最多換一次，不可 A→B→A；
同一天上午、下午必須同一位教練。這是硬限制，公平分配（season_fairness）只在符合它的候選裡挑。
規則 2A：新單排不進去時，寧可把這張新單拆給別的教練，也不挪動其他客人已排定或已確定的課，
所以這裡不再有「打散重排附近自動課」。
"""

from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from time import monotonic

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from Client.models import Client
from Coach.models import Coach

from . import scheduler
from .assessment import UNSUBMITTED_COACH_DRAFT
from .capacity import coach_occupancy_bookings, held_coach_slots
from .lesson_member_origins import conflicting_origin_slots, live_origins, origin_day_keys
from .models import Booking, CourseEvaluation, LessonMemberOrigin, MemberDetail, OrderDiscountUsage, Reservation, ReservationGroup
from .one_time_charges import (
    NO_EQUIPMENT, recorded_equipment, seed_allocations, split_allocations, store_allocations, unverified_merged_fees,
)
from .operations import record_order_revision
from .season_fairness import load_season_fairness
from .split_history import remember_undivided_group
from .schedule_publication import TAIPEI, initial_publication_deadline, photo_lessons, with_course_history


SECONDS_PER_DAY = 2
MAX_SECONDS = 10
ASSIGNED_STATUSES = ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation')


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


def _candidate_coaches(reservation, bookings, check, *, selected_id=None):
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
        if scheduler.coach_matches_booking_templates(coach, reservation, bookings, qualified_template=primary):
            result.append(coach)
    return result


def _daily_parts(reservation, bookings, indivisible):
    if reservation.is_preferred_coach or reservation.shared_course_class_id or reservation.pk in indivisible:
        return [bookings]
    # 規則 1A：同一天（含上午、下午）必須同一位教練，所以一天一個單位。
    return [list(lessons) for _, lessons in groupby(bookings, key=lambda booking: booking.date)]


def _new_parts(reservations, bookings, check):
    check()
    indivisible = set(with_course_history(_reservations(bookings)).values_list('pk', flat=True))
    # 已核對的逐堂學員來源綁在原組的名額上，自動拆組不會同步；整筆排不進就留給行政。
    indivisible |= set(LessonMemberOrigin.objects.filter(booking__reservation_id__in=bookings)
                       .values_list('booking__reservation_id', flat=True))
    parts = []
    for reservation in reservations:
        for lessons in _daily_parts(reservation, bookings[reservation.pk], indivisible):
            parts.append(CoursePart(reservation, lessons, _candidate_coaches(reservation, lessons, check)))
    return parts


def _occupancy(parts, tenant_id, check, *, exclude_staff_link_id=None):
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
    for coach_id, slot in held_coach_slots(
        client_id=tenant_id, dates=dates, exclude_staff_link_id=exclude_staff_link_id,
    ):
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
        if not part.reservation.shared_course_class_id:
            by_order[part.reservation.group_id].append(index)
    for indices in by_order.values():
        indices.sort(key=lambda index: parts[index].slots[0])
        for first, second in zip(indices, indices[1:]):
            left, right = parts[first], parts[second]
            # Overlapping parts always switch coaches. Their constant cost
            # would delay pruning until the search had assigned both parts.
            # 規則 1A 看的是同一張單的先後順序，不論中間隔幾天（Day 1 + Day 3 也要盡量同一位）。
            if not scheduler.bookings_overlap(left.bookings + right.bookings):
                # Resort selections are fixed by the order. Preserve continuity
                # of coach and resort first when both days are at the same resort.
                same_resort = left.reservation.resort_id == right.reservation.resort_id
                pairs[first].append((second, same_resort))
                pairs[second].append((first, same_resort))
    return pairs


def _has_overlap(entries):
    latest_end = {}
    for day, start, end, _ in sorted(entries, key=lambda entry: (entry[0], entry[1])):
        if day in latest_end and start < latest_end[day]:
            return True
        latest_end[day] = max(latest_end.get(day, end), end)
    return False


def violates_coach_continuity(entries):
    """規則 1A：entries 是同一張訂單的 (日期, 開始, 結束, 教練id)。

    同一天有兩位以上教練，或依時間排序後教練出現超過兩段（換超過一次，包含 A→B→A），就違規。
    同單有時間重疊的堂次（平行的學員組，本來就需要不同教練）時不套用這條規則。
    """
    if _has_overlap(entries):
        return False
    by_day = defaultdict(set)
    runs = []
    for day, _, _, coach_id in sorted(entries, key=lambda entry: (entry[0], entry[1])):
        by_day[day].add(coach_id)
        if not runs or runs[-1] != coach_id:
            runs.append(coach_id)
    return len(runs) > 2 or any(len(coaches) > 1 for coaches in by_day.values())


def _fixed_coach_entries(group_ids, exclude_reservation_ids=(), *, with_reservation=False):
    """同一張訂單裡，不在這次排課範圍、已經有教練的堂次：[(group_id, 日期, 開始時間, 教練id)]。"""
    group_ids = {group_id for group_id in group_ids if group_id is not None}
    if not group_ids:
        return defaultdict(list)
    fields = ('date', 'start_time', 'end_time', 'reservation__preferred_coach_id')
    if with_reservation:
        fields += ('reservation_id',)
    rows = Booking.objects.live().filter(
        reservation__group_id__in=group_ids, reservation__is_deleted=False,
        reservation__preferred_coach__isnull=False, reservation__status__in=ASSIGNED_STATUSES,
        reservation__shared_course_class__isnull=True,
    ).exclude(reservation_id__in=exclude_reservation_ids).values_list('reservation__group_id', *fields)
    entries = defaultdict(list)
    for group_id, *entry in rows:
        entries[group_id].append(tuple(entry))
    return entries


def _solve(parts, tenant_id, check, fixed=None, *, exclude_staff_link_id=None, solution_allowed=None,
           prepared=None, first_feasible=False):
    """替各單位挑教練。

    硬限制（規則 1A）：每張訂單的教練順序最多換一次、同一天同一位；fixed 是同單已排定、不在這次範圍的堂次
    （若它們本身已經違規就不當限制，以免整張單永遠排不進去）。在符合限制的候選裡，依序比較：
    換教練次數、雪場是否同、是否待確認教練、整季公平（#210）、每週負荷。
    """
    released_ids = {part.reservation.pk for part in parts}
    if prepared is None:
        busy = _occupancy(parts, tenant_id, check, exclude_staff_link_id=exclude_staff_link_id)
        origin_ids = set(live_origins().filter(booking__reservation_id__in=released_ids)
                         .values_list('booking__reservation_id', flat=True))
        origin_days = [origin_day_keys(part.reservation, part.bookings) if part.reservation.pk in origin_ids else set()
                       for part in parts]
    else:
        busy, origin_days, fixed_origins = prepared
    choices = []
    for index, part in enumerate(parts):
        available = []
        for coach in part.coaches:
            check()
            if origin_days[index]:
                if prepared is None and conflicting_origin_slots(
                    part.reservation, part.bookings, part.slots, coach.pk, released_reservations=released_ids,
                ):
                    continue
                if prepared is not None and any(fixed_origins[key] - {coach.pk} for key in origin_days[index]):
                    continue
            if not _has_conflict(part, coach.pk, busy):
                available.append(coach)
        if not available:
            return None
        choices.append(available)
    check()
    if first_feasible:
        load = defaultdict(int)
        ranks = [{coach.pk: (0, 0) for coach in candidates} for candidates in choices]
    else:
        load = scheduler._weekly_coach_load(
            {coach.pk for candidates in choices for coach in candidates},
            {week for part in parts for week in part.minutes}, exclude_ids=released_ids,
        )
        check()
        run = defaultdict(list)
        for part in parts:
            run[part.reservation.pk].extend(part.bookings)
        fairness = load_season_fairness(
            tenant_id, {coach.pk for candidates in choices for coach in candidates}, run,
            designated_ids={part.reservation.pk for part in parts if part.reservation.is_preferred_coach},
        )
        ranks = [fairness.rank(candidates, part.bookings) for part, candidates in zip(parts, choices)]
    check()
    pairs = _continuity_pairs(parts)
    order = sorted(range(len(parts)), key=lambda index: len(choices[index]))
    fixed = {key: entries for key, entries in (fixed or {}).items() if not violates_coach_continuity(entries)}
    assignments = {}
    best = best_score = None

    def assignment_cost(index, coach):
        check()
        return scheduler._weekly_assignment_cost(coach.pk, parts[index].minutes, load)

    def over_band(index, coach_id):
        return ranks[index].get(coach_id, (1,))[0] > 0

    def breaks_continuity(index, coach):
        part = parts[index]
        if part.reservation.shared_course_class_id:
            return False
        key = part.reservation.group_id
        entries = list(fixed.get(key, ()))
        for other, chosen in assignments.items():
            if parts[other].reservation.group_id == key and not parts[other].reservation.shared_course_class_id:
                entries.extend((b.date, b.start_time, b.end_time, chosen.pk) for b in parts[other].bookings)
        entries.extend((b.date, b.start_time, b.end_time, coach.pk) for b in part.bookings)
        return violates_coach_continuity(entries)

    def counted_switches(index, coach):
        # A switch is excused only when keeping one coach on both parts would use a
        # coach above the season band (or one that cannot take the other part).
        switches = [same_resort for other, same_resort in pairs[index]
                    if other in assignments and assignments[other].pk != coach.pk
                    and not (over_band(index, assignments[other].pk) and over_band(other, coach.pk))]
        # 同單已排定、不在這次範圍的堂次（fixed）也算：沿用原教練不算換，換別人才算一次。
        part = parts[index]
        if not part.reservation.shared_course_class_id:
            fixed_coaches = {entry[3] for entry in fixed.get(part.reservation.group_id, ())}
            switches.extend(True for fixed_id in fixed_coaches if fixed_id != coach.pk and not over_band(index, fixed_id))
        return switches

    def search(depth, switches, resort_switches, pending, season, share, workload):
        nonlocal best, best_score
        check()
        score = (switches, resort_switches, pending, season, share, workload)
        if best_score is not None:
            if first_feasible or score >= best_score:
                return
            if score[:5] == best_score[:5]:
                remaining_cost = sum(min(
                    assignment_cost(index, coach) for coach in choices[index]
                ) for index in order[depth:])
                if workload + remaining_cost >= best_score[5]:
                    return
        if depth == len(order):
            if solution_allowed is not None and not solution_allowed(assignments):
                return
            best, best_score = assignments.copy(), score
            return
        index = order[depth]
        part = parts[index]
        ranked = sorted(choices[index], key=lambda coach: (
            len(counted_switches(index, coach)),
            coach.availability_status == 'passive',
            *ranks[index][coach.pk],
            assignment_cost(index, coach),
        ))
        for coach in ranked:
            check()
            if origin_days[index] and any(origin_days[index] & origin_days[other] and chosen.pk != coach.pk
                                          for other, chosen in assignments.items()):
                continue
            if _has_conflict(part, coach.pk, busy) or breaks_continuity(index, coach):
                continue
            switches_here = counted_switches(index, coach)
            cost = scheduler._weekly_assignment_cost(coach.pk, part.minutes, load)
            for week, minutes in part.minutes.items():
                load[coach.pk, week] += minutes
            busy[coach.pk].extend(part.slots)
            assignments[index] = coach
            band, share_penalty = ranks[index][coach.pk]
            search(depth + 1, switches + len(switches_here),
                   resort_switches + sum(switches_here), pending + (coach.availability_status == 'passive'),
                   season + band, share + share_penalty, workload + cost)
            del assignments[index]
            del busy[coach.pk][-len(part.slots):]
            for week, minutes in part.minutes.items():
                load[coach.pk, week] -= minutes

    try:
        search(0, 0, 0, 0, 0, 0, 0)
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
    if set(current) != reservation_ids:
        return False
    if booking_ids != {b.pk for lessons in bookings.values() for b in lessons}:
        return False
    current_bookings = {b.pk: b for lessons in bookings.values() for b in lessons}
    busy = _occupancy(parts, tenant_id, check)
    origin_ids = set(live_origins().filter(booking__reservation_id__in=reservation_ids)
                     .values_list('booking__reservation_id', flat=True))
    origin_coaches = {}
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
        if row.pk in origin_ids:
            if conflicting_origin_slots(row, refreshed, part.slots, coach_id, released_reservations=reservation_ids):
                return False
            for key in origin_day_keys(row, refreshed):
                if origin_coaches.setdefault(key, coach_id) != coach_id:
                    return False
        if _has_conflict(part, coach_id, busy):
            return False
        if coach_id not in {coach.pk for coach in _candidate_coaches(row, refreshed, check, selected_id=coach_id)}:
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


def _split_prices(reservation, segments, equipment_amounts):
    counts = [len(bookings) for _, bookings in segments]
    prices = {}
    for field, snapshot_key in [('course_fee', 'course'), ('coach_fee', 'coach'), ('language_fee', 'language')]:
        total = getattr(reservation, field)
        snapshots = [sum((b.fee_snapshot or {}).get(snapshot_key) or 0 for b in bookings) for _, bookings in segments]
        prices[field] = snapshots if sum(snapshots) == total else _allocate(total, snapshots if sum(snapshots) else counts)
    prices['equipment_rental_fee'] = equipment_amounts
    prices['addon_fee'] = [reservation.addon_fee] + [None] * (len(segments) - 1)
    gross = [sum(value or 0 for value in amounts) for amounts in zip(*prices.values())]
    prices['total_fee'] = gross if sum(gross) == reservation.total_fee else _allocate(reservation.total_fee, gross)
    prices['discount_amount'] = _allocate(reservation.discount_amount, prices['total_fee'])
    net = [max(0, total - discount) for total, discount in zip(prices['total_fee'], prices['discount_amount'])]
    prices['payment_amount'] = net if sum(net) == reservation.payment_amount else _allocate(reservation.payment_amount, net)
    return [{field: amounts[index] for field, amounts in prices.items()} for index in range(len(segments))]


def _assign_new(reservation, segments, now, new_order):
    splitting = len(segments) > 1
    lessons = [booking for _, bookings in segments for booking in bookings] if splitting else []
    # Legacy merged groups may contain several purchases that cannot share one charge key.
    needs_charge_keys = (
        splitting and not new_order
        and all(row.one_time_charge_allocations is None for row in lessons)
        and not unverified_merged_fees(reservation, lessons)
    )
    allocations = (seed_allocations(reservation, lessons, first_lesson=True) if needs_charge_keys else {
        row.pk: row.one_time_charge_allocations for row in lessons if row.one_time_charge_allocations is not None
    })
    equipment = recorded_equipment(lessons)
    has_recorded_equipment = bool(equipment) and sum(entry['amount'] for _, entry in equipment) == reservation.equipment_rental_fee
    scope = [{row.pk for row in bookings} for _, bookings in segments]
    services = [[entry for pk, entry in equipment if pk in ids] for ids in scope] if has_recorded_equipment else None
    equipment_amounts = ([sum(entry['amount'] for entry in entries) for entries in services] if services else
                         [reservation.equipment_rental_fee] + [0] * (len(segments) - 1))
    prices = _split_prices(reservation, segments, equipment_amounts) if splitting else [{}]
    split_ids = []
    original_fields = _reservation_fields(reservation) if splitting else None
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
            if services:
                fields.update(services[index][0]['service'] if services[index] else NO_EQUIPMENT)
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
    if splitting:
        store_allocations(lessons, split_allocations(allocations))
        if not new_order:
            remember_undivided_group(lessons)
    return split_ids


def _apply_solution(parts, solution, new_order, check):
    new = defaultdict(list)
    now = timezone.now()
    for index, part in enumerate(parts):
        check()
        new[part.reservation.pk].append((part.reservation, solution[index], part.bookings))
    split_ids = {}
    for row_id, assigned in new.items():
        check()
        assigned.sort(key=lambda item: (item[2][0].date, item[2][0].start_time))
        segments = [(coach, [b for _, _, bookings in group for b in bookings])
                    for coach, group in groupby(assigned, key=lambda item: item[1])]
        added = _assign_new(assigned[0][0], segments, now, new_order)
        if added:
            split_ids[row_id] = added
    check()
    affected = set(new) | {pk for ids in split_ids.values() for pk in ids}
    return {
        'split_reservation_ids': split_ids,
        # 規則 2A：不挪動其他客人已排定的課，所以永遠沒有被擠掉的預約；欄位保留給既有的呼叫端。
        'displaced_reservation_ids': [],
        'pending_coach_confirmation_reservation_ids': list(Reservation.objects.filter(
            pk__in=affected, status='pending_coach_confirmation',
        ).values_list('pk', flat=True)),
    }


def _continuity_violation(active, fixed):
    """整筆指派後檢查規則 1A；原本就違規的訂單不拿來擋這次排課。回傳失敗報告或 None。"""
    assigned = Reservation.objects.live().filter(
        pk__in=[row.pk for row in active], preferred_coach__isnull=False, shared_course_class__isnull=True,
    ).values_list('pk', 'group_id', 'preferred_coach_id')
    coach_of = {pk: (group_id, coach_id) for pk, group_id, coach_id in assigned}
    entries = defaultdict(list)
    for booking in Booking.objects.live().filter(reservation_id__in=coach_of):
        group_id, coach_id = coach_of[booking.reservation_id]
        entries[group_id].append((booking.date, booking.start_time, booking.end_time, coach_id))
    for group_id, rows in entries.items():
        if violates_coach_continuity(fixed.get(group_id, [])):
            continue
        if violates_coach_continuity([*fixed.get(group_id, []), *rows]):
            return {'error': '同一張訂單最多只能換一次教練、同一天須同一位教練，目前沒有符合的排法，請由行政安排',
                    'reservation_id': active[0].pk}
    return None


@transaction.atomic
def _assign_unsplit(active, bookings, tenant_id, new_order, check, *,
                    keep_group_coach=False, prefer_continuity=False):
    fixed = _fixed_coach_entries({row.group_id for row in active}, {row.pk for row in active})
    # 規則 1A：同單已有已排定的堂次時，新排的堂次先沿用那位教練（只有一位時；原本就違規的不拿來限制）。
    seed = {}
    for group_id, entries in fixed.items():
        coaches = {entry[3] for entry in entries}
        if len(coaches) == 1 and not violates_coach_continuity(entries):
            seed[group_id] = next(iter(coaches))
    success, report = scheduler._assign_same_coach(
        active, keep_group_coach=keep_group_coach, prefer_continuity=prefer_continuity, check=check,
        order_coach_seed=seed,
    )
    if success:
        broken = _continuity_violation(active, fixed)
        if broken:
            success, report = False, broken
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
    split_deadline = started_at + seconds * 0.75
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

    # 規則 2A：排不進就把這張新單拆給別的教練（最多換一次、不來回），不挪動別張單已排定的課。
    try:
        with transaction.atomic():
            search_check = _deadline_check(split_deadline - write_reserve)
            write_check = _deadline_check(split_deadline)
            new_parts = _new_parts(active, bookings, search_check)
            fixed = _fixed_coach_entries({row.group_id for row in active}, {row.pk for row in active})
            solution = _solve(new_parts, tenant_id, search_check, fixed)
            if solution is not None and _recheck(new_parts, solution, tenant_id, write_check):
                report = _apply_solution(new_parts, solution, new_order, write_check)
                write_check()
                return True, report
    except ReoptimizationTimedOut:
        timeout_report = {'error': '拆分排課逾時，請由行政安排', 'reservation_id': active[0].pk}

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
