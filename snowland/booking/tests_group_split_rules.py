from datetime import date
from types import SimpleNamespace
from unittest import TestCase

from booking.group_split import FEE_FIELDS, SplitBlocked, check_split_staffing, exact_split_prices, partition_lessons


class GroupSplitRuleTests(TestCase):
    def setUp(self):
        self.lessons = [
            SimpleNamespace(pk=10, date=date(2027, 1, 1), fee_snapshot={'course': 1800}),
            SimpleNamespace(pk=20, date=date(2027, 1, 2), fee_snapshot={'course': 1001}),
            SimpleNamespace(pk=30, date=date(2027, 1, 2), fee_snapshot={'course': 1000}),
            SimpleNamespace(pk=40, date=date(2027, 1, 3), fee_snapshot={'course': 1800}),
        ]
        self.reservation = SimpleNamespace(
            **{field: 0 for field in FEE_FIELDS}, discount_code='', discount_name='',
        )
        self.reservation.course_fee = self.reservation.total_fee = self.reservation.payment_amount = 5601
        self.reservation.addon_fee = None

    def test_explicit_selection_conserves_nonuniform_amounts_and_ids(self):
        retained, moved = partition_lessons(self.lessons, [30, 20])
        self.assertEqual([row.pk for row in retained], [10, 40])
        self.assertEqual([row.pk for row in moved], [20, 30])
        check_split_staffing(retained, moved, 1, 2)
        prices = exact_split_prices(self.reservation, retained, moved)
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
        with self.assertRaises(SplitBlocked):
            exact_split_prices(self.reservation, retained, moved)
        self.reservation.payment_amount = 5601
        self.lessons[1].fee_snapshot = {'course': 1000}
        with self.assertRaises(SplitBlocked):
            exact_split_prices(self.reservation, retained, moved)
