from datetime import time, timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

from API import tests_order_group_split as split_fixtures
from Coach.models import CoachLeaveRequest
from Coursekit.models import CourseTemplate
from booking.lesson_member_origins import has_origin_day_coach_conflict, live_origins
from booking.models import Booking, LessonMemberOrigin, MemberDetail, Reservation, ReservationGroup
from booking.scheduler import assign_coachs


@patch('API.order_group_merge.COMPAT_RESTORE_PAUSED', False)
class ConsoleOriginDayTests(TestCase):
    coach = split_fixtures.GlobalSplitAssignmentTests.coach
    prepare_lessons = split_fixtures.GlobalSplitAssignmentTests.prepare_lessons
    rows = split_fixtures.GlobalSplitAssignmentTests.rows

    def setUp(self):
        split_fixtures.GlobalSplitAssignmentTests.setUp(self)
        self.gamma = self.coach()

    def split_pair(self, morning_coaches, afternoon_coaches, *, different_day=False):
        self.template.allowed_coaches.set(morning_coaches)
        self.afternoon_template.allowed_coaches.set(afternoon_coaches)
        if different_day:
            Booking.objects.filter(pk=self.afternoon.pk).update(date=self.booking.date + timedelta(days=1))
        self.split_public(self.reservation, self.booking, self.afternoon)
        self.sibling = self.afternoon.reservation

    def split_public(self, source, morning, afternoon):
        url = self.url + 'group-split/'
        response = self.api.post(url, {'action': 'preview', 'reservation_id': source.pk,
                                      'booking_ids': [afternoon.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        preview = response.data['data']
        self.assertTrue(preview['can_confirm'], preview)
        response = self.api.post(url, {'action': 'confirm', 'preview_token': preview['preview_token'],
                                      'confirmed': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        afternoon.refresh_from_db()
        self.assertNotEqual(source.pk, afternoon.reservation_id)
        self.assertEqual(list(live_origins().filter(booking_id__in=[morning.pk, afternoon.pk])
                              .order_by('booking_id').values_list('booking_id', 'original_reservation_id')),
                         [(morning.pk, source.pk), (afternoon.pk, source.pk)])

    def snapshot(self):
        return (split_fixtures.SplitSetup.state(self), list(ReservationGroup.objects.filter(pk=self.group.pk).values()),
                list(MemberDetail.objects.filter(reservation__group=self.group).order_by('pk').values()),
                list(LessonMemberOrigin.objects.filter(revision__group=self.group).order_by('pk').values()))

    def reservation_snapshot(self, reservation):
        return (list(Reservation.objects.filter(pk=reservation.pk).values()),
                list(Booking.objects.filter(reservation=reservation).order_by('pk').values()),
                list(MemberDetail.objects.filter(reservation=reservation).order_by('pk').values()))

    def console(self, selected, *, updates=()):
        # Observe the real solver, including the exact selection constructed by the public view.
        with patch('booking.scheduler.assign_coachs', wraps=assign_coachs) as solver:
            response = self.api.put(self.url, {'action': 'schedule', 'reservation_updates': list(updates)}, format='json')
        solver.assert_called_once()
        actual_ids = [row.pk for row in solver.call_args.kwargs['reservations_to_assign']]
        self.assertCountEqual(actual_ids, [row.pk for row in selected])
        print(f'PUBLIC console selected={actual_ids}; HTTP={response.status_code}; rows={self.rows()}', flush=True)
        return response

    def extra(self, coach, *, day=None, assigned=True):
        template = CourseTemplate.objects.create(course_type=self.kind, name='QA unrelated', duration_hours=4)
        template.resorts.add(self.resort)
        template.allowed_coaches.set([coach])
        row = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                         course_template=template, max_ability_level='no_exp',
                                         preferred_coach=coach if assigned else None,
                                         status='manually_assigned' if assigned else 'created')
        Booking.objects.create(reservation=row, date=day or self.booking.date, start_time=time(9), end_time=time(13),
                               course_template=template, is_scheduled=assigned)
        return row

    def manual_first(self, designated):
        result = self.api.put(self.url, {'action': 'save', 'reservation_updates': [
            {'reservation_id': self.reservation.pk, 'coach_id': self.alpha.pk},
        ]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        if designated:
            Reservation.objects.filter(pk=self.reservation.pk).update(is_preferred_coach=True, status='auto_assigned')

    def assert_pair(self, first, second):
        self.assertEqual(self.rows(), [first, second])
        self.assertFalse(has_origin_day_coach_conflict(self.group))

    def test_console_both_common(self):
        self.split_pair([self.alpha, self.gamma], [self.beta, self.gamma])
        response = self.console([self.reservation, self.sibling])
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_pair(*[(self.gamma.pk, 'auto_assigned', True)] * 2)

    def test_console_both_disjoint(self):
        self.split_pair([self.alpha], [self.beta])
        before = self.snapshot()
        response = self.console([self.reservation, self.sibling])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.snapshot(), before)

    def test_console_both_disjoint_with_unrelated_overlap(self):
        self.split_pair([self.alpha], [self.beta])
        extra = self.extra(self.gamma, assigned=False)
        before = self.snapshot()
        response = self.console([self.reservation, self.sibling, extra])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.snapshot(), before)

    def test_console_overlap_can_find_common_coach(self):
        common = self.coach()
        self.split_pair([self.alpha, common], [self.beta, common])
        extra = self.extra(self.gamma, assigned=False)
        response = self.console([self.reservation, self.sibling, extra])
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_pair(*[(common.pk, 'auto_assigned', True)] * 2)
        extra.refresh_from_db()
        self.assertEqual(extra.preferred_coach_id, self.gamma.pk)

    def test_console_common_coach_on_leave_cannot_be_used(self):
        common = self.coach()
        self.split_pair([self.alpha, common], [self.beta, common])
        extra = self.extra(self.gamma, assigned=False)
        CoachLeaveRequest.objects.create(coach=common, start_date=self.booking.date, end_date=self.booking.date,
                                         status='approved')
        before = self.snapshot()
        self.assertEqual(self.console([self.reservation, self.sibling, extra]).status_code, 400)
        self.assertEqual(self.snapshot(), before)

    def test_console_single_preserves_manual_or_designated_sibling(self):
        for designated in (False, True):
            for available in (False, True):
                with self.subTest(designated=designated, available=available), transaction.atomic():
                    self.split_pair([self.alpha], [self.alpha, self.beta] if available else [self.beta])
                    self.manual_first(designated)
                    self.extra(self.gamma)  # An unrelated overlapping line bypasses the order-wide continuity heuristic.
                    fixed = self.reservation_snapshot(self.reservation)
                    before = self.snapshot()
                    response = self.console([self.sibling])
                    self.assertEqual(response.status_code, 200 if available else 400, response.data)
                    self.assertEqual(self.reservation_snapshot(self.reservation), fixed)
                    if available:
                        self.assert_pair((self.alpha.pk, 'auto_assigned' if designated else 'manually_assigned', True),
                                         (self.alpha.pk, 'auto_assigned', True))
                    else:
                        self.assertEqual(self.snapshot(), before)
                    transaction.set_rollback(True)

    def test_console_two_calls_keeps_previously_scheduled_group(self):
        self.split_pair([self.alpha], [self.beta])
        self.extra(self.gamma)
        lock_url = self.url + f'reservations/{self.sibling.pk}/scheduling-lock/'
        self.assertEqual(self.api.put(lock_url, {'locked': True}, format='json').status_code, 200)
        untouched = self.reservation_snapshot(self.sibling)
        self.assertEqual(self.console([self.reservation]).status_code, 200)
        self.assertEqual(self.reservation_snapshot(self.sibling), untouched)
        self.assertEqual(self.api.put(lock_url, {'locked': False}, format='json').status_code, 200)
        before = self.snapshot()
        response = self.console([self.sibling])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.snapshot(), before)

    def test_direct_two_calls_only_requested_group_is_assigned(self):
        self.split_pair([self.alpha], [self.alpha, self.beta])
        self.extra(self.gamma)
        untouched = self.reservation_snapshot(self.sibling)
        self.assertTrue(assign_coachs(reservations_to_assign=[self.reservation])[0])
        self.assertEqual(self.reservation_snapshot(self.sibling), untouched)
        fixed = self.reservation_snapshot(self.reservation)
        self.assertTrue(assign_coachs(reservations_to_assign=[self.sibling])[0])
        self.assertEqual(self.reservation_snapshot(self.reservation), fixed)
        self.assert_pair(*[(self.alpha.pk, 'auto_assigned', True)] * 2)

    def test_direct_no_fallback_respects_fixed_origin_day(self):
        self.split_pair([self.alpha], [self.beta])
        self.manual_first(False)
        self.extra(self.gamma)
        before = self.snapshot()
        success, report = assign_coachs(reservations_to_assign=[self.sibling], fallback=False)
        print(f'DIRECT fallback=False; success={success}; rows={self.rows()}', flush=True)
        self.assertFalse(success, report)
        self.assertEqual(self.snapshot(), before)

    def test_direct_no_fallback_backtracks_to_common_coach(self):
        common = self.coach()
        self.split_pair([self.alpha, common], [self.beta, common])
        self.extra(self.gamma)
        success, report = assign_coachs(reservations_to_assign=[self.reservation, self.sibling], fallback=False)
        self.assertTrue(success, report)
        self.assert_pair(*[(common.pk, 'auto_assigned', True)] * 2)

    def test_direct_no_fallback_rejects_two_conflicting_designations(self):
        self.split_pair([self.alpha], [self.beta])
        self.extra(self.gamma)
        for row, coach in ((self.reservation, self.alpha), (self.sibling, self.beta)):
            Reservation.objects.filter(pk=row.pk).update(preferred_coach=coach, is_preferred_coach=True)
        before = self.snapshot()
        success, report = assign_coachs(reservations_to_assign=[self.reservation, self.sibling], fallback=False)
        self.assertFalse(success, report)
        self.assertEqual(report['reason_codes'], ['same_origin_day'])
        self.assertEqual(self.snapshot(), before)

    def test_bulk_console_preserves_designated_sibling_on_failure(self):
        self.split_pair([self.alpha], [self.beta])
        self.manual_first(True)
        extra = self.extra(self.gamma)
        before = self.snapshot()
        url = '/api/admin/snowland/orders/bulk-reschedule/'
        body = {'order_ids': [self.group.pk], 'keep_manual': True}
        preview = self.api.post(url + 'preview/', body, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(self.snapshot(), before)
        with patch('booking.scheduler.assign_coachs', wraps=assign_coachs) as solver:
            response = self.api.post(url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        solver.assert_called_once()
        self.assertEqual([row.pk for row in solver.call_args.kwargs['reservations_to_assign']], [self.sibling.pk])
        result = response.data['data']['results'][0]
        print(f'PUBLIC bulk selected={[self.sibling.pk]}; outcome={result["outcome"]}; rows={self.rows()}', flush=True)
        self.assertEqual(result['outcome'], 'kept', result)
        self.assertEqual(self.snapshot(), before)

    def test_console_explicit_coach_cannot_override_fixed_origin_day(self):
        self.split_pair([self.alpha], [self.alpha, self.beta])
        self.manual_first(False)
        self.extra(self.gamma)
        before = self.snapshot()
        response = self.console([self.sibling], updates=[{'reservation_id': self.sibling.pk, 'coach_id': self.beta.pk}])
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.snapshot(), before)

    def test_console_different_days_same_origin(self):
        self.split_pair([self.alpha], [self.beta], different_day=True)
        self.assertEqual(self.console([self.reservation, self.sibling]).status_code, 200)
        self.assert_pair((self.alpha.pk, 'auto_assigned', True), (self.beta.pk, 'auto_assigned', True))

    def test_console_distinct_origins_same_order(self):
        self.split_pair([self.alpha], [self.alpha])
        other = self.extra(self.beta, assigned=False)
        morning = other.bookings.get()
        afternoon = self.prepare_lessons(other, morning, other.course_template)
        self.split_public(other, morning, afternoon)
        self.assertEqual(self.console([self.reservation, self.sibling, other, afternoon.reservation]).status_code, 200)
        self.assert_pair(*[(self.alpha.pk, 'auto_assigned', True)] * 2)
        self.assertEqual(self.rows([morning.pk, afternoon.pk]), [(self.beta.pk, 'auto_assigned', True)] * 2)


@patch('API.order_group_merge.COMPAT_RESTORE_PAUSED', False)
class ConsoleManualSubstitutionTests(split_fixtures.SplitSetup, TestCase):
    def test_console_preserves_cross_day_manual_alpha_beta_alpha(self):
        preview = self.preview()
        self.assertTrue(preview['can_confirm'], preview)
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        fixed = list(Reservation.objects.filter(group=self.group).order_by('pk').values())
        lessons = list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values())
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                           course_template=self.template, max_ability_level='no_exp')
        extra = Booking.objects.create(reservation=other, date=self.booking.date, start_time=time(9), end_time=time(13),
                                       course_template=self.template)
        response = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(Reservation.objects.filter(group=self.group).exclude(pk=other.pk).order_by('pk').values()), fixed)
        self.assertEqual(list(Booking.objects.filter(reservation__group=self.group).exclude(pk=extra.pk).order_by('pk').values()), lessons)
        extra.refresh_from_db()
        self.assertTrue(extra.is_scheduled)
        self.assertEqual(extra.reservation.preferred_coach_id, self.beta.pk)
        self.assertFalse(has_origin_day_coach_conflict(self.group))
