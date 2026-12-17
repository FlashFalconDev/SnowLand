from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.admin.models import LogEntry
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coursekit.models import CourseSession
from booking.models import Booking, BookingClosure, NotificationDelivery, NotificationTemplate, Payment, Reservation, ReservationGroup, StaffBookingLink, StaffLinkCapacityHold
from booking.operations import record_order_revision

from .tests_staff_link_capacity_holds import StaffHoldFixture


class AutoYieldFixture(StaffHoldFixture):
    def setUp(self):
        super().setUp()
        alternate = Coach.objects.create(client=self.tenant, name='備用教練', languages=['zh'])
        alternate.campuses.add(self.campus)
        CoachResort.objects.create(coach=alternate, resort=self.resort)
        CoachCourseLevel.objects.create(coach=alternate, course_type=self.kind, ability_levels=['no_exp'])
        self.old = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.member)
        self.reservation = Reservation.objects.create(
            group=self.old, resort=self.resort, course_type=self.kind, course_template=self.template,
            status='created', course_fee=13600, discount_amount=1600,
        )
        self.lesson = self.add_lesson(self.day)
        record_order_revision(self.old, change_type='create', reason='QA 建單')
        self.reservation.preferred_coach = self.pool_coach
        self.reservation.status = 'auto_assigned'
        self.reservation.assignment_unpublished_until = timezone.now() + timedelta(days=14)
        self.reservation.save(update_fields=['preferred_coach', 'status', 'assignment_unpublished_until'])
        self.payment = Payment.objects.create(
            reservation_group=self.old, user=self.member, status='paid', DataJSON={'amount': 12000},
        )
        self.cart[0]['coach'] = self.pool_coach.pk
        self.cart[0].pop('totalPrice')

    def add_lesson(self, day):
        return Booking.objects.create(
            reservation=self.reservation, course_template=self.template, date=day,
            start_time=time(9), end_time=time(13), is_scheduled=True,
        )

    def payload(self, **overrides):
        return {
            'campus': self.campus.pk, 'title': '測試代客連結', 'expires_at': self.link.expires_at.isoformat(),
            'cart_snapshot': self.cart, 'hold_capacity': True, **overrides,
        }

    def preview(self, *, user=None, **overrides):
        return self.api_for(user or self.hq).post(self.list_url + 'preview-auto-yield/', self.payload(**overrides), format='json')

    def confirm(self, token, *, user=None, **overrides):
        defaults = self.payload(preview_token=token, confirmed=True)
        return self.api_for(user or self.hq).post(
            self.list_url + 'confirm-auto-yield/', {**defaults, **overrides}, format='json',
        )

    def assert_old_intact(self):
        self.reservation.refresh_from_db()
        self.lesson.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, self.pool_coach.pk)
        self.assertTrue(self.lesson.is_scheduled)
        self.assertEqual(self.old.revisions.count(), 1)


class StaffAutoYieldTests(AutoYieldFixture, TestCase):
    def test_read_only_preview_explicit_confirmation_and_public_checkout(self):
        preview = self.preview()
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertIsNotNone(preview.data['preview_token'])
        self.assertEqual(preview.data['groups'][0]['course_group'], 1)
        self.assertEqual(preview.data['groups'][0]['lessons'][0]['date'], self.day.isoformat())
        self.assertEqual(StaffBookingLink.objects.count(), 1)
        self.assertEqual(StaffLinkCapacityHold.objects.count(), 0)
        self.assert_old_intact()
        denied = self.confirm(preview.data['preview_token'], confirmed=False)
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assert_old_intact()

        before_payment = Payment.objects.filter(pk=self.payment.pk).values().get()
        response = self.confirm(preview.data['preview_token'])
        self.assertEqual(response.status_code, 201, response.data)
        link = StaffBookingLink.objects.get(pk=response.data['id'])
        self.assertEqual(link.capacity_holds.count(), 1)
        self.reservation.refresh_from_db()
        self.lesson.refresh_from_db()
        self.assertEqual(self.reservation.status, 'manual_assignment_needed')
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.lesson.is_scheduled)
        self.assertEqual((self.reservation.course_fee, self.reservation.discount_amount), (13600, 1600))
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), before_payment)
        revision = self.old.revisions.latest('version')
        self.assertEqual(revision.difference_amount, 0)
        self.assertEqual(revision.snapshot['displaced_reservation_ids'], [self.reservation.pk])
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.old.pk), change_message__contains='讓位').exists())
        self.assertEqual(NotificationDelivery.objects.filter(group=self.old).count(), 0)
        body = self.use_link(link)
        checkout = self.api_for(self.member).post(self.checkout_url, body, format='json')
        self.assertEqual(checkout.status_code, 200, checkout.data)
        self.assertFalse(checkout.data.get('scheduling_failed'))
        current = ReservationGroup.objects.get(pk=checkout.data['reservation_group_ids'][0])
        self.assertEqual(current.reservations.get().preferred_coach_id, self.pool_coach.pk)
        self.assertIsNotNone(link.capacity_holds.get().converted_at)

    def test_two_lesson_group_moves_together_and_keeps_unpaid_window(self):
        second = self.add_lesson(self.day + timedelta(days=1))
        record_order_revision(self.old, reason='QA 記錄同組課程')
        Payment.objects.filter(pk=self.payment.pk).update(
            status='unpaid', expires_at=timezone.now() + timedelta(days=1),
        )
        before_payment = Payment.objects.filter(pk=self.payment.pk).values().get()
        plan = self.preview()
        self.assertEqual(len(plan.data['groups'][0]['lessons']), 2, plan.data)
        response = self.confirm(plan.data['preview_token'])
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(list(self.reservation.bookings.order_by('pk').values_list('pk', 'is_scheduled')),
                         [(self.lesson.pk, False), (second.pk, False)])
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), before_payment)

    def test_cancellation_after_preview_does_not_leave_a_new_link(self):
        token = self.preview().data['preview_token']
        self.assertIsNotNone(token)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
        response = self.confirm(token)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(StaffBookingLink.objects.count(), 1)
        self.assertEqual(StaffLinkCapacityHold.objects.count(), 0)
        self.assert_old_intact()

    def test_staff_only_and_unapproved_public_request_never_moves_booking(self):
        for user in (self.member, self.author, self.manager('qa-scope-manager', self.campus)):
            denied = self.preview(user=user)
            self.assertEqual(denied.status_code, 403, denied.data)
        body = self.load_tab()
        body.pop('staff_link')
        body.pop('staff_link_version')
        body['cart'] = self.cart
        body['contact']['referralSource'] = '其他'
        response = self.api_for(self.member).post(self.checkout_url, body, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assert_old_intact()

    def test_old_course_is_protected_when_any_lesson_or_reservation_is_ineligible(self):
        for fields in (
            {'status': 'manually_assigned'},
            {'is_preferred_coach': True},
            {'scheduling_locked': True},
            {'assignment_unpublished_until': None},
            {'status': 'pending_coach_confirmation'},
        ):
            with self.subTest(fields=fields):
                Reservation.objects.filter(pk=self.reservation.pk).update(**fields)
                result = self.preview()
                self.assertEqual(result.status_code, 200, result.data)
                self.assertIsNone(result.data['preview_token'])
                self.assertFalse(result.data['groups'][0]['can_yield'])
                for key in fields:
                    Reservation.objects.filter(pk=self.reservation.pk).update(**{key: getattr(self.reservation, key)})
        self.add_lesson(self.day + timedelta(days=1))
        result = self.preview()
        self.assertIsNone(result.data['preview_token'], result.data)
        self.assert_old_intact()

    def test_staff_picker_marks_conflict_without_changing_public_picker(self):
        session = CourseSession.objects.get(template=self.template)
        params = {
            'staff_prepare': '1', 'campus_id': self.campus.pk, 'resort': self.resort.name,
            'courseTemplateId': self.template.pk, 'courseDates': self.day.isoformat(),
            'timeSlot': session.pk, 'abilityLevel': 'no_exp', 'language': 'zh',
        }
        route = '/booking/snowland/api/coaches/'
        ordinary = self.api_for(self.member).get(route, params)
        self.assertEqual(ordinary.status_code, 200, ordinary.data)
        self.assertNotIn(self.pool_coach.pk, [coach['pk'] for coach in ordinary.data['coach_list']])
        staff = self.api_for(self.hq).get(route, params)
        self.assertEqual(staff.status_code, 200, staff.data)
        conflicted = next(coach for coach in staff.data['coach_list'] if coach['pk'] == self.pool_coach.pk)
        self.assertTrue(conflicted['staff_yield_review'])
        self.assertNotIn('order_number', conflicted)
        self.assert_old_intact()

    def test_notification_and_cross_campus_conflict_never_disclose_or_yield(self):
        template = NotificationTemplate.objects.create(client=self.tenant, event='pre_course', channel='email',
                                                       name='課前提醒', subject='課前提醒', body='課前提醒')
        NotificationDelivery.objects.create(
            template=template, group=self.old, status='sent', recipient='qa@example.test',
            scheduled_at=timezone.now(), sent_at=timezone.now(),
        )
        result = self.preview()
        self.assertIsNone(result.data['preview_token'])
        self.old.campus = self.other_campus
        self.old.save(update_fields=['campus'])
        result = self.preview()
        self.assertIsNone(result.data['preview_token'])
        self.assertNotIn('order_number', result.data['groups'][0])
        self.assert_old_intact()

    def test_48_hour_strict_boundary_and_expired_preview(self):
        start = datetime.combine(self.day, time(9), tzinfo=ZoneInfo('Asia/Tokyo'))
        # Isolate the 48-hour guard from the earlier, independent publication cutoff.
        Reservation.objects.filter(pk=self.reservation.pk).update(
            assignment_unpublished_until=start - timedelta(hours=1),
        )
        with patch('booking.staff_auto_yield.timezone.now', return_value=start - timedelta(hours=48)):
            exact = self.preview(expires_at=(start - timedelta(hours=1)).isoformat())
        self.assertEqual(exact.status_code, 200, exact.data)
        self.assertIsNone(exact.data['preview_token'])
        with patch('booking.staff_auto_yield.timezone.now', return_value=start - timedelta(hours=48, seconds=1)):
            before = self.preview(expires_at=(start - timedelta(hours=1)).isoformat())
        self.assertEqual(before.status_code, 200, before.data)
        self.assertIsNotNone(before.data['preview_token'], before.data)
        token = self.preview().data['preview_token']
        import time as wall_clock

        with patch('django.core.signing.time.time', return_value=wall_clock.time() + 301):
            expired = self.confirm(token)
        self.assertEqual(expired.status_code, 409, expired.data)
        self.assert_old_intact()

    def test_preview_bound_to_actor_draft_and_same_old_group(self):
        token = self.preview().data['preview_token']
        self.assertEqual(self.confirm(token, title='另一單').status_code, 409)
        self.assertEqual(self.confirm(token, user=self.headquarters('other-approver')).status_code, 409)
        Reservation.objects.filter(pk=self.reservation.pk).update(scheduling_locked=True)
        self.assertEqual(self.confirm(token).status_code, 409)
        self.assertEqual(StaffBookingLink.objects.count(), 1)
        self.assert_old_intact()

    def test_resort_closure_blocks_preview_and_invalidates_a_pristine_preview(self):
        token = self.preview().data['preview_token']
        self.assertIsNotNone(token)
        BookingClosure.objects.create(client=self.tenant, resort=self.resort,
                                      date_from=self.day, date_to=self.day)
        result = self.preview()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertIsNone(result.data['preview_token'])
        self.assertTrue(result.data['blocks'], result.data)
        self.assertEqual(self.confirm(token).status_code, 409)
        self.assert_old_intact()
        self.assertEqual(StaffBookingLink.objects.count(), 1)

    def test_capacity_failure_rolls_back_audit_payment_link_and_yield(self):
        token = self.preview().data['preview_token']
        self.assertIsNotNone(token)
        Coach.objects.filter(name='備用教練', client=self.tenant).delete()
        response = self.confirm(token)
        self.assertEqual(response.status_code, 409, response.data)
        self.assert_old_intact()
        self.assertEqual(StaffBookingLink.objects.count(), 1)
        self.assertEqual(StaffLinkCapacityHold.objects.count(), 0)
        self.assertEqual(Payment.objects.get(pk=self.payment.pk).DataJSON, {'amount': 12000})
        self.assertEqual(LogEntry.objects.filter(object_id=str(self.old.pk)).count(), 0)


class StaffAutoYieldConcurrencyTests(AutoYieldFixture, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_two_concurrent_confirmations_only_one_claims_the_coach(self):
        token = self.preview().data['preview_token']
        self.assertIsNotNone(token)
        gate = Barrier(2)

        def confirm(index):
            try:
                gate.wait(timeout=15)
                return self.confirm(token).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(confirm, range(2))), [201, 409])
        self.assertEqual(self.old.revisions.count(), 2)
        self.assertEqual(StaffLinkCapacityHold.objects.count(), 1)
