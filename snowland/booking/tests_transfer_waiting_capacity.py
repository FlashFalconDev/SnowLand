"""Check the real transfer guard against an independent small-schedule oracle."""

from collections import defaultdict
from datetime import date, time
from random import Random
from types import SimpleNamespace

from django.test import SimpleTestCase

from .capacity import Slot
from .designated_coach_transfer import CoachTransferPlanner
from .transfer_availability import WaitingLessons


DAY = date(2027, 2, 1)
SLOTS = ((DAY, time(9), time(13)), (DAY, time(13), time(17)), (DAY, time(9), time(17)))


def overlaps(left, right):
    return left[0] == right[0] and left[1] < right[2] and right[1] < left[2]


def exhaustive_capacity(demands, occupied):
    busy = defaultdict(list, {coach: list(slots) for coach, slots in occupied.items()})
    best = 0

    def visit(index, assigned):
        nonlocal best
        if assigned + len(demands) - index <= best:
            return
        if index == len(demands):
            best = assigned
            return
        demand = demands[index]
        for coach in demand.coaches:
            if not any(overlaps(slot, previous) for slot in demand.slots for previous in busy[coach]):
                busy[coach].extend(demand.slots)
                visit(index + 1, assigned + 1)
                del busy[coach][-len(demand.slots):]
        visit(index + 1, assigned)

    visit(0, 0)
    return best


class SyntheticAvailability:
    def __init__(self, occupied, demands):
        self.occupied = occupied
        self.demands = demands

    def on_leave(self, coach_id, day):
        return False

    def busy(self, assignments=None, extra=()):
        assignments = assignments or {}
        busy = defaultdict(list)
        for reservation, coach, slot in self.occupied:
            busy[assignments.get(reservation, coach)].append(slot)
        for coach, slot in extra:
            busy[coach].append(slot)
        return busy

    def waiting_demands(self, check):
        return self.demands


class MixedWaitingCapacityTests(SimpleTestCase):
    def test_mixed_half_day_and_full_day_transfers_never_reduce_exhaustive_capacity(self):
        rng = Random(20261231)
        compared = allowed = needing_rejection = 0
        for _ in range(6000):
            coaches = list(range(1, rng.randint(3, 5) + 1))
            original = rng.choice(SLOTS)
            occupied = [(1, 1, original)]
            for reservation in range(2, 2 + rng.randint(0, 2)):
                coach = rng.choice(coaches[1:])
                slot = rng.choice(SLOTS)
                if not any(coach == current and overlaps(slot, existing) for _, current, existing in occupied):
                    occupied.append((reservation, coach, slot))
            demands = [WaitingLessons((rng.choice(SLOTS),), set(rng.sample(coaches, rng.randint(1, len(coaches)))))
                       for _ in range(rng.randint(1, 6))]
            for_hold = rng.random() < .3
            planner = CoachTransferPlanner(None, for_hold=for_hold, check=lambda: None)
            planner.availability = availability = SyntheticAvailability(occupied, demands)
            planner.busy = availability.busy()
            candidates = [SimpleNamespace(pk=coach) for coach in coaches[1:]
                          if not any(overlaps(original, slot) for slot in planner.busy[coach])]
            part = SimpleNamespace(reservation=SimpleNamespace(pk=1, preferred_coach_id=1),
                                   slots=(original,), coaches=candidates)
            requests = [(Slot(SimpleNamespace(shared_class_enabled=False), *original), 'resort', 1)]
            permits = planner._solution_check([part], {1: [original]}, requests, include_support=False)
            baseline = exhaustive_capacity(demands, planner.busy)
            for coach in candidates:
                incoming = [(1, original)]
                after = (availability.busy(extra=incoming + [(coach.pk, original)]) if for_hold
                         else availability.busy({1: coach.pk}, extra=incoming))
                reduces_capacity = exhaustive_capacity(demands, after) < baseline
                accepted = permits([coach])
                compared += 1
                allowed += accepted
                needing_rejection += reduces_capacity
                self.assertFalse(accepted and reduces_capacity, (demands, occupied, original, for_hold, coach.pk))
        self.assertGreater(compared, 10000)
        self.assertGreater(allowed, 0)
        self.assertGreater(needing_rejection, 0)
