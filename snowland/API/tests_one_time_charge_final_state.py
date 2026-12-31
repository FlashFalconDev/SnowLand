"""Compare charge reconciliation against final-state totals across edit histories."""

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, time, timedelta
from random import Random
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from API.manual_notifications import NotificationConflict
from API.order_amendments import validate_split_amendment
from booking.one_time_charges import (
    amended_allocations, merge_allocations, seed_allocations, select_owned_charges,
    split_allocations, store_allocations,
)
from booking.split_history import SPLIT_AMENDMENT_MESSAGE


class OrderHistory:
    """In-memory order with a common designation receipt and separate equipment purchases."""

    def __init__(self):
        self.groups = {key: SimpleNamespace(pk=key, group_id=1, status='completed') for key in (1, 2)}
        self.rows = {}
        self.next_lesson = 0
        self.joined = True
        self.designations = {1: 1, 2: 1}
        self.assistance = {1: True, 2: False}
        for home in (1, 2):
            for _ in range(3):
                self.add(home)
        self.sync(self.groups[1])
        self.sync(self.groups[2])

    def add(self, home):
        self.next_lesson += 1
        key = self.next_lesson
        self.rows[key] = SimpleNamespace(
            pk=key, date=date(2027, 2, 1) + timedelta(days=key), start_time=time(9), home=home,
            reservation=self.groups[1 if self.joined else home], one_time_charge_allocations=None,
        )

    def lessons(self, group):
        return [row for row in self.rows.values() if row.reservation is group]

    def sync(self, group):
        homes = (1, 2) if self.joined and group.pk == 1 else (group.pk,)
        coach = self.designations[homes[0]]
        equipment = sum(self.assistance[home] for home in homes)
        rows = self.lessons(group)
        group.is_preferred_coach = bool(coach)
        group.preferred_coach_id = coach or 1
        group.course_fee = len(rows) * 10000
        group.coach_fee = sum(1000 for row in rows if self.designations[row.home])
        group.equipment_rental_fee = equipment * 1200
        group.equipment = 'purchaseAssistanceTime' if equipment else None
        group.need_equipment = bool(equipment)
        group.equipment_assistance_time_slot_id = 1 if equipment else None
        group.equipment_assistance_time_label = '08:00' if equipment else ''
        for row in rows:
            row.reservation_id = group.pk
            row.fee_snapshot = {'course': 10000, 'coach': 1000 if self.designations[row.home] else 0}

    def apply(self, action):
        operation, home = action[:2]
        if operation == 'split':
            group = self.groups[1]
            rows = self.lessons(group)
            records = split_allocations(seed_allocations(group, rows))
            store_allocations(rows, records, record_empty=True)
            for row in rows:
                row.reservation = self.groups[row.home]
            self.joined = False
            for group in self.groups.values():
                self.sync(group)
            return
        if operation == 'merge':
            target, source = self.groups.values()
            merge_allocations(source, self.lessons(source), target, self.lessons(target))
            for row in self.lessons(source):
                row.reservation = target
            self.joined = True
            self.sync(target)
            return

        group = self.groups[1 if self.joined else home]
        order_bookings = list(self.rows.values())
        old = {row.pk: row for row in self.lessons(group)}
        if operation == 'add':
            self.add(home)
        elif operation == 'remove':
            del self.rows[action[2]]
        elif operation == 'designate':
            self.designations[home] = action[2]
        elif operation == 'equipment':
            self.assistance[home] = action[2]
        else:
            raise AssertionError(action)
        self.sync(group)
        item = {
            'is_preferred_coach': group.is_preferred_coach, 'preferred_coach_id': group.preferred_coach_id,
            'coach_fee': group.coach_fee, 'equipment_fee': group.equipment_rental_fee, 'equipment': group.equipment,
            'equipment_assistance_time_slot_id': group.equipment_assistance_time_slot_id,
            'equipment_assistance_time_label': group.equipment_assistance_time_label,
        }
        rows = self.lessons(group)
        records = amended_allocations(group, old, rows, item, order_bookings=order_bookings)
        store_allocations(rows, records)

    def available(self):
        actions = []
        if self.joined:
            actions.append(('split', 1))
        elif len(set(self.designations.values())) == 1:
            actions.append(('merge', 1))
        for home in self.groups:
            actions.append(('add', home))
            rows = [row.pk for row in self.rows.values() if row.home == home]
            if len(rows) > 1:
                actions.extend(('remove', home, pk) for pk in rows)
            if not self.joined:
                actions.extend(('designate', home, coach) for coach in (0, 1, 2))
                actions.append(('equipment', home, not self.assistance[home]))
        return actions

    def signature(self):
        return (self.joined, tuple(self.designations.values()), tuple(self.assistance.values()),
                tuple(sum(row.home == home for row in self.rows.values()) for home in self.groups))

    def expected_payroll(self):
        # The customer selected each coach once for the original charge, even across split groups.
        result = Counter((coach, 'specified') for coach in set(self.designations.values()) if coach)
        for home, purchased in self.assistance.items():
            if purchased:
                result[self.designations[home] or 1, 'assistance'] += 1
        return result

    def payroll(self):
        candidates = defaultdict(list)
        for row in self.rows.values():
            for entry in row.one_time_charge_allocations or ():
                if not entry.get('inactive') and (entry['kind'] == 'specified' or 'service' in entry):
                    candidates[entry['key']].append((row, entry))
        result = Counter()
        for coach in (1, 2):
            owned = select_owned_charges(candidates, {}, self.rows, SimpleNamespace(pk=coach))
            for (_, kind), keys in owned.items():
                result[coach, kind] += len(keys)
        return result


class OneTimeChargeFinalStateTests(SimpleTestCase):
    @patch('booking.one_time_charges.Booking.all_objects.bulk_update')
    @patch('Coach.payroll.lesson_pay_rules', side_effect=lambda rows, coach: {
        row.pk: SimpleNamespace(specified_fee=500) for row in rows
    })
    def test_fixed_seed_edit_sequences_pay_only_for_the_final_state(self, _pay_rules, _bulk_update):
        random = Random(19432404)
        by_state = {}
        comparisons = operation_count = 0
        operations = Counter()
        for serial in range(600):
            order = OrderHistory()
            trace = [('split', 1)]
            order.apply(trace[0])
            for _ in range(random.randint(2, 5)):
                action = random.choice(order.available())
                order.apply(action)
                trace.append(action)
            with self.subTest(serial=serial, trace=trace):
                current = order.payroll()
                self.assertEqual(current, order.expected_payroll())
                signature = order.signature()
                if signature in by_state and by_state[signature][0] != trace:
                    self.assertEqual(current, by_state[signature][1])
                    comparisons += 1
                by_state[signature] = (trace, current)
            operations.update(action[0] for action in trace)
            operation_count += len(trace)
        self.assertGreaterEqual(comparisons, 100)
        self.assertEqual(set(operations), {'add', 'remove', 'designate', 'equipment', 'split', 'merge'})
        print(f'Final-state charge oracle: seed 19432404, 600 histories, {operation_count} actions, '
              f'{len(by_state)} final states, {comparisons} comparisons across different histories')

    @patch('booking.one_time_charges.Booking.all_objects.bulk_update')
    @patch('booking.one_time_charges.unverified_merged_fees', return_value=())
    @patch('API.order_amendments.was_manually_split', return_value=True)
    @patch('Coach.payroll.lesson_pay_rules', side_effect=lambda rows, coach: {
        row.pk: SimpleNamespace(specified_fee=500) for row in rows
    })
    def test_fixed_seed_split_fallback_and_completion_order(self, _pay_rules, _split_evidence, _origins, _update):
        random = Random(19432405)
        counts = Counter()
        for serial in range(600):
            order = OrderHistory()
            fixture = serial % 3
            if fixture == 0:  # No designation at checkout.
                order.designations = {1: 0, 2: 0}
            if fixture == 2:  # Two independently purchased groups merged before splitting.
                order.joined = False
                order.assistance[2] = True
                for row in order.rows.values():
                    row.reservation = order.groups[row.home]
                for group in order.groups.values():
                    order.sync(group)
                order.apply(('merge', 1))
            order.sync(order.groups[1])
            order.apply(('split', 1))
            for _ in range(random.randint(2, 5)):
                edits = [action for action in order.available() if action[0] not in ('designate', 'equipment')]
                edits.extend((action, home) for action in ('change_designation', 'change_purchase', 'change_slot')
                             for home in (1, 2))
                operation, home, *args = random.choice(edits)
                group = order.groups[1 if order.joined else home]
                if operation.startswith('change_'):
                    before = deepcopy([(row.pk, row.one_time_charge_allocations) for row in order.rows.values()])
                    purchase_edit = {
                        'change_designation': {'is_preferred_coach': not group.is_preferred_coach},
                        'change_purchase': {'equipment': None if group.equipment else 'purchaseAssistanceTime'},
                        'change_slot': {'equipment_assistance_time_slot_id': 99},
                    }[operation]
                    group.resort_id = 1
                    with self.assertRaisesMessage(NotificationConflict, SPLIT_AMENDMENT_MESSAGE):
                        validate_split_amendment(SimpleNamespace(pk=1),
                            [{'reservation_id': group.pk, **purchase_edit}], order.groups)
                    self.assertEqual(before, [(row.pk, row.one_time_charge_allocations) for row in order.rows.values()])
                    counts['blocked'] += 1
                else:
                    order.apply((operation, home, *args))
                    counts['allowed'] += 1

            groups = [1] if order.joined else random.sample([1, 2], 2)
            for group in order.groups.values():
                group.status = 'manually_assigned'
            sources = defaultdict(list)
            for row in order.rows.values():
                for entry in row.one_time_charge_allocations or ():
                    if entry['kind'] == 'specified' or 'service' in entry:
                        sources[entry['key']].append((row, entry))
            claimed = {}
            for index, home in enumerate(groups):
                group = order.groups[home]
                group.status = 'completed'
                visible = {row.pk for row in order.lessons(group)}
                owned = select_owned_charges(sources, claimed, visible, SimpleNamespace(pk=1))
                actual = Counter({key: sum(len(keys) for (_, kind), keys in owned.items() if kind == key)
                                  for key in ('specified', 'assistance')})
                if fixture == 2:
                    expected = Counter(specified=2, assistance=2) if order.joined else Counter(specified=1, assistance=1)
                else:
                    expected = Counter(specified=int(fixture == 1 and index == 0),
                                       assistance=int(home == 1))
                self.assertEqual(+actual, +expected, (serial, fixture, home, index, groups))
                claimed.update((key, None) for keys in owned.values() for key in keys)
                counts['pay_periods'] += 1
        self.assertGreater(counts['blocked'], 500)
        self.assertGreater(counts['allowed'], 500)
        print(f'Split fallback oracle: seed 19432405, 600 histories, {dict(counts)}, zero differences')
