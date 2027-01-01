"""Plan whole-reservation transfers for directly conflicting designated lessons."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

from Coach.employment import is_employed_on
from Coach.models import Coach

from .capacity import (
    active_staff_link_coach_holds, coach_occupancy_bookings, lock_booking_resources,
)
from .assessment import UNSUBMITTED_COACH_DRAFT
from .lesson_member_origins import live_origins
from .models import Booking, CourseEvaluation, NotificationDelivery, Reservation, ReservationGroup
from .operations import record_order_revision
from .order_scheduler import (
    CoursePart, ReoptimizationTimedOut, _bookings, _deadline_check,
    _fixed_coach_entries, _lock_rows, _reservations, _solve,
)
from .schedule_publication import TAIPEI, movable_assignments
from .scheduler import bookings_overlap, is_conflict
from .transfer_availability import TransferAvailability


TRANSFER_UNAVAILABLE = '所選教練的時段已變更，請重新選擇教練或時段。'
TRANSFER_PLAN_SECONDS = 2


class PreviewDayTimedOut(ReoptimizationTimedOut):
    """A calendar day used its share of the request's transfer budget."""


@dataclass
class CoachTransfer:
    reservation: Reservation
    bookings: list[Booking]
    coach: Coach

    @property
    def coach_id(self):
        return self.coach.pk

    @property
    def expires_at(self):
        return min(
            self.reservation.assignment_unpublished_until,
            *(datetime.combine(row.date, row.start_time, tzinfo=TAIPEI) - timedelta(hours=48)
              for row in self.bookings),
        )

    def hold_keys(self):
        row = self.reservation
        return {
            (row.pk, booking.pk, row.preferred_coach_id, self.coach_id, row.resort_id,
             booking.course_template_id or row.course_template_id,
             booking.date, booking.start_time, booking.end_time)
            for booking in self.bookings
        }


def transfer_holds_key(holds):
    return set(holds.values_list(
        'source_reservation_id', 'source_booking_id', 'source_coach_id', 'coach_id',
        'source_resort_id', 'source_template_id', 'date', 'start_time', 'end_time',
    ))


class CoachTransferPlanner:
    def __init__(self, tenant, *, exclude_staff_link_id=None, for_hold=False, preview=False, check=None):
        self.tenant = tenant
        self.exclude_staff_link_id = exclude_staff_link_id
        self.for_hold = for_hold
        self.preview = preview
        self.parts = {}
        self.availability = None
        self.deadline = monotonic() + TRANSFER_PLAN_SECONDS
        self.check = check if check is not None else _deadline_check(self.deadline)
        self.timed_out = False
        self.demand_index = None
        self.waiting_groups_by_demand = {}
        self.waiting_window_baselines = {}
        self.whole_demand_baselines = {}
        self.preview_days = set()
        self.preview_day_budget = None
        self.preview_day_spent = defaultdict(float)

    def load_conflicts(self, coach_ids, dates):
        dates = set(dates)
        direct = coach_occupancy_bookings(set(coach_ids) | {0}).filter(date__in=dates).values('reservation_id')
        eligible = movable_assignments(ignore_private_order_emails=True).filter(
            pk__in=direct, group__client=self.tenant, group__is_test=False, group__is_deleted=False,
            resort__auto_scheduling_enabled=True, resort__client=self.tenant, requires_support_confirmation=False,
        ).exclude(pk__in=active_staff_link_coach_holds(client_id=self.tenant.pk).exclude(
            capacity_hold__staff_link_id=self.exclude_staff_link_id,
        ).values('source_reservation_id')).values('pk')
        reservations = list(_reservations(eligible))
        bookings = _bookings({row.pk for row in reservations} | {0})
        self.availability = TransferAvailability(
            self.tenant, set(dates) | {booking.date for lessons in bookings.values() for booking in lessons},
            exclude_staff_link_id=self.exclude_staff_link_id,
        )
        self.occupancy = defaultdict(list)
        for reservation_id, coach_id, day, start, end in self.availability.occupied:
            if day in dates:
                self.occupancy[coach_id].append((reservation_id, day, start, end))
        self.busy = self.availability.busy()
        group_ids = {row.group_id for row in reservations} | {0}
        self.fixed = _fixed_coach_entries(group_ids, with_reservation=True)
        self.origin_keys = defaultdict(set)
        self.reservation_origins = defaultdict(set)
        self.scheduled_origins = []
        for booking_id, reservation_id, origin_id, day, coach_id, scheduled in live_origins().filter(
            revision__group_id__in=group_ids,
        ).values_list('booking_id', 'booking__reservation_id', 'original_reservation_id', 'booking__date',
                      'booking__reservation__preferred_coach_id', 'booking__is_scheduled'):
            self.origin_keys[booking_id].add((origin_id, day))
            self.reservation_origins[reservation_id].add(origin_id)
            if scheduled:
                self.scheduled_origins.append((reservation_id, (origin_id, day), coach_id))
        for row in reservations:
            lessons = bookings[row.pk]
            if not lessons or bookings_overlap(lessons):
                continue
            candidate_ids = self.availability.eligible(
                {lesson.course_template_id or row.course_template_id for lesson in lessons},
                resort_id=row.resort_id, campus_id=row.group.campus_id, language=row.language,
                course_type_id=row.course_type_id, ability=row.max_ability_level, rejected=self.availability.rejected[row.pk],
            )
            coaches = [
                self.availability.coaches[coach_id] for coach_id in sorted(candidate_ids - {row.preferred_coach_id})
                if self.availability.coaches[coach_id].availability_status == 'active'
            ]
            self.parts[row.pk] = CoursePart(row, lessons, coaches)
        if self.preview and len(dates) > 1:
            days = {day for coach_id in coach_ids for row_id, day, _, _ in self.occupancy[coach_id]
                    if row_id in self.parts}
            if len(days) > 1:
                self.preview_days = days

    def plan(self, requests, *, required=None, include_support=False):
        """Return transfers, an empty plan for free slots, or None for an unresolvable clash."""
        dates = {slot.date for slot, _, _ in requests} if self.preview_days else set()
        day = next(iter(dates)) if len(dates) == 1 else None
        request_check = self.check
        started = None
        try:
            if day in self.preview_days and not self.timed_out:
                self._load_waiting_index()
                if self.preview_day_budget is None:
                    # Reserve a share for shared work between days as well.
                    self.preview_day_budget = max(0, self.deadline - monotonic()) / (len(self.preview_days) + 1)
                started = monotonic()

                def check_day():
                    request_check()
                    if self.preview_day_spent[day] + monotonic() - started >= self.preview_day_budget:
                        raise PreviewDayTimedOut

                self.check = check_day
            return self._plan(requests, required=required, include_support=include_support)
        except PreviewDayTimedOut:
            return None
        except ReoptimizationTimedOut:
            self.timed_out = True
            return None
        finally:
            if started is not None:
                self.preview_day_spent[day] += monotonic() - started
                self.check = request_check

    def _plan(self, requests, *, required, include_support):
        wanted = defaultdict(list)
        for slot, name, coach_id in requests:
            if coach_id and not slot.template.shared_class_enabled:
                wanted[coach_id].append((slot.date, slot.start_time, slot.end_time))
        if not wanted:
            return []
        if self.availability is None:
            self.load_conflicts(wanted, {day for slots in wanted.values() for day, _, _ in slots})
        if any(
            coach_id not in self.availability.coaches
            or any(not is_employed_on(self.availability.coaches[coach_id], day) for day, _, _ in slots)
            for coach_id, slots in wanted.items()
        ):
            return None
        conflicts = {reservation_id: coach_id for coach_id in wanted
                     for reservation_id, day, start, end in self.occupancy[coach_id]
                     if is_conflict(day, start, end, wanted[coach_id])}
        if not conflicts:
            return []
        if self.timed_out:
            return None
        self.check()
        automatic_resorts = {name for name, resort in self.availability.resorts.items() if resort.auto_scheduling_enabled}
        selected = set(conflicts.values())
        if any(coach_id in selected and (name not in automatic_resorts or slot.template.shared_class_enabled)
               for slot, name, coach_id in requests):
            return None
        if any(coach_id not in self.availability.coaches or self.availability.coaches[coach_id].availability_status != 'active'
               for coach_id in selected):
            return None
        if required is not None:
            # A cancelled, expired or rescheduled source may no longer occupy A.
            required = {row for row in required if row[0] in conflicts}
        required_coaches = {row[0]: row[3] for row in required or ()}
        if required is not None and conflicts.keys() != required_coaches.keys():
            return None
        if not self.parts.keys() >= conflicts.keys():
            return None
        parts = [self.parts[row_id] for row_id in sorted(conflicts)]
        parts = [
            CoursePart(part.reservation, part.bookings, [
                coach for coach in part.coaches
                if (required is None or coach.pk == required_coaches[part.reservation.pk])
                and all(is_employed_on(coach, slot[0])
                        and not self.availability.on_leave(coach.pk, slot[0])
                        and not is_conflict(*slot, self.busy[coach.pk])
                        and not is_conflict(*slot, wanted[coach.pk]) for slot in part.slots)
            ])
            for part in parts
        ]
        if any(not part.coaches for part in parts):
            return None
        fixed = defaultdict(list)
        for part in parts:
            group_id = part.reservation.group_id
            fixed[group_id] = [entry[:4] for entry in self.fixed[group_id] if entry[4] not in conflicts]
        origins = []
        for part in parts:
            keys = set()
            for booking in part.bookings:
                keys.update(self.origin_keys[booking.pk] or {
                    (origin_id, booking.date) for origin_id in self.reservation_origins[part.reservation.pk]
                })
            origins.append(keys)
        fixed_origins = defaultdict(set)
        for reservation_id, key, coach_id in self.scheduled_origins:
            if reservation_id not in conflicts:
                fixed_origins[key].add(coach_id)
        allowed = self._solution_check(parts, wanted, requests, include_support=include_support)
        solution = _solve(
            parts, self.tenant.pk, self.check, fixed,
            prepared=(defaultdict(list, {coach_id: list(slots) for coach_id, slots in self.busy.items()}),
                      origins, fixed_origins), solution_allowed=allowed, first_feasible=self.preview,
        )
        self.check()
        if solution is None:
            return None
        transfers = [
            CoachTransfer(part.reservation, part.bookings, solution[index]) for index, part in enumerate(parts)
        ]
        if required is not None and {key for transfer in transfers for key in transfer.hold_keys()} != required:
            return None
        return transfers

    def _solution_check(self, parts, wanted, requests, *, include_support):
        incoming = [(coach_id, slot) for coach_id, slots in wanted.items() for slot in slots]
        affected = defaultdict(set)
        for coach_id, slot in incoming:
            affected[coach_id].add(slot)
        for part in parts:
            if not self.for_hold:
                affected[part.reservation.preferred_coach_id].update(part.slots)
            for coach in part.coaches:
                affected[coach.pk].update(part.slots)
        groups = self._waiting_groups(affected)
        before = {}
        baselines = []
        for group, windows in groups:
            if group not in self.waiting_window_baselines:
                choices = self._waiting_choices(group, self.busy)
                matching = {window: _maximum_matching([choices[index] for index in window], self.check)
                            for window in windows}
                self.waiting_window_baselines[group] = choices, matching
            choices, matching = self.waiting_window_baselines[group]
            before.update(choices)
            baselines.append((group, matching))

        def allows(solution):
            assignments = {part.reservation.pk: solution[index].pk for index, part in enumerate(parts)}
            moved = self.availability.busy(assignments)
            for slot, name, coach_id in requests:
                if not coach_id or slot.template.shared_class_enabled:
                    continue
                if (self.availability.on_leave(coach_id, slot.date)
                        or is_conflict(slot.date, slot.start_time, slot.end_time, moved[coach_id])):
                    return False
                if self.preview and self.availability.free(
                    slot, self.availability.resorts.get(name), moved, include_support=include_support,
                ) < 1:
                    return False
            if not baselines:
                return True
            if self.for_hold:
                replacement_slots = [(solution[index].pk, slot) for index, part in enumerate(parts) for slot in part.slots]
                after = self.availability.busy(extra=incoming + replacement_slots)
            else:
                after = self.availability.busy(assignments, extra=incoming)
            choices = self._waiting_choices(before, after)
            return all(self._keeps_waiting_capacity(group, windows, before, choices) for group, windows in baselines)

        return allows

    def _keeps_waiting_capacity(self, group, windows, before, after):
        if all(before[index] == after[index] for index in group):
            return True
        for window, target in windows.items():
            if target and _maximum_matching([after[index] for index in window], self.check, target=target) < target:
                return False
        if group in windows:
            return True  # Every demand overlaps at a common time, so matching is exact.
        # A demand crossing windows must keep its coach across them. Use the
        # best window upper bound and the same request deadline for exact search.
        if group not in self.whole_demand_baselines:
            # Shortages from disjoint demand sets cannot be covered by dropping the same order.
            counted = set()
            shortage = 0
            for window in sorted(windows, key=lambda members: len(members) - windows[members], reverse=True):
                deficit = len(window) - windows[window]
                if not deficit:
                    break
                self.check()
                if counted.isdisjoint(window):
                    counted.update(window)
                    shortage += deficit
            upper_bound = len(group) - shortage
            self.whole_demand_baselines[group] = _whole_demand_capacity(windows, before, upper_bound, self.check)
        target = self.whole_demand_baselines[group]
        return not target or _whole_demand_capacity(windows, after, target, self.check) >= target

    def _load_waiting_index(self):
        if self.demand_index is None:
            self.waiting = self.availability.waiting_demands(self.check)
            index_by_coach_day = defaultdict(set)
            for index, demand in enumerate(self.waiting):
                self.check()
                for day, _, _ in demand.slots:
                    for coach_id in demand.coaches:
                        index_by_coach_day[coach_id, day].add(index)
            self.demand_index = index_by_coach_day

    def _waiting_groups(self, affected):
        """Find groups connected by a shared coach at an overlapping time."""
        self._load_waiting_index()
        seen = set()

        def overlapping(coach_id, intervals):
            candidates = {index for day, _, _ in intervals for index in self.demand_index.get((coach_id, day), ())}
            for index in candidates - seen:
                self.check()
                if any(is_conflict(*slot, intervals) for slot in self.waiting[index].slots):
                    yield index

        seeds = {index for coach_id, intervals in affected.items() for index in overlapping(coach_id, intervals)}
        groups = []
        for index in sorted(seeds):
            if index in seen:
                continue
            existing = self.waiting_groups_by_demand.get(index)
            if existing is not None:
                seen.update(existing[0])
                groups.append(existing)
                continue
            group = [index]
            seen.add(index)
            for member in group:
                demand = self.waiting[member]
                for coach_id in demand.coaches:
                    for neighbor in overlapping(coach_id, demand.slots):
                        seen.add(neighbor)
                        group.append(neighbor)
            windows = set(self._simultaneous_demands(group))
            if windows:
                component = (frozenset(group), windows)
                for member in group:
                    self.waiting_groups_by_demand[member] = component
                groups.append(component)
        return groups

    def _simultaneous_demands(self, group):
        events = defaultdict(list)
        for index in group:
            for day, start, end in self.waiting[index].slots:
                self.check()
                events[day, start].append((index, 1))
                events[day, end].append((index, -1))
        active = Counter()
        for point in sorted(events):
            self.check()
            for index, delta in events[point]:
                active[index] += delta
                if not active[index]:
                    del active[index]
            if active:
                yield frozenset(active)

    def _waiting_choices(self, indices, busy):
        choices = {}
        for index in indices:
            demand = self.waiting[index]
            self.check()
            choices[index] = [coach_id for coach_id in sorted(demand.coaches) if all(
                not self.availability.on_leave(coach_id, slot[0]) and not is_conflict(*slot, busy.get(coach_id, ()))
                for slot in demand.slots
            )]
        return choices


def _maximum_matching(choices, check, *, target=None):
    """Match simultaneous demands to coaches by finding one augmenting path at a time."""
    by_coach, by_demand = {}, {}

    def augment(start):
        queue = [start]
        via = {}
        for demand in queue:
            for coach_id in choices[demand]:
                check()
                if coach_id in via:
                    continue
                via[coach_id] = demand
                if coach_id in by_coach:
                    queue.append(by_coach[coach_id])
                    continue
                while coach_id is not None:
                    demand = via[coach_id]
                    by_coach[coach_id] = demand
                    previous = by_demand.get(demand)
                    by_demand[demand] = coach_id
                    coach_id = previous
                return

    for index in sorted(range(len(choices)), key=lambda index: len(choices[index])):
        if target is not None and len(by_coach) >= target:
            break
        check()
        augment(index)
    return len(by_coach)


def _whole_demand_capacity(windows, choices, limit, check):
    """Find a schedule using one coach per demand, up to the requested limit."""
    conflicts = defaultdict(int)
    for window in windows:
        check()
        mask = sum(1 << index for index in window)
        for index in window:
            conflicts[index] |= mask
    order = sorted((index for index in conflicts if choices[index]),
                   key=lambda index: (len(choices[index]), -conflicts[index].bit_count()))
    limit = min(limit, len(order))
    if not limit:
        return 0
    options = [iter((*choices[order[0]], None))]
    assigned = defaultdict(int)
    selected = []
    exhausted = object()
    count = best = 0
    while options:
        check()
        depth = len(options) - 1
        index = order[depth]
        coach = next(options[-1], exhausted)
        if coach is exhausted or count + len(order) - depth <= best:
            options.pop()
            if selected:
                previous = selected.pop()
                if previous is not None:
                    assigned[previous] ^= 1 << order[depth - 1]
                    count -= 1
            continue
        if coach is not None and assigned[coach] & conflicts[index]:
            continue
        next_count = count + (coach is not None)
        best = max(best, next_count)
        if best == limit:
            return best
        if depth + 1 < len(order):
            if coach is not None:
                assigned[coach] |= 1 << index
            count = next_count
            selected.append(coach)
            options.append(iter((*choices[order[depth + 1]], None)))
    return best


def lock_and_plan_transfers(tenant, requests, *, exclude_staff_link_id=None, required=None, for_hold=False):
    """Call with the tenant and, if applicable, staff link already locked."""
    planner = CoachTransferPlanner(tenant, exclude_staff_link_id=exclude_staff_link_id, for_hold=for_hold)
    transfers = planner.plan(requests, required=required)
    if transfers is None or (not transfers and not required):
        return transfers
    keys = {key for transfer in transfers for key in transfer.hold_keys()}
    source_keys = keys | (required or set())
    reservation_ids = {key[0] for key in source_keys}
    groups = set(Reservation.objects.filter(pk__in=reservation_ids).values_list('group_id', flat=True))
    _lock_rows(ReservationGroup, groups)
    _lock_rows(Reservation, reservation_ids)
    _lock_rows(Booking, {key[1] for key in source_keys})
    # The payment email sender can claim a delivery without the order lock.
    list(NotificationDelivery.all_objects.select_for_update().filter(group_id__in=groups).order_by('pk')
         .values_list('pk', flat=True))
    lock_booking_resources(
        template_ids={slot.template.pk for slot, _, _ in requests} | {key[5] for key in source_keys if key[5]},
        coach_ids={coach_id for _, _, coach_id in requests if coach_id} | {key[3] for key in source_keys},
    )
    return CoachTransferPlanner(
        tenant, exclude_staff_link_id=exclude_staff_link_id, for_hold=for_hold, check=planner.check,
    ).plan(requests, required=required if required is not None else keys)


def apply_coach_transfers(transfers):
    by_group = defaultdict(list)
    for transfer in transfers:
        row = transfer.reservation
        # A Reservation.save() can recalculate prices. Only write assignment fields.
        updates = {'preferred_coach_id': transfer.coach_id}
        if transfer.coach.schedule_visibility == 'full':
            updates['assignment_unpublished_until'] = None
        Reservation.objects.filter(pk=row.pk).update(**updates)
        CourseEvaluation.objects.filter(
            UNSUBMITTED_COACH_DRAFT, booking_id__in=[booking.pk for booking in transfer.bookings],
        ).exclude(coach_id=transfer.coach_id).update(coach_id=transfer.coach_id)
        by_group[row.group_id].append({
            'reservation_id': row.pk, 'previous_coach_id': row.preferred_coach_id, 'coach_id': transfer.coach_id,
        })
    for group_id, changes in sorted(by_group.items()):
        group = ReservationGroup.objects.get(pk=group_id)
        total = sum(group.reservations.live().exclude(status__in=('cancelled', 'deleted'))
                    .values_list('payment_amount', flat=True))
        record_order_revision(
            group, reason='新訂單指定教練，調整未公布的自動排課', previous_total=total,
            import_metadata={'designated_coach_transfers': changes},
        )
