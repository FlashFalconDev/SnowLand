from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Coach.models import CoachPayRule, PayrollStatement
from Coach.payroll import calculate_payroll_statement
from Coach.payroll_review import publish_statement
from Resorts.models import EquipmentAssistanceTimeSlot
from booking.models import Booking, Reservation


DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))
JANUARY = (date(2027, 1, 1), date(2027, 1, 31))
AWARDS = ('specified', 'assistance')


class PayrollCrossPeriodSetup:
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.group.referral_user = None
        self.group.save(update_fields=['referral_user'])
        self.slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='QA equipment')
        Reservation.objects.filter(pk=self.reservation.pk).update(
            is_preferred_coach=True, equipment_assistance_time_slot=self.slot,
        )
        Booking.objects.filter(pk=self.booking_1.pk).update(date=DECEMBER[1])
        Booking.objects.filter(pk=self.booking_2.pk).update(date=JANUARY[0])
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', hourly_rate=1000,
                                    specified_fee=500, assistance_hour_factor='0.5')

    def calculate(self, period):
        return calculate_payroll_statement(coach=self.coach, campus=self.campus,
                                           period_start=period[0], period_end=period[1])

    def publish(self, statement):
        settlement = {'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
                      'net_amount': statement.total_amount, 'rate': '1'}
        PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot=settlement)
        return publish_statement(statement, max(timezone.localdate(), statement.period_end) + timedelta(days=1))

    def awards(self, statement):
        return list(statement.lines.filter(line_type__in=AWARDS).order_by('line_type').values())

    def assert_awards(self, statement, amount):
        self.assertEqual((statement.specified_fees, statement.assistance_pay), (amount, amount))
        self.assertEqual(len(self.awards(statement)), 2 if amount else 0)

    def publish_before_course_completion(self, period=DECEMBER):
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.course_type,
                                           preferred_coach=self.coach, status='completed')
        Booking.objects.create(reservation=other, date=period[1], start_time=time(13), end_time=time(15))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        statement = self.publish(self.calculate(period))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        return statement


class PayrollCrossPeriodTests(PayrollCrossPeriodSetup, TestCase):
    def test_december_awards_recognized_in_all_published_statuses(self):
        for status in ('review', 'confirmed', 'paid'):
            with self.subTest(status=status), transaction.atomic():
                december = self.publish(self.calculate(DECEMBER))
                self.assert_awards(december, 500)
                PayrollStatement.objects.filter(pk=december.pk).update(status=status)
                previous = self.awards(december)
                self.assert_awards(self.calculate(JANUARY), 0)
                self.assertEqual(self.awards(december), previous)
                transaction.set_rollback(True)

    def test_january_can_pay_when_december_was_sent_before_group_completed(self):
        december = self.publish_before_course_completion()
        self.assertEqual(december.course_pay, 2000)
        january = self.publish(self.calculate(JANUARY))
        self.assert_awards(january, 500)
        self.assertEqual({line['booking_id'] for line in self.awards(january)}, {self.booking_2.pk})
        self.assertEqual({line['metadata'].get('lesson_date') for line in self.awards(january)}, {JANUARY[0].isoformat()})
        self.assert_awards(december, 0)

    def test_unsplit_assistance_paid_on_time_uses_the_day_before_the_first_lesson(self):
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=DECEMBER[1],
                                    certification_level='lesson-day', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor='0.5')

        statement = self.calculate(DECEMBER)
        self.assertEqual((statement.course_pay, statement.specified_fees, statement.assistance_pay), (2400, 500, 500))
        line = statement.lines.get(line_type='assistance')
        self.assertEqual(line.unit_amount, 1000)
        self.assertEqual(line.metadata['service_date'], '2026-12-30')
        self.assertEqual(self.publish(statement).status, 'review')

    def test_new_assistance_factor_does_not_move_service_to_a_later_lesson(self):
        first_day = DECEMBER[1] - timedelta(days=1)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=first_day)
        Booking.objects.create(reservation=self.reservation, date=DECEMBER[1], start_time=time(9), end_time=time(11))
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.filter(coach=self.coach).update(assistance_hour_factor=0)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=first_day,
                                    certification_level='lesson-day', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor='0.5')

        statement = self.calculate(DECEMBER)
        self.assertEqual((statement.specified_fees, statement.assistance_pay), (500, 0))
        self.assertFalse(statement.lines.filter(line_type='assistance').exists())

    def test_unsplit_same_day_assistance_does_not_use_the_next_lessons_new_fee(self):
        Booking.objects.filter(pk=self.booking_1.pk).update(date=date(2027, 1, 10))
        Booking.objects.filter(pk=self.booking_2.pk).update(date=date(2027, 1, 12))
        Booking.objects.create(reservation=self.reservation, date=date(2027, 1, 14),
                               start_time=time(9), end_time=time(11))
        CoachPayRule.objects.filter(coach=self.coach).update(assistance_hour_factor=0)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=date(2027, 1, 12),
                                    certification_level='later-assistance', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor='0.5')

        statement = self.calculate(JANUARY)
        self.assertEqual((statement.specified_fees, statement.assistance_pay), (500, 0))
        self.assertFalse(statement.lines.filter(line_type='assistance').exists())

    def test_unsplit_assistance_requires_a_pay_rule_on_the_service_day(self):
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.filter(coach=self.coach).update(effective_from=DECEMBER[1])

        with self.assertRaisesMessage(ValueError, '裝備協助尚未設定薪資規則（2026-12-30），請先設定時薪'):
            self.calculate(DECEMBER)
        self.assertFalse(PayrollStatement.objects.filter(coach=self.coach).exists())

    def test_half_month_backpay_uses_original_service_day_for_all_groups(self):
        upper = (JANUARY[0], date(2027, 1, 15))
        lower = (date(2027, 1, 16), JANUARY[1])
        later_lesson = date(2027, 1, 20)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0])
        Booking.objects.filter(pk=self.booking_2.pk).update(date=later_lesson)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=later_lesson,
                                    certification_level='half-month', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor='0.5')
        cases = ((date(2027, 2, 1), 'same_day', 500, '2027-01-01'),
                 (JANUARY[1], 'same_day', 500, '2027-01-01'),
                 (JANUARY[1], 'previous_day', 500, '2026-12-31'))
        for last_lesson, day_type, amount, service_date in cases:
            with self.subTest(last_lesson=last_lesson, day_type=day_type), transaction.atomic():
                EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type=day_type)
                Booking.objects.create(reservation=self.reservation, date=last_lesson,
                                       start_time=time(9), end_time=time(11))
                first_statement = self.publish_before_course_completion(upper)
                self.assert_awards(first_statement, 0)
                line = self.calculate(lower).lines.get(line_type='assistance')
                self.assertEqual(line.total_amount, amount)
                self.assertEqual(line.metadata.get('service_date'), service_date)
                transaction.set_rollback(True)

    def test_same_month_backpay_survives_zero_assistance_hours_on_the_later_lesson(self):
        upper = (JANUARY[0], date(2027, 1, 15))
        lower = (date(2027, 1, 16), JANUARY[1])
        first_day, later_day = date(2027, 1, 10), date(2027, 1, 20)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=first_day)
        Booking.objects.filter(pk=self.booking_2.pk).update(date=later_day)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=later_day,
                                    certification_level='no-later-assistance', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor=0)

        first = self.publish_before_course_completion(upper)
        self.assert_awards(first, 0)
        later = self.publish(self.calculate(lower))
        self.assertEqual((later.status, later.assistance_pay), ('review', 500))
        line = later.lines.get(line_type='assistance')
        self.assertEqual(line.metadata['service_date'], first_day.isoformat())

    def test_missing_service_rule_can_be_skipped_when_all_assistance_hours_are_zero(self):
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.filter(coach=self.coach).update(effective_from=DECEMBER[1], assistance_hour_factor=0)

        december = self.publish(self.calculate(DECEMBER))
        january = self.publish(self.calculate(JANUARY))
        self.assertEqual((december.status, january.status), ('review', 'review'))
        self.assertEqual((december.specified_fees, january.specified_fees), (500, 0))
        for statement in (december, january):
            self.assertEqual(statement.assistance_pay, 0)
            self.assertFalse(statement.lines.filter(line_type='assistance').exists())

    def test_deactivated_service_rule_with_hours_still_requires_a_rule_for_backpay(self):
        upper = (JANUARY[0], date(2027, 1, 15))
        lower = (date(2027, 1, 16), JANUARY[1])
        Booking.objects.filter(pk=self.booking_1.pk).update(date=date(2027, 1, 10))
        Booking.objects.filter(pk=self.booking_2.pk).update(date=date(2027, 1, 20))
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        original_rule = CoachPayRule.objects.filter(coach=self.coach)
        original_rule.update(effective_from=date(2027, 1, 9))
        first_statement = self.publish_before_course_completion(upper)
        self.assert_awards(first_statement, 0)

        original_rule.update(is_active=False)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=upper[1],
                                    certification_level='no-assistance', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor=0)

        with self.assertRaisesMessage(ValueError, '裝備協助尚未設定薪資規則（2027-01-09），請先設定時薪'):
            self.calculate(lower)
        self.assertFalse(PayrollStatement.objects.filter(coach=self.coach, period_start=lower[0]).exists())

    def test_zero_assistance_on_service_day_is_not_paid_after_first_half_is_sent(self):
        upper = (JANUARY[0], date(2027, 1, 15))
        lower = (date(2027, 1, 16), JANUARY[1])
        first_day = date(2027, 1, 14)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=first_day)
        Booking.objects.filter(pk=self.booking_2.pk).update(date=date(2027, 1, 20))
        CoachPayRule.objects.filter(coach=self.coach).update(assistance_hour_factor=0)

        for slot, new_rule_day in (('previous_day', first_day), ('same_day', upper[1])):
            with self.subTest(slot=slot), transaction.atomic():
                EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type=slot)
                CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=new_rule_day,
                                            certification_level='new-factor', hourly_rate=1200,
                                            specified_fee=500, assistance_hour_factor='0.5')
                first = self.publish(self.calculate(upper))
                self.assertEqual((first.status, first.specified_fees, first.assistance_pay), ('review', 500, 0))
                self.assertFalse(first.lines.filter(line_type='assistance').exists())
                published = PayrollStatement.objects.filter(pk=first.pk)
                first_lines = list(first.lines.order_by('pk').values())

                for status in ('review', 'confirmed', 'paid'):
                    with self.subTest(status=status):
                        published.update(status=status)
                        before = published.values().get()
                        later = self.calculate(lower)
                        self.assertEqual((later.specified_fees, later.assistance_pay), (0, 0))
                        self.assertFalse(later.lines.filter(line_type='assistance').exists())
                        self.assertEqual(published.values().get(), before)
                        self.assertEqual(list(first.lines.order_by('pk').values()), first_lines)
                transaction.set_rollback(True)

    def test_same_month_backpay_stops_when_original_service_day_has_no_rule(self):
        upper = (JANUARY[0], date(2027, 1, 15))
        lower = (date(2027, 1, 16), JANUARY[1])
        first_day = date(2027, 1, 14)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=first_day)
        Booking.objects.filter(pk=self.booking_2.pk).update(date=date(2027, 1, 20))
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.filter(coach=self.coach).update(effective_from=first_day)

        first = self.publish_before_course_completion(upper)
        self.assert_awards(first, 0)
        with self.assertRaisesMessage(ValueError, '裝備協助尚未設定薪資規則（2027-01-13），請先設定時薪'):
            self.calculate(lower)
        self.assertFalse(PayrollStatement.objects.filter(coach=self.coach, period_start=lower[0]).exists())

    def test_previously_published_assistance_amount_is_never_repriced(self):
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=DECEMBER[1],
                                    certification_level='lesson-day', hourly_rate=1200,
                                    specified_fee=500, assistance_hour_factor='0.5')
        december = self.publish(self.calculate(DECEMBER))
        self.assertEqual(december.assistance_pay, 600)
        previous = self.awards(december)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        for status in ('review', 'confirmed', 'paid'):
            with self.subTest(status=status):
                PayrollStatement.objects.filter(pk=december.pk).update(status=status)
                with self.assertRaisesMessage(ValueError, '不能重新計算'):
                    self.calculate(DECEMBER)
                self.assert_awards(self.calculate(JANUARY), 0)
                december.refresh_from_db()
                self.assertEqual(december.assistance_pay, 600)
                self.assertEqual(self.awards(december), previous)

    def test_late_assistance_uses_original_service_date_and_rate(self):
        for day_type, expected_date in (('same_day', DECEMBER[1]),
                                        ('previous_day', DECEMBER[1] - timedelta(days=1))):
            with self.subTest(day_type=day_type), transaction.atomic():
                EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type=day_type)
                CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=JANUARY[0],
                                            certification_level='january', hourly_rate=1200,
                                            specified_fee=500, assistance_hour_factor='0.5')
                if day_type == 'previous_day':
                    CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=DECEMBER[1],
                                                certification_level='december', hourly_rate=1100,
                                                specified_fee=500, assistance_hour_factor='0.5')
                december = self.publish_before_course_completion()
                self.assert_awards(december, 0)
                january = self.calculate(JANUARY)
                line = january.lines.get(line_type='assistance')
                self.assertEqual((line.total_amount, line.unit_amount), (500, 1000))
                self.assertEqual(line.metadata['service_date'], expected_date.isoformat())
                self.assertEqual(line.description, f'裝備協助（{expected_date.isoformat()}）')
                transaction.set_rollback(True)

    def test_zero_hourly_rate_keeps_assistance_line_in_its_service_month_only(self):
        CoachPayRule.objects.filter(coach=self.coach).update(hourly_rate=0)
        december = self.calculate(DECEMBER)
        line = december.lines.get(line_type='assistance')
        self.assertEqual(line.total_amount, 0)
        self.assertEqual(line.metadata['service_date'], DECEMBER[1].isoformat())
        self.assertFalse(self.calculate(JANUARY).lines.filter(line_type='assistance').exists())

    @patch('API.admin_views._coach_visible_window', return_value=(None, None))
    def test_course_page_excludes_designation_published_for_another_month(self, _visible_window):
        profile = self.coach_user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        api = APIClient()
        api.force_authenticate(self.coach_user)
        december = self.publish(self.calculate(DECEMBER))
        january = self.calculate(JANUARY)
        for month, statement in (('2026-12', december), ('2027-01', january)):
            with self.subTest(month=month):
                response = api.get('/api/admin/snowland/coach/my-courses/summary/', {'month': month})
                self.assertEqual(response.status_code, 200, response.data)
                summary = response.data['data']['actual']['disciplines']['snowboard']
                self.assertEqual(summary['specified_amount'], statement.specified_fees)
                self.assertEqual(summary['specified_count'], int(statement.specified_fees > 0))

    def test_first_published_draft_wins_even_when_it_is_the_later_month(self):
        december = self.calculate(DECEMBER)
        january = self.calculate(JANUARY)
        self.assert_awards(december, 500)
        self.assert_awards(january, 500)
        self.publish(january)
        with self.assertRaisesMessage(ValueError, '這筆指定費或裝備協助已由其他薪資單送出，請重新計算草稿。'):
            self.publish(december)
        december.refresh_from_db()
        self.assertEqual(december.status, 'draft')
        self.assert_awards(december, 500)
        self.assert_awards(self.publish(self.calculate(DECEMBER)), 0)

    def test_a_published_line_from_before_this_change_still_counts(self):
        december = self.calculate(DECEMBER)
        december.lines.filter(line_type__in=AWARDS).update(metadata={})
        PayrollStatement.objects.filter(pk=december.pk).update(status='paid')
        self.assert_awards(self.calculate(JANUARY), 0)

    def test_a_month_that_paid_only_the_designation_does_not_consume_assistance(self):
        december = self.calculate(DECEMBER)
        # Simulate an older statement that included the designation but omitted assistance.
        december.lines.filter(line_type='assistance').delete()
        december.total_amount -= december.assistance_pay
        december.assistance_pay = 0
        december.save(update_fields=['total_amount', 'assistance_pay'])
        self.publish(december)
        january = self.publish(self.calculate(JANUARY))
        self.assertEqual((january.specified_fees, january.assistance_pay), (0, 500))
        self.assertEqual([row['line_type'] for row in self.awards(january)], ['assistance'])

    def test_new_factor_cannot_create_assistance_pay_for_old_service(self):
        CoachPayRule.objects.filter(coach=self.coach).update(assistance_hour_factor=0)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=JANUARY[0],
                                    certification_level='january', hourly_rate=1000,
                                    specified_fee=500, assistance_hour_factor='0.5')
        december = self.publish(self.calculate(DECEMBER))
        self.assertEqual((december.specified_fees, december.assistance_pay), (500, 0))
        january = self.publish(self.calculate(JANUARY))
        self.assert_awards(january, 0)

    def test_single_month_keeps_existing_zero_amount_assistance_line(self):
        Booking.objects.filter(pk=self.booking_2.pk).update(date=DECEMBER[1] - timedelta(days=1))
        CoachPayRule.objects.filter(coach=self.coach).update(hourly_rate=0)

        statement = self.calculate(DECEMBER)
        line = statement.lines.get(line_type='assistance')

        self.assertEqual(statement.assistance_pay, 0)
        self.assertEqual(line.total_amount, 0)
        self.assertEqual(line.description, '裝備協助')
        self.assertEqual(line.metadata, {})


class ConcurrentUnsplitPayrollTests(PayrollCrossPeriodSetup, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_only_one_month_can_publish_both_awards_for_an_unsplit_group(self):
        december = self.calculate(DECEMBER)
        january = self.calculate(JANUARY)
        self.assert_awards(december, 500)
        self.assert_awards(january, 500)
        barrier = Barrier(2, timeout=20)

        def publish_draft(pk):
            close_old_connections()
            try:
                draft = PayrollStatement.objects.get(pk=pk)
                barrier.wait()
                try:
                    return self.publish(draft).status
                except ValueError as error:
                    return str(error)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(publish_draft, (december.pk, january.pk), timeout=50))
        self.assertCountEqual(results, ['review', '這筆指定費或裝備協助已由其他薪資單送出，請重新計算草稿。'])
        december.refresh_from_db()
        january.refresh_from_db()
        self.assertCountEqual([december.status, january.status], ['review', 'draft'])
        winner, loser = (december, JANUARY) if december.status == 'review' else (january, DECEMBER)
        self.assert_awards(winner, 500)
        self.assert_awards(self.publish(self.calculate(loser)), 0)
        print(f'[card 256 MySQL] {self.id()} assertions passed')
