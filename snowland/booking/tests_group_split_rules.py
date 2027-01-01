from datetime import date
from types import SimpleNamespace
from unittest import TestCase

from booking.group_split import FEE_FIELDS, SplitBlocked, check_split_staffing, plan_split_finances, partition_lessons


class GroupSplitRuleTests(TestCase):
    def setUp(self):
        self.lessons = [
            SimpleNamespace(pk=10, date=date(2027, 1, 1), start_time=9, fee_snapshot={'course': 1800}),
            SimpleNamespace(pk=20, date=date(2027, 1, 2), start_time=9, fee_snapshot={'course': 1001}),
            SimpleNamespace(pk=30, date=date(2027, 1, 2), start_time=14, fee_snapshot={'course': 1000}),
            SimpleNamespace(pk=40, date=date(2027, 1, 3), start_time=9, fee_snapshot={'course': 1800}),
        ]
        self.reservation = SimpleNamespace(
            **{field: 0 for field in FEE_FIELDS}, discount_code='', discount_name='',
            equipment=None, need_equipment=False, equipment_assistance_time_slot_id=None,
            equipment_assistance_time_label='',
        )
        self.reservation.course_fee = self.reservation.total_fee = self.reservation.payment_amount = 5601
        self.reservation.addon_fee = None

    def test_explicit_selection_conserves_nonuniform_amounts_and_ids(self):
        retained, moved = partition_lessons(self.lessons, [30, 20])
        self.assertEqual([row.pk for row in retained], [10, 40])
        self.assertEqual([row.pk for row in moved], [20, 30])
        check_split_staffing(retained, moved, 1, 2)
        prices = plan_split_finances(self.reservation, retained, moved, {}).prices
        self.assertEqual([part['payment_amount'] for part in prices], [3600, 2001])
        for field in FEE_FIELDS:
            self.assertEqual(sum(part[field] or 0 for part in prices), getattr(self.reservation, field) or 0)

    def test_same_day_partial_cannot_change_coach(self):
        retained, moved = partition_lessons(self.lessons, [20])
        check_split_staffing(retained, moved, 1, 1)
        with self.assertRaises(SplitBlocked) as error:
            check_split_staffing(retained, moved, 1, 2)
        self.assertEqual(error.exception.code, 'same_day_coach')

    def test_no_proportional_allocation_for_unknown_legacy_or_negotiated_amounts(self):
        retained, moved = partition_lessons(self.lessons, [20, 30])
        self.reservation.payment_amount = 5000
        self.assertIn('fee_source_required', plan_split_finances(self.reservation, retained, moved, {}).blockers)
        self.reservation.payment_amount = 5601
        self.lessons[1].fee_snapshot = {'course': 1000}
        self.assertIn('fee_source_required', plan_split_finances(self.reservation, retained, moved, {}).blockers)

    def test_allocation_rejects_forged_lesson_and_keeps_bundled_charge_with_service(self):
        retained, moved = partition_lessons(self.lessons, [20, 30])
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.addon_fee = 1200
        self.reservation.total_fee = self.reservation.payment_amount = 6801
        args = self.reservation, retained, moved
        with self.assertRaises(SplitBlocked) as error:
            plan_split_finances(*args, {'addon_booking_id': 999})
        self.assertEqual(error.exception.code, 'invalid_allocation')
        allocation = {'equipment_booking_id': 10, 'addon_booking_id': 20, 'reference': 'synthetic-proof'}
        self.assertIn('bundled_equipment', plan_split_finances(*args, allocation, bundled_equipment=True).blockers)
        plan = plan_split_finances(*args, {**allocation, 'equipment_booking_id': 20}, bundled_equipment=True)
        self.assertFalse(plan.blockers)
        self.assertEqual([part['addon_fee'] for part in plan.prices], [None, 1200])
        self.assertEqual([part['equipment'] for part in plan.equipment], [None, 'purchaseAssistanceTime'])
        self.assertNotIn('equipment', plan.snapshots[20])

    def test_existing_addon_marker_defaults_to_its_own_lesson(self):
        self.lessons[1].fee_snapshot['addon'] = 1200
        self.reservation.addon_fee = 1200
        self.reservation.total_fee = self.reservation.payment_amount = 6801
        retained, moved = partition_lessons(self.lessons, [20])
        plan = plan_split_finances(self.reservation, retained, moved, {})
        self.assertFalse(plan.blockers)
        self.assertEqual(plan.requirements['addon']['default_booking_id'], 20)
        self.assertEqual([part['addon_fee'] for part in plan.prices], [None, 1200])

    def test_verified_included_assistance_and_original_addon_follow_one_lesson(self):
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.equipment_assistance_time_slot_id = 7
        self.reservation.addon_fee = 1200
        self.reservation.total_fee = self.reservation.payment_amount = 6801
        self.lessons[1].one_time_charge_allocations = [{
            'kind': 'assistance', 'key': 'qa-original-assistance', 'amount': 0, 'included_addon': 1200,
            'service': {'equipment': 'purchaseAssistanceTime', 'need_equipment': True,
                        'equipment_assistance_time_slot_id': 7, 'equipment_assistance_time_label': 'QA'},
        }]
        retained, moved = partition_lessons(self.lessons, [20, 30])
        plan = plan_split_finances(self.reservation, retained, moved, {})
        self.assertFalse(plan.blockers)
        self.assertEqual([part['addon_fee'] for part in plan.prices], [None, 1200])
        self.assertEqual([part['equipment_rental_fee'] for part in plan.prices], [0, 0])
        self.assertEqual([part['equipment_assistance_time_slot_id'] for part in plan.equipment], [None, 7])
        forged = plan_split_finances(self.reservation, retained, moved, {'addon_booking_id': 10, 'reference': 'QA'})
        self.assertIn('bundled_equipment', forged.blockers)
