from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from API import tests_order_assignment_scope as fixtures
from chatbooking.models import ChatBookingDraft, ChatBookingSession
from chatbooking.services import commit_draft
from Coach.models import Coach, CoachLeaveRequest, CoachResort
from Coursekit.models import CoursePricing, CourseSession, CourseTemplate

from . import order_scheduler
from .assessment import COACH_DRAFT_KEY
from .models import (
    Booking, CourseEvaluation, LessonMemberOrigin, MemberDetail, NotificationDelivery, NotificationTemplate, OrderDiscountUsage, Payment, Reservation,
    ReservationGroup, StaffBookingLink,
)
from .operations import record_order_revision
from .scheduler import assign_coachs
from .schedule_publication import TAIPEI, visible_assignments
from . import tests_advanced_booking_scope as checkout_fixtures
from . import tests_scheduler_scope_leave as coach_fixtures


DAYS = [date(2027, 11, 11), date(2027, 11, 12), date(2027, 11, 13)]
MIXED = [(DAYS[0], 8, 12), (DAYS[1], 8, 16), (DAYS[2], 12, 16)]


class SchedulerOrders:
    def setUp(self):
        fixtures.OrderAssignmentScopeTests.setUp(self)
        self.reservation.delete()
        self.now = datetime(2027, 10, 1, tzinfo=TAIPEI)
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.first, self.second, self.third = self.coach(), self.coach(), self.coach()

    coach = fixtures.OrderAssignmentScopeTests.coach

    def reservation_for(self, intervals, *, template=None, coach=None, status='created', unpublished=True, **fields):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        reservation = Reservation.objects.create(
            group=group, resort=self.resort, course_type=self.kind, course_template=template or self.template,
            max_ability_level='no_exp', preferred_coach=coach, status=status, number_of_people=2,
            assignment_unpublished_until=self.now + timedelta(days=10) if coach and unpublished else None,
            **fields,
        )
        for day, start, end in intervals:
            Booking.objects.create(reservation=reservation, date=day, start_time=time(start), end_time=time(end),
                                   is_scheduled=bool(coach), course_template=template or self.template)
        return reservation

    def restrict(self, *coaches, duration=4):
        template = CourseTemplate.objects.create(course_type=self.kind, name='限定', duration_hours=duration)
        template.allowed_coaches.set(coaches)
        return template

    def leave(self, coach, first, last=None):
        CoachLeaveRequest.objects.create(coach=coach, start_date=first, end_date=last or first,
                                         status='approved', reason='QA')

    def request_with_split(self):
        self.template.allowed_coaches.set([self.first, self.second])
        self.leave(self.first, DAYS[0])
        self.leave(self.second, DAYS[2])
        return self.reservation_for(MIXED, course_fee=373, language_fee=19,
                                    equipment_rental_fee=67, addon_fee=23, discount_amount=29)

    def assignments(self, reservation):
        return list(Booking.objects.live().filter(reservation__group=reservation.group).order_by('date', 'start_time')
                    .values_list('reservation__preferred_coach_id', 'is_scheduled'))

    def old_coach(self, row):
        row.refresh_from_db()
        return row.preferred_coach_id


class OrderSchedulerTests(SchedulerOrders, TestCase):
    def test_november_11_to_13_one_coach_preserves_original_reservation_and_old_assignments(self):
        old = self.reservation_for([(DAYS[1], 8, 16)], coach=self.first, status='auto_assigned')
        target = self.reservation_for(MIXED)
        success, report = assign_coachs([target], new_order=True)
        self.assertTrue(success, report)
        self.assertEqual(self.assignments(target), [(self.second.pk, True)] * 3)
        self.assertEqual(target.group.reservations.live().count(), 1)
        self.assertEqual(self.old_coach(old), self.first.pk)
        self.assertFalse(Reservation.objects.filter(pk=target.pk).filter(visible_assignments()).exists())

    @patch.object(type(connections['default'].features), 'can_return_rows_from_bulk_insert', False)
    def test_november_11_to_13_splits_only_the_order_and_keeps_continuous_coach_and_amounts(self):
        target = self.request_with_split()
        # Give the middle day to coach 2, producing two continuous days even
        # when weekly minutes would favor coach 1 for that middle day.
        self.leave(self.first, DAYS[1])
        first_day, middle, last = target.bookings.order_by('date')
        for booking, fee in zip((first_day, middle, last), (80, 203, 90)):
            booking.fee_snapshot = {'course': fee}
            booking.save(update_fields=['fee_snapshot'])
        member = MemberDetail.objects.create(reservation=target, age_range='25-35y')
        draft = CourseEvaluation.objects.create(
            booking=first_day, member=member, coach=self.first,
            coach_notes='改期後的草稿', coach_assessment={COACH_DRAFT_KEY: True},
        )
        checkout_key = uuid4()
        OrderDiscountUsage.objects.create(reservation=target, rule_id=1, checkout_key=checkout_key)
        # Existing irrelevant work still contributes weekly minutes.
        old = self.reservation_for([(DAYS[0], 15, 20)], coach=self.first, status='auto_assigned')
        # Preserve stored adjustments when they differ from recomputed fees.
        original_total, original_amount = 503, 429
        Reservation.objects.filter(pk=target.pk).update(total_fee=original_total, payment_amount=original_amount)
        payment = Payment.objects.create(reservation_group=target.group, status='paid', DataJSON={'amount': original_amount})
        success, report = assign_coachs([target])
        self.assertTrue(success, report)
        self.assertEqual(self.assignments(target), [(self.second.pk, True)] * 2 + [(self.first.pk, True)])
        pieces = list(target.group.reservations.live().order_by('pk'))
        draft.refresh_from_db()
        self.assertEqual((draft.member_id, draft.coach_id, draft.coach_notes), (member.pk, self.second.pk, '改期後的草稿'))
        self.assertEqual([row.course_fee for row in pieces], [283, 90])
        self.assertEqual([row.members.get().age_range for row in pieces], ['25-35y', '25-35y'])
        self.assertEqual([row.number_of_people for row in pieces], [2, 2])
        self.assertEqual(sum(row.total_fee for row in pieces), original_total)
        self.assertEqual(sum(row.payment_amount for row in pieces), original_amount)
        self.assertEqual(sum(row.equipment_rental_fee for row in pieces), 67)
        self.assertEqual(sum(row.addon_fee or 0 for row in pieces), 23)
        self.assertEqual(sum(row.discount_amount for row in pieces), 29)
        self.assertEqual(self.old_coach(old), self.first.pk)
        self.assertEqual(set(Booking.objects.filter(reservation__group=target.group).values_list('pk', flat=True)),
                         {first_day.pk, middle.pk, last.pk})
        self.assertCountEqual(
            OrderDiscountUsage.objects.filter(reservation__group=target.group).values_list(
                'reservation_id', 'rule_id', 'checkout_key',
            ),
            [(row.pk, 1, checkout_key) for row in pieces],
        )
        payment.refresh_from_db()
        self.assertEqual(payment.DataJSON['amount'], original_amount)

    def test_split_continuity_wins_before_weekly_minutes(self):
        target = self.request_with_split()
        # On the middle day both coaches are available. Continuity has one
        # switch either way, so keep the cheaper of those two complete plans.
        # Add a fourth consecutive day in which only coach 1 is available.
        fourth = DAYS[2] + timedelta(days=1)
        self.leave(self.second, fourth)
        Booking.objects.create(reservation=target, date=fourth, start_time=time(8), end_time=time(12))
        self.reservation_for([(DAYS[0] - timedelta(days=1), 7, 20)], coach=self.first, status='auto_assigned')
        self.assertTrue(assign_coachs([target])[0])
        actual = self.assignments(target)
        self.assertEqual(actual[0], (self.second.pk, True))
        self.assertEqual(actual[-2:], [(self.first.pk, True)] * 2)
        self.assertEqual(sum(left != right for left, right in zip(actual, actual[1:])), 1)

    def test_already_separate_order_lines_still_try_one_coach_for_the_whole_order(self):
        first = self.reservation_for([MIXED[0]])
        second = self.reservation_for([MIXED[1]], template=self.restrict(self.second))
        second.group = first.group
        second.save(update_fields=['group'])
        with patch.object(order_scheduler, '_new_parts', side_effect=AssertionError):
            success, report = assign_coachs([first, second])
        self.assertTrue(success, report)
        self.assertEqual(self.assignments(first), [(self.second.pk, True)] * 2)
        self.assertEqual(first.group.reservations.count(), 2)

    def test_split_prioritizes_the_same_coach_on_consecutive_days_at_the_same_resort(self):
        first = self.reservation_for([MIXED[0]], template=self.restrict(self.first))
        middle = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.second))
        last = self.reservation_for([MIXED[2]], template=self.restrict(self.second))
        self.campus.resorts.add(self.other_resort)
        CoachResort.objects.create(coach=self.second, resort=self.other_resort)
        middle.group = last.group = first.group
        last.resort = self.other_resort
        middle.save(update_fields=['group'])
        last.save(update_fields=['group', 'resort'])
        # Two hours make the weekly load favor coach 2 for the middle day while staying
        # inside the default 2-hour season band, so continuity still decides.
        self.reservation_for([(DAYS[0] - timedelta(days=1), 7, 9)], coach=self.first, status='auto_assigned')
        self.assertTrue(assign_coachs([first, middle, last])[0])
        self.assertEqual(self.assignments(first), [(self.first.pk, True)] * 2 + [(self.second.pk, True)])

    def test_reconciled_lessons_are_left_for_staff_instead_of_splitting(self):
        target = self.request_with_split()
        member = MemberDetail.objects.create(reservation=target, age_range='25-35y')
        revision = record_order_revision(target.group, reason='QA reconciled')
        for booking in target.bookings.all():
            LessonMemberOrigin.objects.create(
                revision=revision, booking=booking, logical_member=member, original_member=member,
                original_reservation=target, evidence_kind='verified_identity',
            )
        success, _ = assign_coachs([target])
        self.assertFalse(success)
        self.assertEqual(target.group.reservations.live().count(), 1)
        self.assertEqual(self.assignments(target), [(None, False)] * 3)
        self.assertEqual(MemberDetail.objects.filter(reservation__group=target.group).count(), 1)

    def test_console_retries_a_failed_order_via_the_same_split(self):
        target = self.request_with_split()
        target.status = 'auto_assignment_failed'
        target.save(update_fields=['status'])
        response = self.api.put(f'/api/admin/snowland/orders/{target.group_id}/', {'action': 'schedule'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(all(scheduled for _, scheduled in self.assignments(target)))
        self.assertEqual(target.group.reservations.count(), 2)
        self.assertEqual(target.group.payments.get().status, 'unpaid')

    def test_november_11_to_13_failure_does_not_keep_a_partial_split_or_old_move(self):
        target = self.request_with_split()
        self.leave(self.second, DAYS[1])
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned')
        fixed = self.reservation_for([MIXED[2]], coach=self.first, status='manually_assigned')
        self.assertFalse(assign_coachs([target])[0])
        self.assertEqual(self.assignments(target), [(None, False)] * 3)
        self.assertEqual(target.group.reservations.live().count(), 1)
        self.assertEqual([self.old_coach(row) for row in (old, fixed)], [self.first.pk] * 2)
        self.assertFalse(old.group.revisions.exists())

    def test_each_fixed_reason_excludes_the_whole_existing_reservation(self):
        old_template = self.restrict(self.first, self.third)
        target_template = self.restrict(self.first)
        notification_template = NotificationTemplate.objects.create(client=self.tenant, event='order_created',
                                                                     channel='email', subject='QA', body='QA')
        for reason in ('manual', 'specified', 'pending', 'explicit', 'unknown', 'published', 'near',
                       'started', 'photo', 'form', 'sent', 'sending', 'failed'):
            with self.subTest(reason=reason):
                old = self.reservation_for([MIXED[1]], template=old_template, coach=self.first, status='auto_assigned')
                if reason in ('manual', 'pending', 'specified', 'explicit', 'unknown', 'published'):
                    fields = {
                        'manual': {'status': 'manually_assigned'}, 'pending': {'status': 'pending_coach_confirmation'},
                        'specified': {'is_preferred_coach': True}, 'explicit': {'scheduling_locked': True},
                        'unknown': {'assignment_unpublished_until': None},
                        'published': {'assignment_unpublished_until': self.now},
                    }
                    Reservation.objects.filter(pk=old.pk).update(**fields[reason])
                elif reason in ('near', 'started', 'photo'):
                    day = self.now.date() + timedelta(days={'near': 2, 'started': 0, 'photo': 24}[reason])
                    Booking.objects.create(reservation=old, date=day, start_time=time(0), end_time=time(4),
                                           is_scheduled=True, course_name='旅拍' if reason == 'photo' else '')
                elif reason == 'form':
                    MemberDetail.objects.create(reservation=old, pre_course_answers={'note': 'QA'})
                else:
                    NotificationDelivery.objects.create(group=old.group, template=notification_template,
                                                        scheduled_at=self.now, status=reason)
                target = self.reservation_for([MIXED[1]], template=target_template)
                self.assertFalse(assign_coachs([target])[0])
                self.assertEqual(self.old_coach(old), self.first.pk)
                self.assertEqual(self.assignments(target), [(None, False)])
                old.delete()

    def test_specified_coach_conflicts_with_existing_auto_assignment_of_unknown_publication(self):
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned', unpublished=False)
        target = self.reservation_for([MIXED[1]], coach=self.first, is_preferred_coach=True, unpublished=False)
        target.bookings.update(is_scheduled=False)

        success, report = assign_coachs([target])

        self.assertFalse(success)
        self.assertIn('衝突', report['error'])
        self.assertEqual(self.assignments(target), [(self.first.pk, False)])
        self.assertEqual(self.assignments(old), [(self.first.pk, True)])
        self.assertFalse(old.group.revisions.exists())

    def test_time_budgets_are_two_seconds_per_distinct_day_and_at_most_ten(self):
        assign_unsplit = order_scheduler._assign_unsplit
        for days, seconds in ((DAYS[:1], 2), (DAYS, 6), ([DAYS[0] + timedelta(days=n) for n in range(8)], 10)):
            with self.subTest(days=len(days)):
                target = self.reservation_for([(day, 8, 12) for day in days], template=self.restrict(self.first))
                old = self.reservation_for([(days[0], 8, 12)], template=self.restrict(self.first, self.third),
                                           coach=self.first, status='auto_assigned')
                clock = [0]

                def expire_at_deadline(active, bookings, tenant_id, new_order, check, **options):
                    if options.get('prefer_continuity'):
                        clock[0] = seconds - 0.01
                        check()
                        clock[0] = seconds
                    return assign_unsplit(active, bookings, tenant_id, new_order, check, **options)

                with (
                    patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
                    patch.object(order_scheduler, '_solve', return_value=None),
                    patch.object(order_scheduler, '_assign_unsplit', side_effect=expire_at_deadline) as unsplit,
                ):
                    success, report = assign_coachs([target])
                self.assertTrue(unsplit.call_args.kwargs['prefer_continuity'])
                self.assertEqual(clock[0], seconds)
                self.assertFalse(success)
                self.assertIn('逾時', report['error'])
                self.assertEqual(self.assignments(target), [(None, False)] * len(days))
                self.assertEqual(self.old_coach(old), self.first.pk)
                old.delete()

    def test_same_coach_timeout_rolls_back_tentative_assignment(self):
        target = self.reservation_for([MIXED[0]])
        clock = [0]
        backtrack = order_scheduler.scheduler.backtrack_assign

        def expire_after_first_assignment(reservations, depth, *args, **kwargs):
            if depth == 1:
                clock[0] = 2
            result = backtrack(reservations, depth, *args, **kwargs)
            if depth == 1:
                self.fail('Backtracking continued after the deadline')
            return result

        with patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]), patch.object(
            order_scheduler.scheduler, 'backtrack_assign', side_effect=expire_after_first_assignment,
        ):
            success, report = assign_coachs([target])

        self.assertFalse(success)
        self.assertIn('逾時', report['error'])
        self.assertEqual(self.assignments(target), [(None, False)])

    def test_same_coach_stage_timeout_rolls_back_and_allows_split(self):
        target = self.reservation_for([MIXED[0]])
        clock = [0]
        backtrack = order_scheduler.scheduler.backtrack_assign

        def expire_after_first_assignment(reservations, depth, *args, **kwargs):
            if depth == 1:
                clock[0] = 0.5
            return backtrack(reservations, depth, *args, **kwargs)

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler.scheduler, 'backtrack_assign', side_effect=expire_after_first_assignment),
            patch.object(order_scheduler, '_recheck', wraps=order_scheduler._recheck) as recheck,
        ):
            success, report = assign_coachs([target])

        self.assertTrue(success, report)
        recheck.assert_called_once()
        self.assertEqual(self.assignments(target), [(self.first.pk, True)])

    def test_split_search_timeout_reports_a_timeout_and_moves_nobody(self):
        target = self.request_with_split()
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.third, status='auto_assigned')
        clock = [0]
        has_conflict = order_scheduler._has_conflict

        def expire_after_tentative_assignment(part, coach_id, busy):
            # The new order's morning slot enters the busy map during backtracking.
            if clock[0] == 0 and (DAYS[0], time(8), time(12)) in busy[self.second.pk]:
                clock[0] = 4.4
            return has_conflict(part, coach_id, busy)

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler, '_has_conflict', side_effect=expire_after_tentative_assignment),
            patch.object(order_scheduler, '_solve', wraps=order_scheduler._solve) as solve,
        ):
            success, report = assign_coachs([target])

        self.assertEqual(solve.call_count, 1, '規則 2A：沒有第二輪「挪動鄰近自動課」的搜尋')
        self.assertFalse(success)
        self.assertIn('逾時', report['error'])
        self.assertEqual(self.assignments(target), [(None, False)] * 3)
        self.assertEqual(self.assignments(old), [(self.third.pk, True)])
        self.assertFalse(old.group.revisions.exists())

    def test_split_search_timeout_applies_the_complete_solution_it_already_found(self):
        first = self.reservation_for([MIXED[0]])
        second = self.reservation_for([MIXED[0]])
        second.group = first.group
        second.save(update_fields=['group'])
        has_conflict = order_scheduler._has_conflict
        armed = False
        ticks = 0

        def clock():
            nonlocal ticks
            if armed:
                ticks += 1
            # Allow the recursive leaf to record the complete solution, then
            # expire search while still leaving time for recheck and write.
            return 1 if ticks >= 2 else 0

        def detect_last_choice(part, coach_id, busy):
            nonlocal armed
            conflict = has_conflict(part, coach_id, busy)
            if part.reservation.pk == second.pk and any(busy.values()) and not conflict:
                armed = True
            return conflict

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=clock),
            patch.object(order_scheduler, '_has_conflict', side_effect=detect_last_choice),
            patch.object(order_scheduler, '_assign_unsplit', side_effect=AssertionError('Order overlaps')),
            patch.object(order_scheduler, '_recheck', wraps=order_scheduler._recheck) as recheck,
        ):
            success, report = assign_coachs([first, second])

        self.assertGreaterEqual(ticks, 2)
        self.assertTrue(success, report)
        recheck.assert_called_once()
        self.assertCountEqual(self.assignments(first), [(self.first.pk, True), (self.second.pk, True)])

    def test_legacy_fallback_has_time_and_prefers_the_same_coach_for_consecutive_lessons(self):
        first = self.reservation_for([MIXED[0]])
        second = self.reservation_for([MIXED[1]], template=self.restrict(self.second))
        later = self.reservation_for([(DAYS[2] + timedelta(days=3), 8, 12)], template=self.restrict(self.third))
        second.group = later.group = first.group
        second.save(update_fields=['group'])
        later.save(update_fields=['group'])
        clock = [0]

        def expire_split(parts, tenant_id, check, fixed=None):
            clock[0] = 4.4
            check()
            self.fail('Split search continued after its cutoff')

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler, '_solve', side_effect=expire_split),
        ):
            success, report = assign_coachs([first, second, later])

        self.assertEqual(clock[0], 4.4)
        self.assertTrue(success, report)
        self.assertEqual(report['displaced_reservation_ids'], [])
        self.assertEqual(self.assignments(first), [(self.second.pk, True)] * 2 + [(self.third.pk, True)])

    def test_split_recheck_timeout_does_not_apply_the_solution(self):
        target = self.request_with_split()
        clock = [0]
        recheck = order_scheduler._recheck

        def expire_before_recheck(*args, **kwargs):
            clock[0] = 6
            recheck(*args, **kwargs)
            self.fail('Rechecking continued after the deadline')

        with patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]), patch.object(
            order_scheduler, '_recheck', side_effect=expire_before_recheck,
        ), patch.object(order_scheduler, '_apply_solution', side_effect=AssertionError):
            success, report = assign_coachs([target])

        self.assertFalse(success)
        self.assertIn('逾時', report['error'])
        self.assertEqual(self.assignments(target), [(None, False)] * 3)
        self.assertEqual(target.group.reservations.live().count(), 1)

    def test_split_write_timeout_rolls_back_every_booking(self):
        target = self.request_with_split()
        old = self.reservation_for([(DAYS[0], 12, 16)], coach=self.second, status='auto_assigned')
        clock = [0]
        apply_solution = order_scheduler._apply_solution

        def expire_after_write(*args):
            report = apply_solution(*args)
            clock[0] = 4.6
            return report

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler, '_apply_solution', side_effect=expire_after_write) as write,
        ):
            success, report = assign_coachs([target])

        self.assertFalse(success)
        self.assertEqual(write.call_count, 1)
        self.assertIn('逾時', report['error'])
        self.assertEqual(self.assignments(target), [(None, False)] * 3)
        self.assertEqual(target.group.reservations.live().count(), 1)
        self.assertEqual(self.assignments(old), [(self.second.pk, True)])
        self.assertFalse(old.group.revisions.exists())


class OrderCoachContinuityRuleTests(SchedulerOrders, TestCase):
    """規則 1A（同單盡量同一位、最多換一次、不來回、同天同一位）與規則 2A（不挪動別人已排定的課）。"""

    def setUp(self):
        super().setUp()
        self.template = self.restrict(self.first, self.second)
        self.reservation_template = self.template

    def order(self, intervals, **fields):
        return self.reservation_for(intervals, template=self.template, **fields)

    def coaches_of(self, reservation):
        return [coach_id for coach_id, _ in self.assignments(reservation)]

    def test_a_to_b_to_a_is_never_produced_even_when_it_is_the_only_way(self):
        self.leave(self.first, DAYS[1])
        self.leave(self.second, DAYS[0])
        self.leave(self.second, DAYS[2])
        target = self.order(MIXED)
        success, report = assign_coachs([target])
        self.assertFalse(success)
        self.assertEqual(self.assignments(target), [(None, False)] * 3)
        self.assertEqual(target.group.reservations.live().count(), 1)

    @patch.object(type(connections['default'].features), 'can_return_rows_from_bulk_insert', False)
    def test_one_switch_is_allowed_when_one_coach_cannot_take_every_day(self):
        self.leave(self.first, DAYS[2])
        self.leave(self.second, DAYS[0])
        target = self.order(MIXED)
        self.assertTrue(assign_coachs([target])[0])
        coaches = self.coaches_of(target)
        self.assertEqual(coaches[0], self.first.pk)
        self.assertEqual(coaches[-1], self.second.pk)
        self.assertEqual(sum(left != right for left, right in zip(coaches, coaches[1:])), 1)

    def test_three_coaches_in_one_order_are_not_allowed(self):
        self.template.allowed_coaches.set([self.first, self.second, self.third])
        for coach, day in ((self.second, DAYS[0]), (self.third, DAYS[0]), (self.first, DAYS[1]), (self.third, DAYS[1]),
                           (self.first, DAYS[2]), (self.second, DAYS[2])):
            self.leave(coach, day)
        target = self.order(MIXED)
        self.assertFalse(assign_coachs([target])[0])
        self.assertEqual(self.assignments(target), [(None, False)] * 3)

    def test_same_day_morning_and_afternoon_must_be_the_same_coach(self):
        day = DAYS[0]
        self.reservation_for([(day, 8, 12)], template=self.template, coach=self.second, status='manually_assigned')
        self.reservation_for([(day, 12, 16)], template=self.template, coach=self.first, status='manually_assigned')
        target = self.order([(day, 8, 12), (day, 12, 16)])
        self.assertFalse(assign_coachs([target])[0], '上午只有第一位有空、下午只有第二位有空時，不可拆給兩位教練')
        self.assertEqual(self.assignments(target), [(None, False)] * 2)

    def test_same_day_morning_and_afternoon_go_to_one_coach_when_someone_is_free_all_day(self):
        day = DAYS[0]
        self.reservation_for([(day, 8, 12)], template=self.template, coach=self.second, status='manually_assigned')
        target = self.order([(day, 8, 12), (day, 12, 16)])
        self.assertTrue(assign_coachs([target])[0])
        self.assertEqual(self.assignments(target), [(self.first.pk, True)] * 2)
        self.assertEqual(target.group.reservations.live().count(), 1)

    def test_sibling_lines_of_the_same_order_keep_the_order_to_at_most_one_switch(self):
        self.template.allowed_coaches.set([self.first, self.second, self.third])
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        for coach, interval in ((self.first, MIXED[0]), (self.second, MIXED[2])):
            row = self.reservation_for([interval], template=self.template, coach=coach, status='manually_assigned')
            row.group = group
            row.save(update_fields=['group'])
        # 第三位教練本週已有很多課，不該被選；第一、二位本週已有課，會讓公平分配偏向第三位。
        for coach in (self.first, self.second):
            self.reservation_for([(DAYS[0] - timedelta(days=2), 8, 12)], coach=coach, status='auto_assigned')
        target = self.order([MIXED[1]])
        target.group = group
        target.save(update_fields=['group'])
        self.assertTrue(assign_coachs([target])[0])
        self.assertIn(self.assignments(target)[0][0], {self.first.pk, self.second.pk},
                      '同單前後已是第一位、第二位，中間不可再換成第三位（A→C→B 會多換一次）')

    @patch.object(type(connections['default'].features), 'can_return_rows_from_bulk_insert', False)
    def test_a_new_order_is_split_between_coaches_without_moving_any_other_customer(self):
        movable = self.restrict(self.first, self.third)
        other_morning = self.reservation_for([(DAYS[2], 12, 16)], template=movable, coach=self.first, status='auto_assigned')
        self.reservation_for([(DAYS[0], 8, 12)], template=self.template, coach=self.second, status='manually_assigned')
        target = self.order(MIXED)
        self.assertTrue(assign_coachs([target])[0])
        coaches = self.coaches_of(target)
        self.assertEqual((coaches[0], coaches[-1]), (self.first.pk, self.second.pk))
        self.assertEqual(sum(left != right for left, right in zip(coaches, coaches[1:])), 1)
        self.assertEqual(self.old_coach(other_morning), self.first.pk, '規則 2A：別張單已排好的課不挪動')
        self.assertFalse(other_morning.group.revisions.exists())

    def test_a_new_order_never_displaces_another_customers_unpublished_auto_lesson(self):
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned')
        target = self.reservation_for([MIXED[1]], template=self.restrict(self.first))
        success, report = assign_coachs([target])
        self.assertFalse(success)
        self.assertEqual(self.old_coach(old), self.first.pk)
        self.assertEqual(self.assignments(target), [(None, False)])
        self.assertFalse(old.group.revisions.exists())
        Reservation.objects.filter(pk=old.pk).update(scheduling_locked=False)
        self.assertFalse(assign_coachs([target])[0], '解鎖也不會被挪動')
        self.assertEqual(self.old_coach(old), self.first.pk)

    def test_fairness_only_chooses_among_candidates_that_keep_the_rule(self):
        self.template.allowed_coaches.set([self.first, self.second, self.third])
        # 第二天只有第二、三位有空；第一天與第三天三位都有空。
        self.leave(self.first, DAYS[1])
        # 讓第一位本季時數最少（公平分配最想選他），第二、三位都超過帶寬。
        for coach in (self.second, self.third):
            for offset in range(1, 6):
                self.reservation_for([(DAYS[0] - timedelta(days=offset), 8, 16)], coach=coach, status='auto_assigned')
        target = self.order(MIXED)
        self.assertTrue(assign_coachs([target])[0])
        coaches = self.coaches_of(target)
        runs = [coach for index, coach in enumerate(coaches) if index == 0 or coach != coaches[index - 1]]
        self.assertLessEqual(len(runs), 2, f'公平分配想挑最少時數的教練，但同單最多換一次：{coaches}')
        self.assertEqual(len(set(runs)), len(runs), '不可 A→B→A')

    # ---- 獨立審查第 1 輪（第 4、7 條）----

    def equalize_season_hours(self):
        """第一位同週已有工時、第二位的同樣工時在較早的週：整季時數相同（公平分配不介入），只有每週工時不同。"""
        self.reservation_for([(DAYS[0] - timedelta(days=2), 8, 12)], coach=self.first, status='auto_assigned')
        # 賽季 11/1 起；11/2、11/3 與目標訂單不同週，但同賽季。
        for offset in (9, 8):
            self.reservation_for([(DAYS[0] - timedelta(days=offset), 8, 12)], coach=self.second, status='auto_assigned')

    def test_extra_lessons_of_an_order_keep_the_coach_who_already_has_the_order(self):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        existing = self.order([(DAYS[0], 8, 12)], coach=self.first, status='auto_assigned')
        existing.group = group
        existing.save(update_fields=['group'])
        # 第一位已有同單前一堂，本週工時比第二位多；沒有 fixed 時排課器會改選第二位。
        self.equalize_season_hours()
        target = self.order([(DAYS[1], 8, 12)])
        target.group = group
        target.save(update_fields=['group'])
        self.assertTrue(assign_coachs([target])[0])
        self.assertEqual(self.assignments(target)[-1][0], self.first.pk, '增量加課要沿用同單原教練')

    def test_solver_keeps_one_coach_for_non_consecutive_days_of_one_order(self):
        target = self.order([(DAYS[0], 8, 12), (DAYS[2], 8, 12)])
        rows = list(order_scheduler._reservations([target.pk]))
        parts = order_scheduler._new_parts(rows, order_scheduler._bookings([target.pk]), lambda: None)
        self.assertEqual(len(parts), 2)
        solution = order_scheduler._solve(parts, self.tenant.pk, lambda: None)
        self.assertEqual(len({coach.pk for coach in solution.values()}), 1, 'Day 1 + Day 3 兩位都空時不可主動拆成兩位')

    def test_solver_counts_fixed_lessons_of_the_same_order_as_a_switch(self):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        existing = self.order([(DAYS[0], 8, 12)], coach=self.first, status='auto_assigned')
        existing.group = group
        existing.save(update_fields=['group'])
        target = self.order([(DAYS[2], 8, 12)])
        target.group = group
        target.save(update_fields=['group'])
        # 第二位本週完全沒課，工時成本較低；沿用原教練的優先權要高過工時。
        self.equalize_season_hours()
        rows = list(order_scheduler._reservations([target.pk]))
        parts = order_scheduler._new_parts(rows, order_scheduler._bookings([target.pk]), lambda: None)
        fixed = order_scheduler._fixed_coach_entries({group.pk}, {target.pk})
        self.assertEqual({entry[3] for entry in fixed[group.pk]}, {self.first.pk})
        solution = order_scheduler._solve(parts, self.tenant.pk, lambda: None, fixed)
        self.assertEqual(solution[0].pk, self.first.pk)

    def test_shared_class_lessons_are_not_used_as_fixed_coach_entries(self):
        from .models import SharedCourseClass

        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        shared = self.order([(DAYS[0], 8, 12)], coach=self.first, status='auto_assigned')
        shared.group = group
        shared.save(update_fields=['group'])
        self.assertIn(group.pk, order_scheduler._fixed_coach_entries({group.pk}))
        shared_class = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus, resort=self.resort, template=self.template, date=DAYS[0],
            start_time=time(8), end_time=time(12), ability_level='no_exp',
        )
        Reservation.objects.filter(pk=shared.pk).update(shared_course_class=shared_class)
        self.assertNotIn(group.pk, order_scheduler._fixed_coach_entries({group.pk}))

    def test_reassigning_after_a_coach_declines_keeps_one_coach_per_day(self):
        from .scheduler import reassign_single_reservation

        self.template.allowed_coaches.set([self.first, self.second, self.third])
        day = DAYS[0]
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        morning = self.order([(day, 8, 12)], coach=self.first, status='auto_assigned')
        morning.group = group
        morning.save(update_fields=['group'])
        afternoon = self.order([(day, 12, 16)], coach=self.second, status='pending_coach_confirmation')
        afternoon.group = group
        afternoon.save(update_fields=['group'])
        # 下午教練拒絕後改派：同一天上午是第一位，只能改派給第一位。
        self.reservation_for([(day, 12, 16)], template=self.template, coach=self.first, status='manually_assigned')
        # 第一位下午被別人占住 → 沒有符合 1A 的教練，不可改成第三位而造成同日兩位教練。
        self.assertFalse(reassign_single_reservation(afternoon.pk))
        afternoon.refresh_from_db()
        self.assertNotEqual(afternoon.preferred_coach_id, self.third.pk)


class MixedOrderCheckoutTests(TestCase):
    def setUp(self):
        checkout_fixtures.AdvancedBookingScopeTests.setUp(self)
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        self.first, self.second = self.create_coach(), self.create_coach()
        self.day = timezone.localdate() + timedelta(days=30)
        full_day = CourseTemplate.objects.create(
            course_type=self.private_template.course_type, name='整天課', duration_hours=8,
        )
        CoursePricing.objects.get(templates=self.private_template).templates.add(full_day)
        self.courses = self.payload['cart'][0]['courses']
        self.courses.append(dict(self.courses[0]))
        for offset, (item, template, start, end) in enumerate(zip(
            self.courses, (self.private_template, full_day, self.private_template), ('08:00', '08:00', '12:00'),
            ('12:00', '16:00', '16:00'),
        )):
            item.update(date=str(self.day + timedelta(days=offset)), courseTemplateId=template.pk,
                        courseTemplateName=template.name, durationHours=template.duration_hours,
                        timeSlotStart=start, timeSlotEnd=end)
        self.checkout_url = '/booking/snowland/api/create-reservation/'

    create_coach = coach_fixtures.SchedulerScopeLeaveTests.coach
    leave = SchedulerOrders.leave

    def test_regular_checkout_splits_three_mixed_lessons_and_creates_one_payment(self):
        self.leave(self.first, self.day + timedelta(days=2))
        self.leave(self.second, self.day, self.day + timedelta(days=1))
        response = self.api.post(self.checkout_url, self.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['requires_payment'])
        group_id, = response.data['reservation_group_ids']
        group = ReservationGroup.objects.get(pk=group_id)
        self.assertEqual(group.payments.count(), 1)
        self.assertEqual(group.reservations.count(), 2)
        self.assertEqual(list(Booking.objects.filter(reservation__group=group).order_by('date').values_list(
            'reservation__preferred_coach_id', 'is_scheduled', 'course_template__duration_hours',
        )), [(self.first.pk, True, 4), (self.first.pk, True, 8), (self.second.pk, True, 4)])

    def test_staff_link_checkout_uses_the_same_split_and_consumes_the_link(self):
        self.leave(self.first, self.day + timedelta(days=2))
        self.leave(self.second, self.day, self.day + timedelta(days=1))
        link = StaffBookingLink.objects.create(
            client=self.client_record, campus=self.campus, cart_snapshot=self.payload['cart'],
            created_by=self.api.handler._force_user, expires_at=timezone.now() + timedelta(days=1),
        )
        response = self.api.post(self.checkout_url, {**self.payload, 'staff_link': str(link.token)}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        group = ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])
        self.assertEqual(group.reservations.count(), 2)
        self.assertEqual(group.payments.count(), 1)
        link.refresh_from_db()
        self.assertIsNotNone(link.used_at)

    def test_line_quote_confirmation_assigns_every_lesson_and_returns_payment(self):
        self.leave(self.first, self.day + timedelta(days=2))
        self.leave(self.second, self.day, self.day + timedelta(days=1))
        actor = self.api.handler._force_user
        session = ChatBookingSession.objects.create(
            client=self.client_record, user=actor, channel=ChatBookingSession.CHANNEL_LINE,
            slot_values={'policy_accepted': True}, expires_at=timezone.now() + timedelta(days=1),
        )
        ChatBookingDraft.objects.create(
            session=session, cart=self.payload['cart'], contact=self.payload['contact'],
            status=ChatBookingDraft.STATUS_QUOTED, quote_expires_at=timezone.now() + timedelta(minutes=10),
        )
        result = commit_draft(session, actor)
        self.assertTrue(result['requires_payment'], result)
        group = ReservationGroup.objects.get(pk=result['reservation_group_ids'][0])
        self.assertEqual(group.reservations.count(), 2)
        self.assertEqual(Booking.objects.filter(reservation__group=group, is_scheduled=True).count(), 3)

    def test_pending_coach_on_a_split_child_keeps_payment_closed(self):
        self.second.availability_status = 'passive'
        self.second.save(update_fields=['availability_status'])
        self.leave(self.first, self.day + timedelta(days=2))
        self.leave(self.second, self.day, self.day + timedelta(days=1))
        response = self.api.post(self.checkout_url, self.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['pending_coach_confirmation'])
        self.assertFalse(response.data['requires_payment'])
        group = ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])
        self.assertEqual(list(group.reservations.order_by('pk').values_list('status', flat=True)),
                         ['auto_assigned', 'pending_coach_confirmation'])
        self.assertFalse(group.payments.exists())

    def test_failed_mixed_checkout_preserves_all_lessons_for_manual_assignment(self):
        # A free qualified coach who is not auto-assignable keeps the slot bookable while the scheduler fails.
        manual = self.create_coach()
        Coach.objects.filter(pk=manual.pk).update(auto_assignment_enabled=False)
        self.leave(self.first, self.day)
        self.leave(self.second, self.day)
        response = self.api.post(self.checkout_url, self.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['scheduling_failed'])
        self.assertFalse(response.data['requires_payment'])
        group = ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])
        row = group.reservations.get()
        self.assertEqual(row.status, 'auto_assignment_failed')
        self.assertEqual(row.bookings.filter(is_scheduled=False).count(), 3)
        self.assertFalse(group.payments.exists())

    def test_new_and_legacy_checkout_use_public_reason_when_no_coach_can_cover_all_lessons(self):
        self.create_coach()
        Coach.objects.filter(client=self.client_record).exclude(pk__in=(self.first.pk, self.second.pk)).update(
            auto_assignment_enabled=False,
        )
        self.leave(self.first, self.day)
        self.leave(self.second, self.day)

        response = self.api.post(self.checkout_url, self.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['scheduling_failed'])
        public_reason = '目前沒有同一位教練可上完這組所有日期；教練可能已請假，或未開放此校區。可嘗試進階排課，分日安排不同教練。'
        self.assertEqual(response.data['conflict_details']['reason'], public_reason)
        session, _ = CourseSession.objects.get_or_create(
            template=self.private_template, start_time=time(8), end_time=time(12),
        )
        legacy_payload = {'courses': [{
            'resort': self.resort.name, 'courseType': self.private_template.course_type_id,
            'peopleCount': 1, 'language': '中文', 'abilityLevel': 'no_exp',
            'booking': [{'timeSlot': session.pk, 'session_id': session.pk, 'course': 'QA 私人課',
                         'date': str(self.day + timedelta(days=offset))} for offset in range(3)],
        }]}
        for url in ('/booking/snowland/api/create_reservation/', '/booking/api/create_reservation/'):
            with self.subTest(url=url):
                legacy = self.api.post(url, legacy_payload, format='json')
                self.assertEqual(legacy.status_code, 409, legacy.content)
                self.assertEqual(legacy.json()['details']['reason'], public_reason)
                for payload in (response.data, legacy.json()):
                    for private_term in ('到職', '離職', '不在職'):
                        self.assertNotIn(private_term, str(payload))


@skipUnlessDBFeature('has_select_for_update')
class OrderSchedulerConcurrencyTests(SchedulerOrders, TransactionTestCase):
    def test_concurrent_orders_serialize_for_the_only_eligible_coach(self):
        # Rule 2A: nobody else's lesson is moved, so two orders racing for the only
        # eligible coach must be serialized: one wins, the other fails untouched.
        template = self.restrict(self.first)
        targets = [self.reservation_for(MIXED, template=template) for _ in range(2)]
        start = Barrier(2, timeout=10)

        def schedule(pk):
            close_old_connections()
            try:
                target = Reservation.objects.get(pk=pk)
                start.wait()
                return assign_coachs([target])
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(schedule, [target.pk for target in targets]))
        self.assertEqual(sum(success for success, _ in results), 1)
        for target, (success, report) in zip(targets, results):
            self.assertEqual(self.assignments(target), [(self.first.pk, True) if success else (None, False)] * 3)
            if success:
                self.assertFalse(report.get('displaced_reservation_ids'))
