from datetime import date, time, timedelta

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from API import tests_operations as fixtures
from Coach.models import CoachPayRule, PayrollStatement
from Coach.payroll import calculate_payroll_statement
from Coach.payroll_review import publish_statement
from Resorts.models import EquipmentAssistanceTimeSlot
from booking.models import Booking, Reservation


DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))
JANUARY = (date(2027, 1, 1), date(2027, 1, 31))
AWARDS = ('specified', 'assistance')


class PayrollCrossPeriodTests(TestCase):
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
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.course_type,
                                           preferred_coach=self.coach, status='completed')
        Booking.objects.create(reservation=other, date=DECEMBER[1], start_time=time(13), end_time=time(15))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        december = self.publish(self.calculate(DECEMBER))
        self.assert_awards(december, 0)
        self.assertEqual(december.course_pay, 2000)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        january = self.publish(self.calculate(JANUARY))
        self.assert_awards(january, 500)
        self.assertEqual({line['booking_id'] for line in self.awards(january)}, {self.booking_2.pk})
        self.assertEqual({line['metadata'].get('lesson_date') for line in self.awards(january)}, {JANUARY[0].isoformat()})
        self.assert_awards(december, 0)

    def test_first_published_draft_wins_even_when_it_is_the_later_month(self):
        december = self.calculate(DECEMBER)
        january = self.calculate(JANUARY)
        self.assert_awards(december, 500)
        self.assert_awards(january, 500)
        self.publish(january)
        with self.assertRaisesMessage(ValueError, '請重新計算草稿'):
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
        CoachPayRule.objects.filter(coach=self.coach).update(assistance_hour_factor=0)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', effective_from=JANUARY[0],
                                    hourly_rate=1000, specified_fee=500, assistance_hour_factor='0.5')
        december = self.publish(self.calculate(DECEMBER))
        self.assertEqual((december.specified_fees, december.assistance_pay), (500, 0))
        january = self.publish(self.calculate(JANUARY))
        self.assertEqual((january.specified_fees, january.assistance_pay), (0, 500))
        self.assertEqual([row['line_type'] for row in self.awards(january)], ['assistance'])

    def test_single_month_keeps_existing_zero_amount_assistance_line(self):
        Booking.objects.filter(pk=self.booking_2.pk).update(date=DECEMBER[1] - timedelta(days=1))
        CoachPayRule.objects.filter(coach=self.coach).update(hourly_rate=0)

        statement = self.calculate(DECEMBER)
        line = statement.lines.get(line_type='assistance')

        self.assertEqual(statement.assistance_pay, 0)
        self.assertEqual(line.total_amount, 0)
        self.assertEqual(line.description, '裝備協助')
        self.assertEqual(line.metadata, {})
