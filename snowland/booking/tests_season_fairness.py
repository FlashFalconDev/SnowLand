from datetime import date, time
from decimal import Decimal

from django.test import TestCase

from Client.models import ModuleInfo, ModuleSetting
from Client.tenant_settings import (
    parse_fairness_band_hours, parse_season_month_day, scheduler_fairness_settings,
)
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coursekit.models import CourseCategory, CourseTemplate, CourseType

from . import order_scheduler
from .models import Booking, Reservation
from .scheduler import _no_deadline, assign_coachs, reassign_single_reservation
from .season_fairness import display_season, load_season_fairness, season_bounds
from .tests_order_scheduler import DAYS, SchedulerOrders

# The test clock is 2027-10-01 (before the season); DAYS are 2027-11-11..13.
SEASON_DAY = date(2027, 12, 1)  # Same default season (2027-11-01..2028-04-30), another week.


class SeasonFairnessTestMixin(SchedulerOrders):
    def configure(self, **values):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})
        ModuleSetting.objects.update_or_create(client=self.tenant, module=module, defaults={'settings': values})

    def hours(self, coach, hours, *, day=SEASON_DAY, status='auto_assigned', **fields):
        """Give ``coach`` a counted season lesson of ``hours`` (whole hours from 08:00)."""
        return self.reservation_for([(day, 8, 8 + hours)], coach=coach, status=status, **fields)

    def target(self, day=DAYS[0], template=None, **fields):
        return self.reservation_for([(day, 9, 13)], template=template, **fields)

    def assigned(self, reservation):
        reservation.refresh_from_db()
        return reservation.preferred_coach_id

    def via_greedy(self, reservation):
        success, report = assign_coachs([reservation], fallback=False)
        self.assertTrue(success, report)
        return self.assigned(reservation)

    def via_optimiser(self, reservation):
        bookings = order_scheduler._bookings([reservation.pk])
        parts = order_scheduler._new_parts([reservation], bookings, _no_deadline)
        days = {b.date for lessons in bookings.values() for b in lessons}
        solution = order_scheduler._solve(parts, self.tenant.pk, days, _no_deadline)
        self.assertIsNotNone(solution)
        return solution[0].pk

    def via_rejection(self, reservation):
        Reservation.objects.filter(pk=reservation.pk).update(status='pending_coach_confirmation')
        self.assertTrue(reassign_single_reservation(reservation.pk))
        return self.assigned(reservation)

    def assert_all_paths(self, expected, **target_fields):
        for path in (self.via_greedy, self.via_optimiser, self.via_rejection):
            with self.subTest(path=path.__name__):
                reservation = self.target(**target_fields)
                self.assertEqual(path(reservation), expected.pk)
                Reservation.objects.filter(pk=reservation.pk).delete()


class SeasonFairnessRankingTests(SeasonFairnessTestMixin, TestCase):
    def test_gap_above_band_goes_to_the_lighter_coach_on_all_three_paths(self):
        self.hours(self.first, 3)
        # Weekly loads tie (the lesson is in another week), so before this change coach 1 won by pk.
        self.assert_all_paths(self.second)

    def test_gap_of_exactly_two_hours_is_a_tie_decided_by_course_order_then_weight_then_pk(self):
        self.hours(self.first, 2)
        self.assert_all_paths(self.first)  # pk
        CoachResort.objects.filter(coach__in=[self.first, self.third]).update(assignment_score=5)
        self.assert_all_paths(self.second)  # 分派權重 (resort weight): lower wins
        CoachCourseLevel.objects.filter(coach=self.third).update(course_order=-1)
        self.assert_all_paths(self.third)  # 接課順序 before 權重

    def test_weight_never_beats_a_season_gap(self):
        self.hours(self.first, 5)
        self.hours(self.third, 5)
        CoachResort.objects.filter(coach=self.second).update(assignment_score=99)
        CoachCourseLevel.objects.filter(coach=self.second).update(course_order=9)
        self.assert_all_paths(self.second)

    def test_hour_ratio_divides_season_minutes(self):
        self.configure(scheduler_fairness_band_hours=0)
        self.third.availability_status = 'unavailable'
        self.third.save(update_fields=['availability_status'])
        self.hours(self.first, 11)
        self.hours(self.second, 10)
        self.assert_all_paths(self.second)
        Coach.objects.filter(pk=self.first.pk).update(hour_ratio=Decimal('1.10'))
        self.assert_all_paths(self.first)  # 11 / 1.10 = 10: tie, then pk.

    def test_custom_band_widens_the_tie(self):
        self.configure(scheduler_fairness_band_hours=4)
        self.hours(self.first, 4)
        self.assert_all_paths(self.first)
        self.configure(scheduler_fairness_band_hours=3.5)
        self.assert_all_paths(self.second)

    def test_excluded_lessons_do_not_count(self):
        # Photo, test orders, cancelled lessons and expired unpaid orders are not counted (coach_workload rules).
        photo_kind = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.tenant, name='跟拍', service_type='photo'), name='跟拍',
        )
        photo = CourseTemplate.objects.create(course_type=photo_kind, name='跟拍', duration_hours=6)
        self.hours(self.first, 6, template=photo)
        self.hours(self.first, 6, status='cancelled')
        test_order = self.hours(self.first, 6)
        test_order.group.is_test = True
        test_order.group.save(update_fields=['is_test'])
        expired = self.hours(self.first, 6)
        expired.group.payments.create(status='expired')
        self.assert_all_paths(self.first)

    def test_season_counts_completed_and_future_lessons_tenant_wide(self):
        self.hours(self.first, 2, day=date(2027, 11, 2), status='completed')
        far = self.hours(self.first, 1, day=date(2028, 4, 30))
        far.group.campus = self.other_campus
        far.group.save(update_fields=['campus'])
        self.assert_all_paths(self.second)


class SnowboardShareTests(SeasonFairnessTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        ski_kind = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.tenant, name='QA雙板'), name='QA初階雙板',
        )
        self.ski = CourseTemplate.objects.create(course_type=ski_kind, name='雙板四小時', duration_hours=4)
        self.ski.resorts.add(self.resort)
        for coach in (self.first, self.second, self.third):
            CoachCourseLevel.objects.create(coach=coach, course_type=ski_kind, ability_levels=['level6'], price_level='Lv1')

    def test_share_target_breaks_ties_inside_the_band_only(self):
        # Equal 8 h each; coach 1's are all snowboard (the fixture's kind is 單板) and it wants 50 %.
        for coach in (self.first, self.second, self.third):
            self.hours(coach, 8)
        Coach.objects.filter(pk=self.first.pk).update(snowboard_share_pct=50)
        self.assert_all_paths(self.second)  # snowboard lesson: 12/12 h is above 50 %
        self.assert_all_paths(self.first, template=self.ski)  # ski lesson: 4/12 h is within the ski 50 %, so pk
        Coach.objects.filter(pk=self.first.pk).update(snowboard_share_pct=None)
        self.assert_all_paths(self.first)  # no target: the share is not applied

    def test_share_is_soft_and_ignored_above_the_band(self):
        self.hours(self.second, 3)
        self.hours(self.third, 3)
        Coach.objects.filter(pk=self.first.pk).update(snowboard_share_pct=0)
        self.assert_all_paths(self.first)  # still the lightest coach despite a 0 % snowboard target
        self.template.allowed_coaches.set([self.first])
        self.assert_all_paths(self.first)  # only candidate: never a hard filter

    def test_unknown_discipline_does_not_count(self):
        plain = CourseType.objects.create(category=CourseCategory.objects.create(client=self.tenant, name='一般'), name='體驗')
        template = CourseTemplate.objects.create(course_type=plain, name='體驗課', duration_hours=4)
        template.resorts.add(self.resort)
        for coach in (self.first, self.second, self.third):
            CoachCourseLevel.objects.create(coach=coach, course_type=plain, ability_levels=['level6'], price_level='Lv1')
        Coach.objects.filter(pk=self.first.pk).update(snowboard_share_pct=0)
        self.hours(self.first, 1)
        self.assert_all_paths(self.first, template=template)
        fairness = load_season_fairness(self.tenant.pk, {self.first.pk}, {})
        self.assertEqual(fairness.minutes, {})  # no run dates → no season loaded
        reservation = self.target(template=template)
        bookings = list(reservation.bookings.all())
        fairness = load_season_fairness(self.tenant.pk, {self.first.pk}, {reservation.pk: bookings})
        self.assertEqual(fairness.run_lessons[bookings[0].pk], (240, 'unknown'))


class ContinuityAndLockedLessonTests(SeasonFairnessTestMixin, TestCase):
    def three_day_order(self):
        first = self.reservation_for([(DAYS[0], 9, 13)], template=self.restrict(self.first))
        both = self.restrict(self.first, self.second)
        rest = [self.reservation_for([(day, 9, 13)], template=both) for day in DAYS[1:]]
        for row in rest:
            row.group = first.group
            row.save(update_fields=['group'])
        return [first, *rest]

    def order_coaches(self, rows):
        return [self.assigned(row) for row in rows]

    def solve(self, rows):
        bookings = order_scheduler._bookings([row.pk for row in rows])
        parts = order_scheduler._new_parts(rows, bookings, _no_deadline)
        solution = order_scheduler._solve(parts, self.tenant.pk, set(DAYS), _no_deadline)
        return [solution[index].pk for index in range(len(parts))]

    def test_continuity_coach_is_kept_at_exactly_two_hours(self):
        self.hours(self.first, 2)
        rows = self.three_day_order()
        self.assertEqual(self.solve(rows), [self.first.pk] * 3)
        self.assertTrue(assign_coachs(rows)[0])
        self.assertEqual(self.order_coaches(rows), [self.first.pk] * 3)

    def test_continuity_coach_is_replaced_above_two_hours(self):
        self.hours(self.first, 3)
        rows = self.three_day_order()
        expected = [self.first.pk, self.second.pk, self.second.pk]
        self.assertEqual(self.solve(rows), expected)
        self.assertTrue(assign_coachs(rows)[0])
        self.assertEqual(self.order_coaches(rows), expected)

    def test_continuity_gap_uses_the_ratio_adjusted_hours(self):
        self.hours(self.first, 3)
        Coach.objects.filter(pk=self.first.pk).update(hour_ratio=Decimal('1.50'))  # 3 h / 1.5 = 2 h
        rows = self.three_day_order()
        self.assertEqual(self.solve(rows), [self.first.pk] * 3)
        self.assertTrue(assign_coachs(rows)[0])
        self.assertEqual(self.order_coaches(rows), [self.first.pk] * 3)

    def test_manual_lessons_count_and_are_never_moved(self):
        manual = self.hours(self.first, 3, status='manually_assigned')
        self.assert_all_paths(self.second)
        self.assertEqual(self.assigned(manual), self.first.pk)
        self.assertEqual(manual.status, 'manually_assigned')

    def test_designated_lessons_count_and_stay_with_the_designated_coach(self):
        designated = self.reservation_for([(DAYS[0], 8, 12)], coach=self.first, is_preferred_coach=True)
        other = self.reservation_for([(DAYS[2], 9, 13)])
        other.group = designated.group
        other.save(update_fields=['group'])
        bookings = {row.pk: list(row.bookings.all()) for row in (designated, other)}
        fairness = load_season_fairness(
            self.tenant.pk, {self.first.pk, self.second.pk}, bookings, designated_ids={designated.pk},
        )
        self.assertEqual(fairness.minutes[self.first.pk, date(2027, 11, 1)], 240)
        self.assertNotIn((self.second.pk, date(2027, 11, 1)), fairness.minutes)
        self.assertTrue(assign_coachs([designated, other])[0])
        self.assertEqual(self.assigned(designated), self.first.pk)
        # 4 counted hours exceed the 2-hour band, so the order's other day may change coach.
        self.assertEqual(self.assigned(other), self.second.pk)


class SeasonSettingsTests(SeasonFairnessTestMixin, TestCase):
    def test_parsing_and_defaults(self):
        self.assertEqual(parse_season_month_day('11-01'), (11, 1))
        for bad in ('11/01', '2-1', '02-29', '13-01', '04-31', '', None, 1101, ' 11-01'):
            self.assertIsNone(parse_season_month_day(bad), bad)
        self.assertEqual(parse_fairness_band_hours(2), 120)
        self.assertEqual(parse_fairness_band_hours(1.5), 90)
        for bad in (-1, 0.3, 25, True, '2', None, float('nan')):
            self.assertIsNone(parse_fairness_band_hours(bad), bad)
        settings = scheduler_fairness_settings(self.tenant)
        self.assertEqual(settings, ((11, 1), (4, 30), 120))
        self.configure(scheduler_season_start='bad', scheduler_season_end='03-31', scheduler_fairness_band_hours=-3)
        self.assertEqual(scheduler_fairness_settings(self.tenant), ((11, 1), (3, 31), 120))

    def test_cross_year_and_off_season_bounds(self):
        settings = scheduler_fairness_settings(self.tenant)
        season = (date(2027, 11, 1), date(2028, 4, 30))
        for day in (date(2027, 11, 1), date(2027, 12, 31), date(2028, 2, 29), date(2028, 4, 30)):
            self.assertEqual(season_bounds(day, settings), season, day)
        for day in (date(2027, 10, 31), date(2028, 5, 1), date(2028, 7, 1)):
            self.assertIsNone(season_bounds(day, settings), day)
        # Today (2027-10-01) is outside the season: the report shows the next one.
        self.assertEqual(display_season(date(2027, 10, 1), settings), season)
        self.assertEqual(display_season(date(2028, 1, 5), settings), season)
        self.configure(scheduler_season_start='05-01', scheduler_season_end='10-31')
        summer = scheduler_fairness_settings(self.tenant)
        self.assertEqual(season_bounds(date(2027, 7, 1), summer), (date(2027, 5, 1), date(2027, 10, 31)))
        self.assertIsNone(season_bounds(date(2027, 11, 1), summer))
        self.assertEqual(display_season(date(2027, 12, 1), summer), (date(2028, 5, 1), date(2028, 10, 31)))

    def test_lesson_date_picks_the_season_even_when_today_is_outside(self):
        # The clock is 2027-10-01, outside the season; the lesson's season still applies.
        self.hours(self.first, 3)
        self.assert_all_paths(self.second)

    def test_lessons_outside_the_season_keep_the_weekly_behaviour(self):
        june = date(2028, 6, 7)
        self.hours(self.first, 10, day=date(2028, 6, 20))  # Another week, outside the season.
        self.hours(self.first, 10, day=SEASON_DAY)  # In the season, but the lesson is not.
        self.assert_all_paths(self.first, day=june)

    def test_other_seasons_do_not_count(self):
        self.hours(self.first, 10, day=date(2027, 4, 1))  # Previous season.
        self.assert_all_paths(self.first)

    def test_hour_ratio_keeps_a_database_default_for_older_code(self):
        self.assertEqual(Coach._meta.get_field('hour_ratio').db_default, Decimal('1.00'))


class SeasonLoadQueryTests(SeasonFairnessTestMixin, TestCase):
    def test_one_aggregate_query_regardless_of_coaches_and_lessons(self):
        coaches = [self.first, self.second, self.third] + [self.coach() for _ in range(7)]
        for index, coach in enumerate(coaches):
            for offset in range(3):
                self.hours(coach, 1 + index % 3, day=date(2027, 12, 1 + offset))
        target = self.target()
        run = {target.pk: list(target.bookings.all())}
        # One settings read plus one aggregate query, for 10 coaches and 30 lessons.
        with self.assertNumQueries(2):
            fairness = load_season_fairness(self.tenant.pk, {coach.pk for coach in coaches}, run)
        self.assertEqual(fairness.minutes[coaches[4].pk, date(2027, 11, 1)], 3 * 2 * 60)
        with self.assertNumQueries(2):
            load_season_fairness(self.tenant.pk, {self.first.pk}, run)
