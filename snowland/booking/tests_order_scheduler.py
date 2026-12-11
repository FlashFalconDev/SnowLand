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
from Coursekit.models import CoursePricing, CourseTemplate

from . import order_scheduler
from .assessment import COACH_DRAFT_KEY
from .models import (
    Booking, CourseEvaluation, MemberDetail, NotificationDelivery, NotificationTemplate, OrderDiscountUsage, Payment, Reservation,
    ReservationGroup, StaffBookingLink,
)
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
    def test_expired_hold_is_excluded_from_nearby_reoptimization_candidates(self):
        expired = self.reservation_for(MIXED[:1], coach=self.first, status='auto_assigned')
        open_order = self.reservation_for(MIXED[:1], coach=self.second, status='auto_assigned')
        Payment.objects.create(reservation_group=expired.group, status='unpaid', expires_at=self.now)
        target = self.reservation_for(MIXED[:1])
        bookings = order_scheduler._bookings([target.pk])
        check = order_scheduler.scheduler._no_deadline
        parts = order_scheduler._new_parts([target], bookings, check)
        nearby = order_scheduler._nearby_assignments(parts, self.tenant.pk, [target.pk], check)

        self.assertEqual([part.reservation.pk for part in nearby], [open_order.pk])

    def test_november_11_to_13_one_coach_preserves_original_reservation_and_old_assignments(self):
        old = self.reservation_for([(DAYS[1], 8, 16)], coach=self.first, status='auto_assigned')
        target = self.reservation_for(MIXED)
        with patch.object(order_scheduler, '_nearby_assignments', side_effect=AssertionError):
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
        with patch.object(order_scheduler, '_nearby_assignments', side_effect=AssertionError):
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

    @patch.object(type(connections['default'].features), 'can_return_rows_from_bulk_insert', False)
    def test_november_11_to_13_requires_all_relevant_days_in_one_reoptimization(self):
        target = self.request_with_split()
        self.leave(self.second, DAYS[1])
        old_template = self.restrict(self.first, self.third)
        old = [self.reservation_for([interval], template=old_template, coach=self.first, status='auto_assigned')
               for interval in MIXED[1:]]
        unrelated = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        outside = [Reservation(group=unrelated, resort=self.resort, course_type=self.kind, course_template=old_template,
                               preferred_coach=self.first, status='auto_assigned',
                               assignment_unpublished_until=self.now + timedelta(days=10)) for _ in range(80)]
        Reservation.objects.bulk_create(outside)
        reservation_ids = unrelated.reservations.values_list('pk', flat=True)
        Booking.objects.bulk_create([
            Booking(reservation_id=reservation_id, date=DAYS[0] - timedelta(days=1), start_time=time(8),
                    end_time=time(16), is_scheduled=True) for reservation_id in reservation_ids
        ])
        actual_cohort = []
        nearby = order_scheduler._nearby_assignments

        def capture_cohort(*args):
            parts = nearby(*args)
            actual_cohort.extend(part.reservation.pk for part in parts)
            return parts

        with patch.object(order_scheduler, '_nearby_assignments', side_effect=capture_cohort):
            success, report = assign_coachs([target])
        self.assertTrue(success, report)
        self.assertEqual(actual_cohort, [row.pk for row in old])
        self.assertEqual(self.assignments(target), [(self.second.pk, True)] + [(self.first.pk, True)] * 2)
        self.assertEqual(report['displaced_reservation_ids'], [row.pk for row in old])
        self.assertEqual([self.old_coach(row) for row in old], [self.third.pk] * 2)
        self.assertEqual(old[0].group.revisions.get().snapshot['displaced_reservation_ids'], [old[0].pk])
        self.assertEqual(unrelated.reservations.filter(preferred_coach=self.first).count(), 80)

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

    @patch.object(type(connections['default'].features), 'can_return_rows_from_bulk_insert', False)
    def test_same_day_morning_and_afternoon_can_have_different_coaches(self):
        day = DAYS[0]
        self.template.allowed_coaches.set([self.first, self.second])
        self.reservation_for([(day, 8, 12)], coach=self.first, status='manually_assigned')
        self.reservation_for([(day, 12, 16)], coach=self.second, status='manually_assigned')
        target = self.reservation_for([(day, 8, 12), (day, 12, 16)])
        self.assertTrue(assign_coachs([target])[0])
        self.assertEqual(self.assignments(target), [(self.second.pk, True), (self.first.pk, True)])
        self.assertEqual(target.group.reservations.live().count(), 2)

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

    def test_unlock_allows_moving_a_previously_eligible_assignment(self):
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned', scheduling_locked=True)
        target = self.reservation_for([MIXED[1]], template=self.restrict(self.first))
        member = MemberDetail.objects.create(reservation=old)
        draft = CourseEvaluation.objects.create(
            booking=old.bookings.get(), member=member, coach=self.first,
            coach_notes='改期後的草稿', coach_assessment={COACH_DRAFT_KEY: True},
        )
        self.assertFalse(assign_coachs([target])[0])
        Reservation.objects.filter(pk=old.pk).update(scheduling_locked=False)
        self.assertTrue(assign_coachs([target])[0])
        self.assertEqual(self.old_coach(old), self.third.pk)
        draft.refresh_from_db()
        self.assertEqual((draft.member_id, draft.coach_id, draft.coach_notes), (member.pk, self.third.pk, '改期後的草稿'))

    def test_daily_cap_applies_only_to_moves_and_allows_exactly_three(self):
        day = DAYS[0]
        old_template = self.restrict(self.first, self.third)
        original = [self.reservation_for([(day, hour, hour + 1)], template=old_template,
                                         coach=self.first, status='auto_assigned') for hour in range(8, 12)]
        target = self.reservation_for([(day, 8, 12)], template=self.restrict(self.first))
        self.assertFalse(assign_coachs([target])[0])
        self.assertEqual([self.old_coach(row) for row in original], [self.first.pk] * 4)
        original.pop().delete()
        self.assertTrue(assign_coachs([target])[0])
        self.assertEqual([self.old_coach(row) for row in original], [self.third.pk] * 3)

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

    def test_split_search_timeout_leaves_time_for_reoptimization(self):
        target = self.request_with_split()
        self.leave(self.second, DAYS[1])
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned')
        clock = [0]
        has_conflict = order_scheduler._has_conflict

        def expire_after_tentative_assignment(part, coach_id, busy):
            # The new order's morning slot enters the busy map during backtracking.
            if clock[0] == 0 and (DAYS[0], time(8), time(12)) in busy[self.second.pk]:
                clock[0] = 3.2
            return has_conflict(part, coach_id, busy)

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler, '_has_conflict', side_effect=expire_after_tentative_assignment),
            patch.object(order_scheduler, '_solve', wraps=order_scheduler._solve) as solve,
        ):
            success, report = assign_coachs([target])

        self.assertEqual(solve.call_count, 2)
        self.assertEqual(clock[0], 3.2)
        self.assertTrue(success, report)
        self.assertEqual(report['displaced_reservation_ids'], [old.pk])
        self.assertEqual(self.assignments(target), [(self.second.pk, True)] + [(self.first.pk, True)] * 2)
        self.assertEqual(self.assignments(old), [(self.third.pk, True)])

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
            patch.object(order_scheduler, '_nearby_assignments', side_effect=AssertionError('Split has a solution')),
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

        def expire_split(parts, tenant_id, days, check):
            clock[0] = 3.3
            check()
            self.fail('Split search continued after its cutoff')

        def expire_nearby(parts, tenant_id, requested, check):
            clock[0] = 4.5
            check()
            self.fail('Nearby search continued after its cutoff')

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler, '_solve', side_effect=expire_split),
            patch.object(order_scheduler, '_nearby_assignments', side_effect=expire_nearby),
        ):
            success, report = assign_coachs([first, second, later])

        self.assertEqual(clock[0], 4.5)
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

    def test_split_write_timeout_rolls_back_before_trying_nearby(self):
        target = self.request_with_split()
        old = self.reservation_for([(DAYS[0], 12, 16)], coach=self.second, status='auto_assigned')
        clock = [0]
        apply_solution = order_scheduler._apply_solution

        def expire_first_write(*args):
            report = apply_solution(*args)
            if clock[0] == 0:
                clock[0] = 3.4
            return report

        with (
            patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(order_scheduler, '_apply_solution', side_effect=expire_first_write) as write,
        ):
            success, report = assign_coachs([target])

        self.assertTrue(success, report)
        self.assertEqual(write.call_count, 2)
        self.assertEqual(target.group.reservations.live().count(), 2)
        first, middle, last = self.assignments(target)
        self.assertEqual(first, (self.second.pk, True))
        self.assertIn(middle, [(self.first.pk, True), (self.second.pk, True)])
        self.assertEqual(last, (self.first.pk, True))
        self.assertEqual(self.assignments(old), [(self.second.pk, True)])
        self.assertFalse(old.group.revisions.exists())

    def test_timeout_after_writing_rolls_back_every_booking_and_moved_id(self):
        target = self.reservation_for([MIXED[1]], template=self.restrict(self.first))
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned')
        clock = [0]
        real_record = order_scheduler.record_order_revision

        def expire(*args, **kwargs):
            real_record(*args, **kwargs)
            clock[0] = 2

        with patch.object(order_scheduler, 'monotonic', side_effect=lambda: clock[0]), patch.object(
            order_scheduler, 'record_order_revision', side_effect=expire,
        ):
            success, report = assign_coachs([target])
        self.assertFalse(success)
        self.assertIn('逾時', report['error'])
        self.assertEqual(self.assignments(target), [(None, False)])
        self.assertEqual(self.old_coach(old), self.first.pk)
        self.assertFalse(old.group.revisions.exists())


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


@skipUnlessDBFeature('has_select_for_update')
class OrderSchedulerConcurrencyTests(SchedulerOrders, TransactionTestCase):
    def test_concurrent_orders_serialize_before_reoptimizing_the_same_old_course(self):
        old = self.reservation_for([MIXED[1]], template=self.restrict(self.first, self.third),
                                   coach=self.first, status='auto_assigned')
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
                self.assertEqual(report['displaced_reservation_ids'], [old.pk])
        self.assertEqual(self.old_coach(old), self.third.pk)
        self.assertEqual(old.group.revisions.count(), 1)
