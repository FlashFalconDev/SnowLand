"""Import: one customer's full-day and half-day lessons on different days become one group (2026-12-13)."""

from datetime import time, timedelta

from django.test import TestCase

from Coursekit.models import CoursePricing, CourseSession, CourseTemplate
from booking.models import Booking, ReservationGroup
from booking.order_import.validation import ABILITY, DAY, END, FEE, KEY, NAMES, PEOPLE, RECEIVED, RESORT, START, TEMPLATE
from booking.tests_order_import import ImportFixtures

FULL = '單板／私人課／全天'


class FullAndHalfDayImportTests(ImportFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.full = CourseTemplate.objects.create(course_type=self.kind, name='全天', duration_hours=6, max_capacity=6)
        self.full.resorts.add(self.resort)
        CourseSession.objects.create(template=self.full, start_time=time(9), end_time=time(15))
        price = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=1800, peak_season_surcharge=0, additional_person_fee=0, max_capacity=3,
        )
        price.templates.add(self.full)

    def full_row(self, offset, **changes):
        return self.row(**{TEMPLATE: FULL, DAY: self.day + timedelta(days=offset), END: time(15), FEE: 1800, **changes})

    def half_row(self, offset, **changes):
        return self.row(**{DAY: self.day + timedelta(days=offset), FEE: 1000, **changes})

    def merged_preview(self, *rows):
        first, *rest = rows
        return self.preview({**first, RECEIVED: sum(row[FEE] for row in rows)}, *({**row, KEY: first[KEY]} for row in rest))

    def test_different_days_full_and_half_become_one_reservation_with_own_prices(self):
        preview = self.merged_preview(self.full_row(0), self.half_row(1))
        order, = preview['order_results']
        self.assertEqual((order['lessons'], order['amount']), (2, 2800))
        self.assertEqual([item['group'] for item in order['lesson_details']], [1, 1])
        self.assertEqual([item['course_fee'] for item in order['lesson_details']], [1800, 1000])
        self.assertEqual([item['duration_hours'] for item in order['lesson_details']], [6, 3])
        self.assertNotIn('split_reason', [item['code'] for item in order['issues']])
        self.assertEqual(self.commit(preview)['summary']['created'], 1)

        reservation, = ReservationGroup.objects.get().reservations.all()
        self.assertEqual(reservation.course_template, self.full)  # same representative as online booking
        self.assertEqual(reservation.course_fee, 2800)
        bookings = list(reservation.bookings.order_by('date'))
        self.assertEqual([booking.course_template for booking in bookings], [self.full, self.template])
        self.assertEqual([booking.fee_snapshot['course'] for booking in bookings], [1800, 1000])

    def test_same_day_full_and_half_stay_separate(self):
        CourseSession.objects.create(template=self.template, start_time=time(15), end_time=time(18))
        preview = self.merged_preview(self.full_row(0), self.half_row(0, **{START: time(15), END: time(18)}))
        order, = preview['order_results']
        self.assertEqual([item['group'] for item in order['lesson_details']], [1, 2])

    def test_different_people_split_even_across_templates(self):
        preview = self.merged_preview(self.full_row(0), self.half_row(1, **{PEOPLE: 1, ABILITY: '等級 0:1', NAMES: '學員一'}))
        order, = preview['order_results']
        self.assertEqual([item['group'] for item in order['lesson_details']], [1, 2])

    def test_scheduler_keeps_one_coach_across_mixed_templates(self):
        coach = self.coach()  # also turns automatic scheduling on
        self.occupy_coach(self.coach('另一位教練'), self.day + timedelta(days=1))  # a second coach exists but is busy on day 2
        preview = self.merged_preview(self.full_row(0), self.half_row(1), self.full_row(2))
        result, = self.commit(preview)['commit_results']
        self.assertEqual([row['status'] for row in result['scheduling']], ['assigned'] * 3)
        self.assertNotIn('split_coaches', [item['code'] for item in result['issues']])
        reservation, = ReservationGroup.objects.get(pk=result['order_id']).reservations.all()
        self.assertEqual(reservation.bookings.count(), 3)
        self.assertEqual(reservation.preferred_coach, coach)
