import json
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Resorts.models import Campus, Resorts
from booking.capacity import booking_slot, coach_occupancy_bookings, occupied_count
from booking.loyalty import DEFAULT_RULES, add_entry
from booking.management.commands.process_snowland_jobs import Command as ReminderJob
from booking.models import (
    Booking, CancellationRequest, MemberLoyaltyAccount, OrderLoyalty, Payment, Reservation, ReservationGroup,
    SharedCourseClass, StaffBookingLink, StaffLinkCapacityHold,
)
from booking.operations import cancel_unpaid_order
from booking.order_recovery import AUDIT_PREFIX, EXPIRY_KEY
from booking.tasks import auto_cancel_unpaid_reservations, expire_unpaid_payment


class RecoveryFixtures:
    @classmethod
    def create_fixtures(cls):
        cls.tenant = Client.objects.create(name='QA recovery', internal_code='recovery-qa')
        cls.campus = Campus.objects.create(client=cls.tenant, name='QA campus', code='recovery')
        cls.resort = Resorts.objects.create(client=cls.tenant, name='qa-recovery')
        cls.campus.resorts.add(cls.resort)
        category = CourseCategory.objects.create(client=cls.tenant, name='QA category')
        cls.kind = CourseType.objects.create(category=category, name='QA course')
        cls.template = CourseTemplate.objects.create(
            course_type=cls.kind, name='QA template', duration_hours=2, max_capacity=3,
        )
        cls.template.resorts.add(cls.resort)
        cls.coach = Coach.objects.create(client=cls.tenant, name='QA coach', languages=['zh'])
        cls.coach.campuses.add(cls.campus)
        CoachResort.objects.create(coach=cls.coach, resort=cls.resort)
        CoachCourseLevel.objects.create(coach=cls.coach, course_type=cls.kind, ability_levels=['level6'], price_level='Lv1')
        cls.owner = User.objects.create_user('recovery-buyer', 'buyer@example.test')
        cls.admin = User.objects.create_user('recovery-hq', 'hq@example.test')
        TenantStaffMembership.objects.create(client=cls.tenant, user=cls.admin, role='hq_admin', is_manager=True)

    def setUp(self):
        self.api = self.as_actor(self.admin)
        self.day = timezone.localdate() + timedelta(days=5)
        self.group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner)
        self.reservation, self.booking = self.lesson_for(self.group, coach=self.coach)
        self.payment = Payment.objects.create(
            reservation_group=self.group, user=self.owner, status='unpaid', payment_method='TT',
            expires_at=timezone.now() - timedelta(days=1), DataJSON={'qa_receipt_reference': 'synthetic'},
        )
        self.detail_url = f'/api/admin/{self.tenant.internal_code}/orders/{self.group.pk}/'
        self.url = self.detail_url + 'restore-expired/'

    def as_actor(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def lesson_for(self, group, *, coach=None, template=None, shared=None, people=1, day=None):
        template = template or self.template
        reservation = Reservation.objects.create(
            group=group, status='auto_assigned', course_type=self.kind, course_template=template,
            resort=self.resort, number_of_people=people, max_ability_level='no_exp', preferred_coach=coach,
            shared_course_class=shared, course_fee=1000,
        )
        lesson = Booking.objects.create(
            reservation=reservation, date=day or self.day, start_time=time(9), end_time=time(11),
            course_template=template, is_scheduled=bool(coach),
        )
        return reservation, lesson

    def expire(self, count=1):
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (1, count))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')

    def mark_paid(self):
        response = self.api.patch(self.detail_url, {'payment_status': 'paid'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def preview(self):
        response = self.api.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def restore(self, plan, **extra):
        return self.api.post(self.url, {'quote_token': plan['quote_token'], **extra}, format='json')

    def payment_snapshot(self):
        return list(self.group.payments.live().values())

    def audit_entries(self):
        return LogEntry.objects.filter(object_id=str(self.group.pk), change_message__startswith=AUDIT_PREFIX)

class ExpiredOrderRecoveryTests(RecoveryFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_fixtures()

    def test_restore_without_the_designated_coach_releases_a_supplemented_designation(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(
            is_preferred_coach=True, course_fee=600, coach_fee=400, total_fee=1000, payment_amount=1000)
        Booking.objects.filter(pk=self.booking.pk).update(
            fee_snapshot={'course': 600, 'coach': 400, 'coach_fee_known': True, 'supplement_shift': 400})
        self.expire()
        self.mark_paid()
        Coach.objects.filter(pk=self.coach.pk).update(availability_status='unavailable')
        plan = self.preview()
        self.assertFalse(plan['courses'][0]['coach_retained'])
        response = self.restore(plan, legacy_verified=True)
        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.is_preferred_coach, self.reservation.course_fee,
                          self.reservation.coach_fee, self.reservation.payment_amount), (False, 1000, 0, 1000))
        self.assertEqual(self.booking.fee_snapshot,
                         {'course': 1000, 'coach': 0, 'coach_fee_known': True, 'deferred_coach_fee': 400})

    def test_restore_preserves_payment_and_reinstates_private_capacity_and_original_coach(self):
        self.expire()
        self.assertEqual(occupied_count(booking_slot(self.booking)), 0)
        self.assertFalse(coach_occupancy_bookings([self.coach.pk]).exists())
        self.mark_paid()
        paid = self.payment_snapshot()
        self.assertEqual(paid[0]['DataJSON']['settlement']['amount'], self.reservation.payment_amount)
        plan = self.preview()
        self.assertTrue(plan['courses'][0]['coach_retained'])
        self.assertEqual(plan['capacity'][0]['added'], 1)
        with patch('booking.operations.schedule_group_notifications') as notify:
            response = self.restore(plan)
        self.assertEqual(response.status_code, 200, response.data)
        notify.assert_not_called()
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.status, self.reservation.preferred_coach_id), ('auto_assigned', self.coach.pk))
        self.assertEqual(occupied_count(booking_slot(self.booking)), 1)
        self.assertTrue(coach_occupancy_bookings([self.coach.pk]).filter(pk=self.booking.pk).exists())
        self.assertEqual(self.payment_snapshot(), paid)
        self.assertEqual(self.api.get(self.detail_url).data['data']['total_fee'], self.reservation.payment_amount)
        audit = self.audit_entries().get()
        self.assertEqual(audit.user_id, self.admin.pk)
        self.assertIn('"coach_retained": true', audit.change_message)
        again = self.restore(plan)
        self.assertEqual(again.status_code, 200, again.data)
        self.assertTrue(again.data['data']['already_restored'])
        self.assertEqual(again.data['data']['audit_id'], audit.pk)
        self.assertEqual(self.audit_entries().count(), 1)
        Payment.objects.filter(pk=self.payment.pk).update(status='refunded')
        refunded = self.restore(plan)
        self.assertEqual(refunded.status_code, 409, refunded.data)
        self.assertIn('退款', str(refunded.data))
        self.assertEqual(self.audit_entries().count(), 1)

    def test_paid_hint_requires_separate_confirmation_and_normal_orders_have_no_hint(self):
        normal = self.mark_paid()
        self.assertNotIn('restore_expired_courses', normal.data)
        Payment.objects.filter(pk=self.payment.pk).update(
            status='unpaid', DataJSON={'qa_receipt_reference': 'synthetic'},
        )
        self.expire()
        unpaid_plan = self.preview()
        self.assertEqual(self.restore(unpaid_plan).status_code, 409)
        response = self.mark_paid()
        self.assertTrue(response.data['restore_expired_courses'])
        self.assertEqual(self.api.get(self.detail_url).data['data']['expired_course_recovery']['can_restore'], True)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')
        self.assertFalse(self.audit_entries().exists())
        self.assertEqual(self.restore(unpaid_plan).status_code, 409)

    def test_confirming_an_expired_order_after_payment_was_reopened_still_shows_hint(self):
        self.expire()
        reopened = self.api.patch(self.detail_url, {'payment_status': 'pending'}, format='json')
        self.assertEqual(reopened.status_code, 200, reopened.data)
        self.assertEqual(self.preview()['payment_status'], 'pending')
        self.assertTrue(self.mark_paid().data['restore_expired_courses'])
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')

    def test_coach_conflict_after_preview_requires_new_preview_and_keeps_other_order(self):
        # A second qualified coach keeps the slot bookable, so the stale coach choice is what conflicts.
        spare = Coach.objects.create(client=self.tenant, name='備用教練', languages=['zh'])
        CoachResort.objects.create(coach=spare, resort=self.resort)
        CoachCourseLevel.objects.create(coach=spare, course_type=self.kind, ability_levels=['level6'], price_level='Lv1')
        second = Booking.objects.create(
            reservation=self.reservation, date=self.day + timedelta(days=1), start_time=time(9), end_time=time(11),
            course_template=self.template, is_scheduled=True,
        )
        self.expire()
        self.mark_paid()
        stale = self.preview()
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        _, other = self.lesson_for(other_group, coach=self.coach)
        response = self.restore(stale)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('重新預覽', str(response.data))
        plan = self.preview()
        self.assertFalse(plan['courses'][0]['coach_retained'])
        self.assertIn('schedule_conflict', plan['courses'][0]['reason_codes'])
        response = self.restore(plan)
        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(self.reservation.status, 'manual_assignment_needed')
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(second.is_scheduled)
        self.assertEqual(list(coach_occupancy_bookings([self.coach.pk]).values_list('pk', flat=True)), [other.pk])
        self.assertFalse(ReminderJob._event_is_applicable(self.group, 'pre_course'))
        Reservation.objects.filter(pk=self.reservation.pk).update(
            preferred_coach=self.coach, status='manually_assigned',
        )
        self.assertTrue(ReminderJob._event_is_applicable(self.group, 'pre_course'))

    def test_private_preview_reports_coach_pool_not_the_template_party_limit(self):
        self.expire()
        self.mark_paid()
        self.template.max_capacity = 1
        self.template.save(update_fields=['max_capacity'])
        row = self.preview()['capacity'][0]
        self.assertEqual(row['kind'], 'private')
        self.assertEqual(row['limit'], 1)  # qualified coaches at the resort, not max_capacity
        self.assertEqual((row['occupied'], row['added']), (0, 1))

    def test_live_staff_hold_prevents_overbooking_at_confirmation(self):
        self.expire()
        self.mark_paid()
        plan = self.preview()
        deadline = timezone.now() + timedelta(hours=1)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=self.admin, expires_at=deadline,
        )
        StaffLinkCapacityHold.objects.create(
            client=self.tenant, staff_link=link, course_template=self.template, resort=self.resort,
            date=self.day, start_time=time(9), end_time=time(11), expires_at=deadline,
        )
        denied = self.restore(plan)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('沒有足夠可用教練', str(denied.data))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')
        self.assertFalse(self.audit_entries().exists())

    def test_future_private_recovery_requires_checkout_capacity_rechecks(self):
        self.expire()
        self.mark_paid()
        with patch('booking.order_recovery.booking_capacity_recheck_enabled', return_value=False):
            denied = self.api.get(self.url)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('名額重驗', str(denied.data))

    def test_restore_shared_class_recounts_students_and_keeps_existing_class_coach(self):
        self.template.shared_class_enabled = True
        self.template.save(update_fields=['shared_class_enabled'])
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus, resort=self.resort, template=self.template, date=self.day,
            start_time=time(9), end_time=time(11), status='ready', minimum_students=2, max_capacity=2,
        )
        self.reservation.shared_course_class = shared
        self.reservation.save(update_fields=['shared_course_class'])
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        _, other = self.lesson_for(other_group, coach=self.coach, shared=shared)
        Payment.objects.create(reservation_group=other_group, status='paid')
        self.expire()
        shared.refresh_from_db()
        self.assertEqual((shared.status, shared.registered_students), ('collecting', 1))
        self.mark_paid()
        plan = self.preview()
        self.assertEqual(plan['capacity'][0]['after_status'], 'ready')
        self.assertTrue(plan['courses'][0]['coach_retained'])
        temporary_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        temporary, _ = self.lesson_for(temporary_group, shared=shared)
        denied = self.restore(plan)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('團體班名額不足', str(denied.data))
        temporary.delete()
        restored = self.restore(self.preview())
        self.assertEqual(restored.status_code, 200, restored.data)
        shared.refresh_from_db()
        self.assertEqual((shared.status, shared.registered_students), ('ready', 2))
        self.assertEqual(set(coach_occupancy_bookings([self.coach.pk]).values_list('pk', flat=True)), {other.pk, self.booking.pk})

    def loyalty_order(self):
        account = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.owner, reward_balance=50)
        order = OrderLoyalty.objects.create(
            group=self.group, account=account, policy_revision=1, rewards_spent=50,
            rules={**DEFAULT_RULES, 'enabled': True},
        )
        add_entry(order, account, 'redemption', rewards=-50)
        return account, order

    def test_offsets_expiry_rewards_on_the_original_ledger(self):
        account, order = self.loyalty_order()
        self.expire()
        self.mark_paid()
        plan = self.preview()
        self.assertEqual(plan['redemption'], {'points_delta': 0, 'rewards_delta': -50})
        response = self.restore(plan)
        self.assertEqual(response.status_code, 200, response.data)
        account.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((account.reward_balance, order.rewards_restored), (0, 0))
        entry = order.entries.get(kind='recover_redemption')
        self.assertEqual(entry.rewards_delta, -50)
        audit = json.loads(self.audit_entries().get().change_message[len(AUDIT_PREFIX):])
        self.assertEqual(audit['loyalty']['entry_ids'], [entry.pk])
        self.assertEqual(audit['loyalty']['before']['rewards_restored'], 50)
        self.assertEqual(audit['loyalty']['after']['rewards_restored'], 0)

    def test_loyalty_failure_rolls_back_courses_and_never_writes_reversal(self):
        account, order = self.loyalty_order()
        self.expire()
        self.mark_paid()
        plan = self.preview()
        paid = self.payment_snapshot()
        # Simulate the member spending the returned rewards on another order after the preview.
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner)
        other_order = OrderLoyalty.objects.create(group=other, account=account, policy_revision=1, rules=DEFAULT_RULES)
        account.refresh_from_db()
        add_entry(other_order, account, 'redemption', rewards=-50)
        denied = self.restore(plan)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('紅利不足', str(denied.data))
        self.reservation.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((self.reservation.status, order.rewards_restored), ('cancelled', 50))
        self.assertFalse(order.entries.filter(kind='recover_redemption').exists())
        self.assertFalse(self.audit_entries().exists())
        self.assertEqual(self.payment_snapshot(), paid)

    def test_audit_write_failure_rolls_back_new_capacity_and_ledger_rows(self):
        account, order = self.loyalty_order()
        self.expire()
        self.mark_paid()
        plan = self.preview()
        with patch('booking.order_recovery.LogEntry.objects.create', side_effect=RuntimeError('QA audit write failed')):
            with self.assertRaisesMessage(RuntimeError, 'QA audit write failed'):
                self.restore(plan)
        self.reservation.refresh_from_db()
        account.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')
        self.assertEqual((account.reward_balance, order.rewards_restored), (50, 50))
        self.assertFalse(order.entries.filter(kind='recover_redemption').exists())
        self.assertEqual(occupied_count(booking_slot(self.booking)), 0)

    def test_refunded_orders_are_blocked_even_with_expiry_proof(self):
        self.expire()
        self.mark_paid()
        plan = self.preview()
        CancellationRequest.objects.create(group=self.group, status='refunded', reason='other', refund_amount=1000)
        for response in (self.api.get(self.url), self.restore(plan)):
            self.assertEqual(response.status_code, 409, response.data)
            self.assertIn('退款', str(response.data))

    def test_manual_unpaid_cancellation_does_not_offer_recovery(self):
        cancel_unpaid_order(self.group, reason='other', reason_note='QA manual cancellation', user=self.admin)
        self.assertNotIn('expired_course_recovery', self.api.get(self.detail_url).data['data'])
        self.assertEqual(self.api.get(self.url).status_code, 409)

    def test_legacy_paid_order_needs_evidence_and_warns_for_past_lessons(self):
        Booking.objects.filter(pk=self.booking.pk).update(date=self.day - timedelta(days=10))
        self.expire()
        # Historical task did not write the recovery key.
        self.payment.refresh_from_db()
        payload = self.payment.DataJSON.copy()
        payload.pop(EXPIRY_KEY)
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON=payload)
        self.mark_paid()
        # Simulate an existing historical zero receipt. Restoring courses must keep it intact.
        self.payment.refresh_from_db()
        data = self.payment.DataJSON
        data['settlement'].update(amount=0, base_amount=0)
        self.payment.DataJSON = data
        self.payment.save(update_fields=['DataJSON'])
        snapshot = self.payment_snapshot()
        plan = self.preview()
        self.assertTrue(plan['legacy'])
        self.assertTrue(plan['courses'][0]['lessons'][0]['started'])
        self.assertIsNone(plan['receipt_base'])
        self.assertEqual(self.restore(plan).status_code, 409)
        response = self.restore(plan, legacy_verified=True)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.payment_snapshot(), snapshot)
        self.assertIn('"legacy_verified": true', self.audit_entries().get().change_message)

    def test_staff_and_coaches_cannot_preview_or_confirm(self):
        self.expire()
        self.mark_paid()
        plan = self.preview()
        for role in ('campus_manager', 'assistant', 'coach'):
            with self.subTest(role=role):
                user = User.objects.create_user(f'recovery-{role}')
                membership = TenantStaffMembership.objects.create(
                    client=self.tenant, user=user, role=role, is_manager=role != 'coach',
                    is_coach=role == 'coach', admin_permissions=['order_view', 'order_edit', 'order_payments'],
                )
                membership.campuses.add(self.campus)
                api = self.as_actor(user)
                self.assertEqual(api.get(self.url).status_code, 403)
                self.assertEqual(api.post(self.url, {'quote_token': plan['quote_token']}, format='json').status_code, 403)

    def test_reported_and_reconciled_transfers_stay_out_of_expiry(self):
        for state in ('pending', 'paid', 'unpaid'):
            with self.subTest(payment_status=state):
                Payment.objects.filter(pk=self.payment.pk).update(status=state, bank_account='12345')
                self.assertEqual(auto_cancel_unpaid_reservations(), 'Expired 0 unpaid payments and cancelled 0 reservations')
                self.reservation.refresh_from_db()
                self.payment.refresh_from_db()
                self.assertEqual(self.reservation.status, 'auto_assigned')
                self.assertNotIn(EXPIRY_KEY, self.payment.DataJSON)


class ConcurrentRecoveryTests(RecoveryFixtures, TransactionTestCase):
    def setUp(self):
        self.create_fixtures()
        super().setUp()

    @skipUnlessDBFeature('has_select_for_update')
    def test_only_one_of_two_concurrent_confirmations_can_take_the_last_slot(self):
        self.template.max_capacity = 1
        self.template.save(update_fields=['max_capacity'])
        self.expire()
        self.mark_paid()
        first = self.preview()

        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner)
        self.lesson_for(other_group, coach=self.coach)
        other_payment = Payment.objects.create(
            reservation_group=other_group, status='unpaid', expires_at=timezone.now() - timedelta(days=1),
        )
        self.assertEqual(expire_unpaid_payment(other_payment.pk), (1, 1))
        other_detail = f'/api/admin/{self.tenant.internal_code}/orders/{other_group.pk}/'
        self.assertEqual(self.api.patch(other_detail, {'payment_status': 'paid'}, format='json').status_code, 200)
        other_url = other_detail + 'restore-expired/'
        second = self.api.get(other_url).data['data']
        barrier = Barrier(2)

        def confirm(url, token):
            close_old_connections()
            try:
                api = self.as_actor(self.admin)
                barrier.wait(timeout=10)
                return api.post(url, {'quote_token': token}, format='json').status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            a = workers.submit(confirm, self.url, first['quote_token'])
            b = workers.submit(confirm, other_url, second['quote_token'])
            self.assertEqual(sorted((a.result(timeout=20), b.result(timeout=20))), [200, 409])
        self.assertEqual(occupied_count(booking_slot(self.booking)), 1)
        self.assertEqual(coach_occupancy_bookings([self.coach.pk]).count(), 1)
