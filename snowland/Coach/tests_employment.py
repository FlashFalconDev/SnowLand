from datetime import date
from types import SimpleNamespace
from unittest import TestCase


class CoachEmploymentTests(TestCase):
    def test_class_date_must_fall_inside_inclusive_employment_dates(self):
        from .employment import is_employed_on

        first_day = date(2027, 1, 10)
        last_day = date(2027, 2, 10)
        cases = (
            (None, None, date(2027, 1, 9), True),
            (first_day, None, date(2027, 1, 9), False),
            (first_day, last_day, first_day, True),
            (first_day, last_day, last_day, True),
            (None, last_day, date(2027, 2, 11), False),
            (first_day, None, date(2027, 2, 11), True),
        )
        for start, end, lesson_date, eligible in cases:
            with self.subTest(start=start, end=end, lesson_date=lesson_date):
                coach = SimpleNamespace(employment_start=start, employment_end=end)
                self.assertEqual(is_employed_on(coach, lesson_date), eligible)
