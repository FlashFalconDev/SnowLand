from datetime import time, timedelta

from django.contrib.admin.models import LogEntry
from django.test import TestCase
from django.utils import timezone

from API import tests_order_assignment_scope as fixtures
from booking.api_views import get_group_payment_hold
from booking.models import Booking, OrderRevision, Reservation, ReservationGroup
from booking.schedule_publication import movable_assignments, visible_assignments
from booking.scheduler import assign_coachs, reassign_single_reservation
from Coursekit.models import CourseCategory, CourseType


class ManualScheduleLockTests(TestCase):
    setUp = fixtures.OrderAssignmentScopeTests.setUp
    coach = fixtures.OrderAssignmentScopeTests.coach

    def lock_original(self, status='manually_assigned'):
        first, alternative = self.coach(), self.coach()
        first.coachresort_set.update(assignment_score=100)
        alternative.coachresort_set.update(assignment_score=0)
        self.reservation.preferred_coach = first
        self.reservation.status = status
        self.reservation.save()
        self.booking.is_scheduled = True
        self.booking.save()
        return first, alternative

    def new_reservation(self, coach=None, start=time(9), end=time(13)):
        reservation = Reservation.objects.create(group=self.group, resort=self.resort,
            course_type=self.kind, course_template=self.template, max_ability_level='no_exp',
            preferred_coach=coach, is_preferred_coach=bool(coach), status='created')
        Booking.objects.create(reservation=reservation, date=self.booking.date,
            start_time=start, end_time=end, course_template=self.template)
        return reservation

    def assert_original(self, coach, status='manually_assigned'):
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, coach.pk)
        self.assertEqual(self.reservation.status, status)
        self.assertTrue(self.booking.is_scheduled)

    def test_manual_assignment_is_unchanged_even_if_explicitly_in_scheduler_batch(self):
        first, alternative = self.lock_original()
        success, report = assign_coachs([self.reservation])
        self.assertTrue(success, report)
        self.assert_original(first)

    def test_new_customer_preference_cannot_displace_manual_assignment(self):
        first, alternative = self.lock_original()
        new = self.new_reservation(first)
        success, report = assign_coachs([new])
        self.assertFalse(success, report)
        self.assert_original(first)
        new.refresh_from_db()
        self.assertEqual(new.status, 'created')
        self.assertFalse(new.bookings.get().is_scheduled)

    def test_new_customer_preference_does_not_move_existing_automatic_assignment(self):
        # Rule 2A: another customer's scheduled lesson is never moved for a new order.
        first, alternative = self.lock_original('auto_assigned')
        self.reservation.assignment_unpublished_until = timezone.now() + timedelta(days=10)
        self.reservation.save(update_fields=['assignment_unpublished_until'])
        self.booking.date = timezone.localdate() + timedelta(days=30)
        self.booking.save(update_fields=['date'])
        new = self.new_reservation(first)
        success, report = assign_coachs([new])
        self.assertFalse(success, report)
        self.assert_original(first, 'auto_assigned')
        new.refresh_from_db()
        self.assertFalse(new.bookings.get().is_scheduled)

    def test_can_lock_edit_coach_and_time_and_unlock_with_audit(self):
        first, alternative = self.lock_original('auto_assigned')
        lock_url = f'{self.url}reservations/{self.reservation.pk}/scheduling-lock/'
        response = self.api.put(lock_url, {'locked': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(self.api.get(self.url).data['data']['reservations'][0]['scheduling_locked'])
        changed = self.api.put(self.url, {
            'action': 'save',
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': alternative.pk}],
            'booking_updates': [{'booking_id': self.booking.pk, 'start_time': '10:00', 'end_time': '14:00'}],
        }, format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assert_original(alternative)
        self.assertEqual(self.booking.start_time, time(10))
        self.assertTrue(self.reservation.scheduling_locked)
        time_only = self.api.put(self.url, {
            'action': 'save',
            'booking_updates': [{'booking_id': self.booking.pk, 'start_time': '11:00', 'end_time': '15:00'}],
        }, format='json')
        self.assertEqual(time_only.status_code, 200, time_only.data)
        self.assert_original(alternative)
        self.assertEqual(self.booking.start_time, time(11))
        self.assertTrue(self.reservation.scheduling_locked)
        unlocked = self.api.put(lock_url, {'locked': False}, format='json')
        self.assertEqual(unlocked.status_code, 200, unlocked.data)
        self.reservation.refresh_from_db()
        self.assertFalse(self.reservation.scheduling_locked)
        events = list(LogEntry.objects.order_by('action_time', 'pk'))
        self.assertEqual([row.change_message for row in events], ['鎖定自動重排', '解除自動重排鎖定'])
        self.assertTrue(all(row.user_id and row.action_time for row in events))

    def test_initial_publication_deadline_is_cleared_when_admin_assigns_new_slot(self):
        coach = self.coach()
        self.booking.date = timezone.localdate() + timedelta(days=30)
        self.booking.save(update_fields=['date'])
        success, report = assign_coachs([self.reservation], new_order=True)
        self.assertTrue(success, report)
        assigned = Reservation.objects.filter(pk=self.reservation.pk)
        self.assertEqual(self.reservation.preferred_coach_id, coach.pk)
        self.assertIsNotNone(self.reservation.assignment_unpublished_until)
        self.assertFalse(assigned.filter(visible_assignments()).exists())

        replacement = self.coach()
        result = self.api.put(self.url, {
            'action': 'save',
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': replacement.pk}],
            'booking_updates': [{'booking_id': self.booking.pk, 'start_time': '10:00', 'end_time': '14:00'}],
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assert_original(replacement)
        self.assertEqual(self.booking.start_time, time(10))
        self.assertIsNone(self.reservation.assignment_unpublished_until)
        self.assertTrue(assigned.filter(visible_assignments()).exists())
        self.assertFalse(movable_assignments().filter(pk=self.reservation.pk).exists())

    def test_lock_uses_order_edit_permission_and_checks_the_order(self):
        from django.contrib.auth.models import User

        other = self.new_reservation()
        other.group = type(self.group).objects.create(client=self.tenant, campus=self.campus)
        other.save(update_fields=['group'])
        lock_url = f'{self.url}reservations/{other.pk}/scheduling-lock/'
        self.assertEqual(self.api.put(lock_url, {'locked': True}, format='json').status_code, 404)
        self.api.force_authenticate(User.objects.create_user('no-order-edit'))
        lock_url = f'{self.url}reservations/{self.reservation.pk}/scheduling-lock/'
        self.assertEqual(self.api.put(lock_url, {'locked': True}, format='json').status_code, 403)
        self.assertFalse(LogEntry.objects.exists())

    def test_locked_course_released_by_a_coach_rejection_still_requires_manual_assignment(self):
        self.coach()
        self.reservation.scheduling_locked = True
        self.reservation.save(update_fields=['scheduling_locked'])

        self.assertFalse(reassign_single_reservation(self.reservation.pk))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'auto_assignment_failed')
        self.assertTrue(self.reservation.scheduling_locked)
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.booking.is_scheduled)
        self.assertEqual(get_group_payment_hold(self.group)[1], 'scheduling_failed')

    def test_completed_and_form_filled_history_are_not_reassigned(self):
        for status in ('completed', 'form_filled'):
            with self.subTest(status=status):
                first, alternative = self.lock_original(status)
                success, report = assign_coachs([self.reservation])
                self.assertTrue(success, report)
                self.assert_original(first, status)

    def test_form_filled_lesson_still_reserves_its_coach(self):
        first, alternative = self.lock_original('form_filled')
        new = self.new_reservation(first)
        success, report = assign_coachs([new])
        self.assertFalse(success, report)
        self.assert_original(first, 'form_filled')

    def test_fixed_specified_manual_and_pending_lessons_count_without_moving(self):
        first, alternative = self.lock_original()
        first.coachresort_set.update(assignment_score=0)
        alternative.coachresort_set.update(assignment_score=10)
        target = self.new_reservation(start=time(13), end=time(17))
        for status, specified in (('manually_assigned', False), ('auto_assigned', True),
                                  ('pending_coach_confirmation', False)):
            with self.subTest(status=status):
                self.reservation.status = status
                self.reservation.is_preferred_coach = specified
                self.reservation.save(update_fields=['status', 'is_preferred_coach'])
                success, report = assign_coachs([target])
                self.assertTrue(success, report)
                target.refresh_from_db()
                # Rule 1A: same order, same day -> same coach as the fixed morning lesson.
                self.assertEqual(target.preferred_coach_id, first.pk)
                self.assert_original(first, status)
                self.assertEqual(self.reservation.is_preferred_coach, specified)

    def test_rescheduling_another_line_does_not_shuffle_manual_sibling(self):
        first, alternative = self.lock_original()
        second = self.new_reservation(start=time(13), end=time(17))
        second.preferred_coach = alternative
        second.status = 'auto_assigned'
        second.save()
        second.bookings.update(is_scheduled=True)
        result = self.api.put(self.url, {'action': 'schedule', 'reservation_updates': [
            {'reservation_id': second.pk, 'coach_id': None},
        ]}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assert_original(first)
        second.refresh_from_db()
        self.assertIsNotNone(second.preferred_coach_id)
        self.assertTrue(second.bookings.get().is_scheduled)

    def test_terminal_lines_in_a_batch_are_not_reopened(self):
        self.coach()
        for status in ('cancelled', 'deleted'):
            with self.subTest(status=status):
                self.reservation.status = status
                self.reservation.save()
                success, report = assign_coachs([self.reservation])
                self.assertTrue(success, report)
                self.reservation.refresh_from_db()
                self.booking.refresh_from_db()
                self.assertEqual(self.reservation.status, status)
                self.assertIsNone(self.reservation.preferred_coach_id)
                self.assertFalse(self.booking.is_scheduled)

    def test_remove_save_then_explicit_schedule_reassigns_without_fake_edit(self):
        first, alternative = self.lock_original()
        saved = self.api.put(self.url, {'action': 'save', 'reservation_updates': [
            {'reservation_id': self.reservation.pk, 'coach_id': None},
        ]}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'created')
        self.assertIsNone(self.reservation.preferred_coach_id)
        retried = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(retried.status_code, 200, retried.data)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.reservation.status, 'auto_assigned')
        self.assertIsNotNone(self.reservation.preferred_coach_id)
        self.assertTrue(self.booking.is_scheduled)

    def test_unchanged_auto_sibling_is_not_shuffled_by_retrying_an_unassigned_line(self):
        first, alternative = self.lock_original('auto_assigned')
        second = self.new_reservation(start=time(13), end=time(17))
        result = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assert_original(first, 'auto_assigned')
        second.refresh_from_db()
        self.assertIsNotNone(second.preferred_coach_id)
        self.assertTrue(second.bookings.get().is_scheduled)

    def test_retry_failure_keeps_unscheduled_course_payment_and_history_unchanged(self):
        coach = self.coach()
        coach.languages = ['en']
        coach.save()
        result = self.api.put(self.url, {'action': 'schedule', 'payment_status': 'paid'}, format='json')
        self.assertEqual(result.status_code, 400, result.data)
        self.assertEqual(result.data['reservation_id'], self.reservation.pk)
        self.assertIn(f'{self.booking.date} 09:00–13:00', result.data['msg'])
        self.assertIn('沒有教練會「zh」此語言', result.data['msg'])
        self.assertIn('整批變更已回復', result.data['msg'])
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.reservation.status, 'created')
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.booking.is_scheduled)
        self.assertEqual(self.payment.status, 'pending')
        self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())

    def test_schedule_failure_from_displaced_order_only_reports_requested_group(self):
        coach = self.coach()
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, name='QA另一客人')
        displaced = Reservation.objects.create(
            group=other, resort=self.resort, course_type=self.kind, course_template=self.template,
            status='auto_assigned', preferred_coach=coach, max_ability_level='no_exp',
        )
        occupied = Booking.objects.create(
            reservation=displaced, date=self.booking.date,
            start_time=self.booking.start_time, end_time=self.booking.end_time,
            course_template=self.template, is_scheduled=True,
        )
        result = self.api.put(self.url, {'action': 'schedule', 'payment_status': 'paid', 'reservation_updates': [
            {'reservation_id': self.reservation.pk, 'coach_id': coach.pk},
        ]}, format='json')
        self.assertEqual(result.status_code, 400, result.data)
        self.assertEqual(result.data['reservation_id'], self.reservation.pk)
        self.assertIn(f'{self.booking.date} 09:00–13:00', result.data['msg'])
        self.assertIn('其他行程或暫留', result.data['msg'])
        self.assertNotIn(other.name, str(result.data))
        self.assertNotIn('conflict_details', result.data)
        displaced.refresh_from_db()
        occupied.refresh_from_db()
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(displaced.preferred_coach_id, coach.pk)
        self.assertTrue(occupied.is_scheduled)
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertEqual(self.payment.status, 'pending')

    def mark_as_import(self):
        self.payment.status = 'paid'
        self.payment.DataJSON = {'import_source': '內部導入', 'source_order_number': 'legacy-01'}
        self.payment.save(update_fields=['status', 'DataJSON'])

    def test_explicit_retry_includes_current_unassigned_imports_and_protects_named_and_photo_lines(self):
        first, other = self.lock_original('pending_coach_confirmation')
        self.mark_as_import()
        # The original named lesson occupies the slot and has a higher load.
        legacy = self.new_reservation(start=time(13), end=time(16))
        failed = self.new_reservation(start=time(16), end=time(18))
        photo = self.new_reservation(start=time(8), end=time(9))
        legacy.status, failed.status = 'manual_assignment_needed', 'auto_assignment_failed'
        legacy.save(update_fields=['status'])
        failed.save(update_fields=['status'])
        category = CourseCategory.objects.create(client=self.tenant, name='Portraits', service_type='photo')
        photo.course_type = CourseType.objects.create(category=category, name='Portrait session')
        photo.save(update_fields=['course_type'])

        detail = self.api.get(self.url)
        self.assertTrue(detail.data['data']['can_schedule_unassigned'])
        response = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_original(first, 'pending_coach_confirmation')
        legacy.refresh_from_db()
        failed.refresh_from_db()
        # Rule 1A: same order keeps the coach of the fixed lesson of that day.
        self.assertEqual(legacy.preferred_coach_id, first.pk)
        for reservation in (legacy, failed):
            self.assertEqual(reservation.status, 'auto_assigned')
            self.assertTrue(reservation.bookings.get().is_scheduled)
        photo.refresh_from_db()
        self.assertIsNone(photo.preferred_coach_id)
        self.assertFalse(photo.bookings.get().is_scheduled)
        self.assertFalse(self.api.get(self.url).data['data']['can_schedule_unassigned'])

    def test_retry_excludes_past_started_disabled_and_nonimport_manual_work(self):
        self.coach()
        self.reservation.status = 'manual_assignment_needed'
        self.reservation.save(update_fields=['status'])
        self.assertFalse(self.api.get(self.url).data['data']['can_schedule_unassigned'])
        self.mark_as_import()
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        self.assertFalse(self.api.get(self.url).data['data']['can_schedule_unassigned'])
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        for day in (timezone.localdate() - timedelta(days=1), timezone.localdate()):
            with self.subTest(day=day):
                Booking.objects.filter(pk=self.booking.pk).update(date=day, start_time=time(0))
                self.assertFalse(self.api.get(self.url).data['data']['can_schedule_unassigned'])
                result = self.api.put(self.url, {'action': 'schedule'}, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                self.reservation.refresh_from_db()
                self.assertEqual(self.reservation.status, 'manual_assignment_needed')
                self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())

    def test_import_retry_prefers_one_coach_for_three_consecutive_days(self):
        first, covering = self.coach(), self.coach()
        first.coachresort_set.update(assignment_score=100)
        self.mark_as_import()
        lessons = [self.reservation, self.new_reservation(), self.new_reservation()]
        for index, lesson in enumerate(lessons):
            lesson.status = 'auto_assignment_failed'
            lesson.save(update_fields=['status'])
            lesson.bookings.update(date=self.booking.date + timedelta(days=index))
        busy_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        busy = Reservation.objects.create(group=busy_group, resort=self.resort, preferred_coach=first,
                                          status='manually_assigned')
        Booking.objects.create(reservation=busy, date=self.booking.date + timedelta(days=1),
                               start_time=time(9), end_time=time(13), is_scheduled=True)

        response = self.api.put(self.url, {'action': 'schedule'}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(self.group.reservations.order_by('pk').values_list('preferred_coach_id', flat=True)),
                         [covering.pk] * 3)
        self.assertEqual(Booking.objects.filter(reservation__group=self.group, is_scheduled=True).count(), 3)
        busy.refresh_from_db()
        self.assertEqual((busy.status, busy.preferred_coach_id), ('manually_assigned', first.pk))

    def test_failed_legacy_import_retry_keeps_original_status_and_paid_receipt(self):
        self.mark_as_import()
        self.reservation.status = 'manual_assignment_needed'
        self.reservation.save(update_fields=['status'])
        retry = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(retry.status_code, 400, retry.data)
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.reservation.status, 'manual_assignment_needed')
        self.assertEqual(self.payment.status, 'paid')
        self.assertTrue(self.api.get(self.url).data['data']['can_schedule_unassigned'])
        self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())
