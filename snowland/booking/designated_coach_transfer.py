"""Plan whole-reservation transfers for directly conflicting designated lessons."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic

from Coach.models import Coach
from Resorts.models import Resorts

from .capacity import (
    PrivateCoachAvailability, active_staff_link_coach_holds, coach_occupancy_bookings,
    customer_coach_occupancy, floating_capacity_slots, lock_booking_resources,
)
from .models import Booking, NotificationDelivery, Reservation, ReservationGroup
from .operations import record_order_revision
from .order_scheduler import (
    CoursePart, ReoptimizationTimedOut, _bookings, _candidate_coaches, _deadline_check,
    _fixed_coach_entries, _lock_rows, _reservations, _solve,
)
from .schedule_publication import TAIPEI, movable_assignments
from .scheduler import is_conflict


TRANSFER_UNAVAILABLE = '所選教練的時段已變更，請重新選擇教練或時段。'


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
    def __init__(self, tenant, *, exclude_staff_link_id=None, for_hold=False):
        self.tenant = tenant
        self.exclude_staff_link_id = exclude_staff_link_id
        self.for_hold = for_hold
        self.parts = {}
        self.prefetched_conflicts = None

    def load_conflicts(self, coach_ids, dates):
        self.prefetched_conflicts = defaultdict(list)
        for row in self._occupancy(coach_ids, dates):
            self.prefetched_conflicts[row[0]].append(row)

    def _occupancy(self, coach_ids, dates):
        return coach_occupancy_bookings(coach_ids).filter(date__in=dates).values_list(
            'reservation__preferred_coach_id', 'reservation_id', 'date', 'start_time', 'end_time',
        )

    def _direct_conflicts(self, requests):
        wanted = defaultdict(list)
        for slot, name, coach_id in requests:
            if coach_id and not slot.template.shared_class_enabled:
                wanted[coach_id].append((slot.date, slot.start_time, slot.end_time))
        if not wanted:
            return {}, wanted
        if self.prefetched_conflicts is None:
            rows = self._occupancy(wanted.keys(), {day for slots in wanted.values() for day, _, _ in slots})
        else:
            rows = (row for coach_id in wanted for row in self.prefetched_conflicts[coach_id])
        conflicts = {reservation_id: coach_id for coach_id, reservation_id, day, start, end in rows
                     if is_conflict(day, start, end, wanted[coach_id])}
        return conflicts, wanted

    def _load_parts(self, ids, check):
        missing = set(ids) - self.parts.keys()
        if not missing:
            return
        self.parts.update(dict.fromkeys(missing))
        eligible = movable_assignments().filter(
            pk__in=missing, group__client=self.tenant, group__is_test=False, group__is_deleted=False,
            resort__auto_scheduling_enabled=True, resort__client=self.tenant, requires_support_confirmation=False,
        ).exclude(pk__in=active_staff_link_coach_holds(client_id=self.tenant.pk).exclude(
            capacity_hold__staff_link_id=self.exclude_staff_link_id,
        ).values('source_reservation_id')).values('pk')
        reservations = list(_reservations(eligible))
        bookings = _bookings([row.pk for row in reservations])
        for row in reservations:
            lessons = bookings[row.pk]
            if not lessons:
                continue
            coaches = [
                coach for coach in _candidate_coaches(row, lessons, check)
                if coach.availability_status == 'active' and coach.pk != row.preferred_coach_id
            ]
            self.parts[row.pk] = CoursePart(row, lessons, coaches)

    def plan(self, requests, *, required=None, allow_partial=False):
        try:
            return self._plan(requests, required=required, allow_partial=allow_partial)
        except ReoptimizationTimedOut:
            return []

    def _plan(self, requests, *, required, allow_partial):
        conflicts, wanted = self._direct_conflicts(requests)
        if not conflicts:
            return []
        automatic_resorts = set(Resorts.objects.filter(
            client=self.tenant, name__in={name for _, name, _ in requests}, auto_scheduling_enabled=True,
        ).values_list('name', flat=True))
        selected = set(conflicts.values())
        if any(coach_id in selected and (name not in automatic_resorts or slot.template.shared_class_enabled)
               for slot, name, coach_id in requests):
            return []
        active = set(Coach.objects.filter(
            pk__in=selected, client=self.tenant, availability_status='active',
        ).values_list('pk', flat=True))
        if active != selected:
            return []
        if required is not None and allow_partial:
            required = {row for row in required if row[0] in conflicts}
        required_coaches = {row[0]: row[3] for row in required or ()}
        if required is not None and conflicts.keys() != required_coaches.keys():
            return []
        check = _deadline_check(monotonic() + 2)
        self._load_parts(conflicts, check)
        if any(self.parts[row_id] is None for row_id in conflicts):
            return []
        parts = [self.parts[row_id] for row_id in sorted(conflicts)]
        busy = customer_coach_occupancy(
            self.tenant, {coach.pk for part in parts for coach in part.coaches},
            {day for part in parts for day in part.days}, exclude_staff_link_id=self.exclude_staff_link_id,
        )
        parts = [
            CoursePart(part.reservation, part.bookings, [
                coach for coach in part.coaches
                if (required is None or coach.pk == required_coaches[part.reservation.pk])
                and all(not is_conflict(*slot, busy.get(coach.pk, ()))
                        and not is_conflict(*slot, wanted[coach.pk]) for slot in part.slots)
            ])
            for part in parts
        ]
        if any(not part.coaches for part in parts):
            return []
        fixed = _fixed_coach_entries({part.reservation.group_id for part in parts}, conflicts)
        allowed = self._preserve_floating_capacity(parts, wanted, check)
        solution = _solve(
            parts, self.tenant.pk, check, fixed, exclude_staff_link_id=self.exclude_staff_link_id,
            solution_allowed=allowed,
        )
        if solution is None:
            return []
        transfers = [
            CoachTransfer(part.reservation, part.bookings, solution[index]) for index, part in enumerate(parts)
        ]
        if required is not None and {key for transfer in transfers for key in transfer.hold_keys()} != required:
            return []
        return transfers

    def _preserve_floating_capacity(self, parts, wanted, check):
        incoming = [(coach_id, slot) for coach_id, slots in wanted.items() for slot in slots]
        affected = floating_capacity_slots(
            self.tenant, {slot for part in parts for slot in part.slots} | {slot for _, slot in incoming},
            exclude_staff_link_id=self.exclude_staff_link_id,
        )
        pools = []
        for (template, resort_id), slots in affected.items():
            check()
            dates = {day for day, _, _ in slots}
            before = PrivateCoachAvailability(template, dates, resort_id, exclude_staff_link_id=self.exclude_staff_link_id)
            if before.pool is not None:
                pools.append((template, resort_id, dates, {slot: min(0, before.free(*slot)) for slot in slots}))
        if not pools:
            return None

        def allows(solution):
            assignments = None if self.for_hold else {
                part.reservation.pk: solution[index].pk for index, part in enumerate(parts)
            }
            extra = incoming
            if self.for_hold:
                extra = incoming + [
                    (solution[index].pk, slot) for index, part in enumerate(parts) for slot in part.slots
                ]
            for template, resort_id, dates, baseline in pools:
                check()
                after = PrivateCoachAvailability(
                    template, dates, resort_id, exclude_staff_link_id=self.exclude_staff_link_id,
                    coach_assignments=assignments, extra_coach_slots=extra,
                )
                if any(after.free(*slot) < minimum for slot, minimum in baseline.items()):
                    return False
            return True

        return allows


def lock_and_plan_transfers(tenant, requests, *, exclude_staff_link_id=None, required=None, for_hold=False):
    """Call with the tenant and, if applicable, staff link already locked."""
    planner = CoachTransferPlanner(tenant, exclude_staff_link_id=exclude_staff_link_id, for_hold=for_hold)
    transfers = planner.plan(requests, required=required)
    if not transfers:
        return []
    groups = {transfer.reservation.group_id for transfer in transfers}
    _lock_rows(ReservationGroup, groups)
    _lock_rows(Reservation, {transfer.reservation.pk for transfer in transfers})
    _lock_rows(Booking, {booking.pk for transfer in transfers for booking in transfer.bookings})
    # The payment email sender can claim a delivery without the order lock.
    list(NotificationDelivery.all_objects.select_for_update().filter(group_id__in=groups).order_by('pk')
         .values_list('pk', flat=True))
    keys = {key for transfer in transfers for key in transfer.hold_keys()}
    lock_booking_resources(
        template_ids={slot.template.pk for slot, _, _ in requests} | {key[5] for key in keys if key[5]},
        coach_ids={coach_id for _, _, coach_id in requests if coach_id} | {key[3] for key in keys},
    )
    return CoachTransferPlanner(
        tenant, exclude_staff_link_id=exclude_staff_link_id, for_hold=for_hold,
    ).plan(requests, required=keys)


def apply_coach_transfers(transfers):
    by_group = defaultdict(list)
    for transfer in transfers:
        row = transfer.reservation
        # A Reservation.save() can recalculate prices. Only write assignment fields.
        updates = {'preferred_coach_id': transfer.coach_id}
        if transfer.coach.schedule_visibility == 'full':
            updates['assignment_unpublished_until'] = None
        Reservation.objects.filter(pk=row.pk).update(**updates)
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
