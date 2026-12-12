"""Import: one customer's full-day and half-day lessons on different days become one group (2026-12-13)."""

from datetime import time, timedelta

from django.test import TestCase

from Resorts.models import ResortFee, Resorts
from Coursekit.models import CoursePricing, CourseSession, CourseTemplate, CourseType
from booking.scheduler import reassign_single_reservation
from booking.models import Booking, Reservation, ReservationGroup
from Coach.models import Coach, CoachCourseLevel, CoachResort
from booking.order_import.validation import ABILITY, COACH_FEE, CUSTOMER_COACH, DAY, END, EQUIPMENT, FEE, ORIGINAL, KEY, NAMES, PEOPLE, RECEIVED, RESORT, START, TEMPLATE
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

    def level_coach(self, name, level):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        coach = Coach.objects.create(client=self.tenant, name=name, languages=['zh'], availability_status='active')
        coach.campuses.add(self.campus)
        CoachResort.objects.create(coach=coach, resort=self.resort, assignment_score=1)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.kind, ability_levels=['level1'], price_level=level)
        return coach

    def use_only(self, *coaches):
        Coach.objects.exclude(pk__in=[coach.pk for coach in coaches]).delete()

    def reservations_of(self, result):
        return list(ReservationGroup.objects.get(pk=result['order_id']).reservations.order_by('pk'))

    def test_non_consecutive_days_get_one_coach_when_a_shared_coach_exists(self):
        first, second = self.coach('甲教練'), self.coach('乙教練')
        self.use_only(first, second)
        preview = self.merged_preview(self.full_row(0), self.half_row(2))  # Day 1 full + Day 3 half
        self.assertEqual([item['group'] for item in preview['order_results'][0]['lesson_details']], [1, 1])
        result, = self.commit(preview)['commit_results']
        self.assertEqual([row['status'] for row in result['scheduling']], ['assigned'] * 2)
        self.assertNotIn('split_coaches', [item['code'] for item in result['issues']])
        reservation, = self.reservations_of(result)
        self.assertEqual(reservation.bookings.count(), 2)

    def test_high_threshold_full_day_and_low_threshold_half_day_share_the_qualified_coach(self):
        self.full.minimum_coach_price_level = 'Lv2'
        self.full.save(update_fields=['minimum_coach_price_level'])
        high, low = self.level_coach('高階教練', 'Lv2'), self.level_coach('低階教練', 'Lv1')
        self.use_only(high, low)
        result, = self.commit(self.merged_preview(self.full_row(0), self.half_row(1)))['commit_results']
        reservation, = self.reservations_of(result)
        self.assertEqual(reservation.preferred_coach, high)
        self.assertNotIn('split_coaches', [item['code'] for item in result['issues']])

    def test_coach_is_split_only_when_the_qualified_coach_is_busy_on_the_half_day(self):
        self.full.minimum_coach_price_level = 'Lv2'
        self.full.save(update_fields=['minimum_coach_price_level'])
        high, low = self.level_coach('高階教練', 'Lv2'), self.level_coach('低階教練', 'Lv1')
        self.use_only(high, low)
        self.occupy_coach(high, self.day + timedelta(days=1))
        result, = self.commit(self.merged_preview(self.full_row(0), self.half_row(1)))['commit_results']
        first, second = self.reservations_of(result)
        self.assertEqual((first.preferred_coach, second.preferred_coach), (high, low))
        self.assertIn('split_coaches', [item['code'] for item in result['issues']])

    def test_different_resorts_and_course_types_still_split_in_the_import_flow(self):
        other_kind = CourseType.objects.create(category=self.kind.category, name='團體課')
        other = CourseTemplate.objects.create(course_type=other_kind, name='團體上午', duration_hours=3, max_capacity=6)
        other.resorts.add(self.resort)
        CourseSession.objects.create(template=other, start_time=time(9), end_time=time(12))
        price = CoursePricing.objects.create(resort=self.resort, base_price_off_peak=900, peak_season_surcharge=0,
                                             additional_person_fee=0, max_capacity=3)
        price.templates.add(other)
        preview = self.merged_preview(self.half_row(0), self.half_row(1, **{TEMPLATE: '單板／團體課／團體上午', FEE: 900}))
        self.assertEqual([item['group'] for item in preview['order_results'][0]['lesson_details']], [1, 2])
        self.assertIn('課程類型不同', ' '.join(item['message_zh'] for item in preview['order_results'][0]['issues']))

        second_resort = Resorts.objects.create(client=self.tenant, name='snow2', display_name='第二雪場', auto_scheduling_enabled=False)
        self.campus.resorts.add(second_resort)
        self.template.resorts.add(second_resort)
        price2 = CoursePricing.objects.create(resort=second_resort, base_price_off_peak=1100, peak_season_surcharge=0,
                                              additional_person_fee=0, max_capacity=3)
        price2.templates.add(self.template)
        preview = self.merged_preview(self.half_row(0, **{KEY: 'R2'}), self.half_row(1, **{KEY: 'R2', RESORT: 'snow2', FEE: 1100}))
        self.assertEqual([item['group'] for item in preview['order_results'][0]['lesson_details']], [1, 2])

    def test_assistance_fee_is_charged_once_for_the_merged_group(self):
        preview = self.merged_preview(
            self.full_row(0, **{EQUIPMENT: '加購協助時間', ORIGINAL: 2800, FEE: 2800}),
            self.half_row(1, **{EQUIPMENT: '加購協助時間', ORIGINAL: 1000}),
        )
        order, = preview['order_results']
        self.assertEqual([item['group'] for item in order['lesson_details']], [1, 1])
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        reservation, = ReservationGroup.objects.get().reservations.all()
        self.assertEqual(reservation.equipment_rental_fee, 1000)  # one assistance fee, not one per lesson
        self.assertEqual(reservation.course_fee, 2800)

    def test_designated_coach_fees_are_summed_in_the_merged_group(self):
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=100)
        coach = self.coach()
        preview = self.merged_preview(
            self.full_row(0, **{CUSTOMER_COACH: coach.pk, COACH_FEE: 100, ORIGINAL: 1900, FEE: 1900}),
            self.half_row(1, **{CUSTOMER_COACH: coach.pk, COACH_FEE: 100, ORIGINAL: 1100, FEE: 1100}),
        )
        order, = preview['order_results']
        self.assertEqual([item['group'] for item in order['lesson_details']], [1, 1])
        self.assertEqual(self.commit(preview)['summary']['created'], 1)
        reservation, = ReservationGroup.objects.get().reservations.all()
        self.assertEqual((reservation.course_fee, reservation.coach_fee), (2800, 200))
        self.assertEqual(reservation.preferred_coach, coach)

    def test_coach_refusal_splits_by_lesson_instead_of_manual_when_no_single_coach_fits(self):
        self.full.minimum_coach_price_level = 'Lv2'
        self.full.save(update_fields=['minimum_coach_price_level'])
        high, other_high, low = self.level_coach('高階甲', 'Lv2'), self.level_coach('高階乙', 'Lv2'), self.level_coach('低階', 'Lv1')
        self.use_only(high, other_high, low)
        self.occupy_coach(other_high, self.day + timedelta(days=1))
        result, = self.commit(self.merged_preview(self.full_row(0), self.half_row(1)))['commit_results']
        reservation, = self.reservations_of(result)
        self.assertEqual(reservation.preferred_coach, high)

        reservation.rejected_coaches.add(high)  # high refuses; other_high cannot take the half day, low cannot take the full day
        self.assertTrue(reassign_single_reservation(reservation.pk))
        first, second = self.reservations_of(result)
        self.assertEqual((first.preferred_coach, second.preferred_coach), (other_high, low))
        self.assertEqual({first.status, second.status}, {'auto_assigned'})
        self.assertEqual(Booking.objects.filter(reservation__group_id=result['order_id'], is_scheduled=True).count(), 2)

    def test_coach_refusal_with_nobody_available_still_goes_to_manual(self):
        self.full.minimum_coach_price_level = 'Lv2'
        self.full.save(update_fields=['minimum_coach_price_level'])
        high, low = self.level_coach('高階', 'Lv2'), self.level_coach('低階', 'Lv1')
        self.use_only(high, low)
        result, = self.commit(self.merged_preview(self.full_row(0), self.half_row(1)))['commit_results']
        reservation, = self.reservations_of(result)
        reservation.rejected_coaches.add(high)
        self.assertFalse(reassign_single_reservation(reservation.pk))
        reservation, = self.reservations_of(result)
        self.assertIn(reservation.status, ('manual_assignment_needed', 'auto_assignment_failed'))

    def test_multi_day_photo_refusal_without_replacement_is_not_a_fake_success(self):
        high = self.coach('攝影師')
        self.use_only(high)
        result, = self.commit(self.merged_preview(self.full_row(0), self.half_row(1)))['commit_results']
        reservation, = self.reservations_of(result)
        Booking.objects.filter(reservation=reservation).update(course_name='旅拍')  # multi-day photo reservation
        reservation.rejected_coaches.add(high)
        self.assertFalse(reassign_single_reservation(reservation.pk))
        reservation, = self.reservations_of(result)
        self.assertIn(reservation.status, ('manual_assignment_needed', 'auto_assignment_failed'))
        self.assertNotEqual(reservation.status, 'created')

    # 併組與規則 1A（最多換一次教練、不准 A→B→A）合併後的互動（合併 #215，2026-12-13）。
    def lv2_full(self):
        self.full.minimum_coach_price_level = 'Lv2'
        self.full.save(update_fields=['minimum_coach_price_level'])
        high, low = self.level_coach('高階教練', 'Lv2'), self.level_coach('低階教練', 'Lv1')
        self.use_only(high, low)
        return high, low

    def coach_sequence(self, preview):
        details = preview['order_results'][0]['lesson_details']
        return [item['coach'] for item in sorted(details, key=lambda item: item['date'])]

    def switches(self, names):
        names = [name for name in names if name]
        return sum(1 for left, right in zip(names, names[1:]) if left != right)

    def test_merged_group_prefers_one_coach_for_every_lesson(self):
        high, _low = self.lv2_full()
        preview = self.merged_preview(self.full_row(0), self.half_row(1), self.full_row(2))
        self.assertEqual(self.coach_sequence(preview), [high.name] * 3)
        self.assertEqual([item['group'] for item in preview['order_results'][0]['lesson_details']], [1, 1, 1])

    def test_forced_switch_changes_coach_at_most_once(self):
        high, low = self.lv2_full()
        self.occupy_coach(high, self.day + timedelta(days=2))  # 高階教練第 3 天沒空，只能換低階教練
        preview = self.merged_preview(self.full_row(0), self.half_row(1), self.half_row(2))
        names = self.coach_sequence(preview)
        self.assertEqual(names[0], high.name)
        self.assertEqual(names[-1], low.name)
        self.assertEqual(self.switches(names), 1)

    def test_split_never_produces_a_b_a(self):
        high, low = self.lv2_full()
        # 第 1、3 天全天只有高階教練有資格；第 2 天高階教練沒空 → 逐堂拆會變成 高→低→高（A→B→A），1A 不准。
        self.occupy_coach(high, self.day + timedelta(days=1))
        preview = self.merged_preview(self.full_row(0), self.half_row(1), self.full_row(2))
        names = self.coach_sequence(preview)
        self.assertLessEqual(self.switches(names), 1)
        assigned = [name for name in names if name]
        self.assertNotEqual(assigned, [high.name, low.name, high.name])
        # 被擋下的那一堂要轉人工並說明原因，而不是靜默違規。
        self.assertIn(None, names)
        codes = [item['code'] for item in preview['order_results'][0]['issues']]
        self.assertIn('no_available_coach', codes)
