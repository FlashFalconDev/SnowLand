"""支援教練訂單：自家教練額滿、支援教練有空時可下單，但客服指派教練前不能付款（後端擋）。"""
import os
from copy import deepcopy
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client, SiteContent
from Coach.models import Coach
from . import tests_capacity_recheck as capacity_fixtures
from .api_views import SUPPORT_CONFIRMATION_CODE, cart_item_needs_support, get_group_payment_hold, group_awaiting_support_confirmation
from .email_dispatch import NOT_BEFORE_ENV
from .models import NotificationTemplate, Payment, Reservation, ReservationGroup
from .tasks import auto_cancel_unpaid_reservations, expire_unpaid_payment
from . import tests_support_coach


class SupportPaymentHoldTests(TestCase):
    no_default_coach = True
    setUp = capacity_fixtures.CapacityRecheckTests.setUp
    set_limit = capacity_fixtures.CapacityRecheckTests.set_limit
    create_booking = capacity_fixtures.CapacityRecheckTests.create_booking
    add_lesson = capacity_fixtures.CapacityRecheckTests.add_lesson
    coach = capacity_fixtures.CapacityRecheckTests.coach
    counts = capacity_fixtures.CapacityRecheckTests.counts
    payment_info = capacity_fixtures.CapacityRecheckTests.payment_info
    process_payment = capacity_fixtures.CapacityRecheckTests.process_payment
    make_admin_client = capacity_fixtures.CapacityRecheckTests.admin_client
    dates = capacity_fixtures.CapacityRecheckTests.dates
    sessions = capacity_fixtures.CapacityRecheckTests.sessions
    support = tests_support_coach.SupportCoachCapacityTests.support
    fill_own_coaches = tests_support_coach.SupportCoachCapacityTests.fill_own_coaches

    def admin_client(self):
        if getattr(self, '_admin', None) is None:
            self._admin = self.make_admin_client()
        return self._admin

    def checkout(self):
        return self.api.post(self.submit_url, self.payload, format='json')

    def support_order(self):
        """自家教練被別人的單占滿、支援教練有空時，客人下單。"""
        self.fill_own_coaches()
        support = self.support()
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        group = ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])
        return support, group, response

    def assign(self, coach_id, group):
        reservation = group.reservations.get()
        return self.admin_client().put(f'/api/admin/snowland/orders/{group.pk}/', {
            'action': 'save', 'reservation_updates': [{'reservation_id': reservation.pk, 'coach_id': coach_id}],
        }, format='json')

    # ---- 下單 ----

    def test_order_is_accepted_but_not_payable_when_only_a_support_coach_is_free(self):
        support, group, response = self.support_order()
        self.assertTrue(response.data['support_confirmation_needed'])
        self.assertFalse(response.data['requires_payment'])
        self.assertNotIn('payment_url', response.data)
        self.assertIn('客服確認', response.data['msg'])
        self.assertNotIn('LINE', response.data['msg'])
        reservation = group.reservations.get()
        self.assertTrue(reservation.requires_support_confirmation)
        self.assertEqual(reservation.status, 'manual_assignment_needed')
        self.assertIsNone(reservation.preferred_coach_id)
        payment = group.payments.get()
        self.assertEqual(payment.status, 'unpaid')
        self.assertIsNone(payment.expires_at)
        self.assertEqual(get_group_payment_hold(group)[1], SUPPORT_CONFIRMATION_CODE)

    def test_message_names_line_only_when_the_tenant_published_a_line_link(self):
        self.fill_own_coaches()
        self.support()
        SiteContent.objects.create(
            client=self.client_record, location_key='site.footer', content_type='setting', status='active', title='頁尾',
            metadata={'social_links': {'line': 'https://line.me/R/ti/p/@qa'}},
        )
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('LINE 客服', response.data['msg'])
        group = ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])
        self.assertIn('LINE 客服', self.payment_info(group).data['error'])

    def test_own_coach_free_keeps_the_normal_payment_flow(self):
        self.set_limit(2)
        self.create_booking()
        self.support()
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['requires_payment'])
        self.assertNotIn('support_confirmation_needed', response.data)
        reservation = Reservation.objects.get(group_id=response.data['reservation_group_ids'][0])
        self.assertFalse(reservation.requires_support_confirmation)
        group = reservation.group
        self.assertEqual(get_group_payment_hold(group), (None, None))
        self.assertIsNotNone(group.payments.get().expires_at)

    def test_still_rejected_when_nobody_is_free(self):
        self.fill_own_coaches()  # 沒有支援教練
        before = self.counts()
        response = self.checkout()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'slot_full')
        self.assertEqual(self.counts(), before)

    def test_still_rejected_when_the_support_coach_is_taken(self):
        self.fill_own_coaches()
        support = self.support()
        taken = self.create_booking(is_scheduled=True)
        Reservation.objects.filter(pk=taken.reservation_id).update(preferred_coach=support, status='manually_assigned')
        before = self.counts()
        response = self.checkout()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.counts(), before)

    def test_second_customer_cannot_take_the_same_support_coach(self):
        self.support_order()
        before = self.counts()
        response = self.checkout()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.counts(), before)

    def test_other_conflicts_are_not_downgraded_to_support_confirmation(self):
        """已開始／停售等非「額滿」衝突，即使有支援教練也照擋。"""
        self.fill_own_coaches()
        self.support()
        body = deepcopy(self.payload)
        body['cart'][0]['courses'][0]['date'] = (timezone.localdate() - timedelta(days=1)).isoformat()
        before = self.counts()
        response = self.api.post(self.submit_url, body, format='json')
        self.assertNotEqual(response.status_code, 200, response.data)
        self.assertEqual(self.counts(), before)

    def test_frontend_flag_is_not_trusted(self):
        """客人自己送旗標沒有用：自家教練有空時照常付款；額滿且沒支援教練時照樣被擋。"""
        self.set_limit(2)
        body = {**self.payload, 'support_confirmation_needed': True, 'requires_support_confirmation': True}
        response = self.api.post(self.submit_url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(Reservation.objects.get().requires_support_confirmation)

    # ---- 後端擋付款 ----

    def test_every_payment_entry_rejects_before_assignment(self):
        support, group, _ = self.support_order()
        info = self.payment_info(group)
        self.assertEqual(info.status_code, 400)
        self.assertEqual(info.data['payment_status'], SUPPORT_CONFIRMATION_CODE)
        self.assertFalse(info.data['requires_payment'])
        for method in ('bank_transfer', 'newebpay'):
            with self.subTest(method=method):
                response = self.process_payment(group, method)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data['payment_status'], SUPPORT_CONFIRMATION_CODE)
        group.refresh_from_db()
        self.assertFalse(group.newebpay_form_issued)
        self.assertEqual(group.payments.get().status, 'unpaid')
        # 付款連結 email 也不寄。
        email = self.api.post('/booking/api/payment_gmail/', {
            'group_id': group.pk, 'gmail': self.user.email or 'member@example.test',
        }, format='json')
        self.assertIn(email.status_code, (400, 409), email.content)
        self.assertEqual(len(mail.outbox), 0)
        # 後台付款連結與刷卡資格都以同一個鎖判斷（不帶容量檢查的版本）。
        self.assertEqual(get_group_payment_hold(group)[1], SUPPORT_CONFIRMATION_CODE)
        card = self.admin_client().get(f'/api/admin/snowland/orders/{group.pk}/card-payment/')
        self.assertEqual(card.status_code, 200, card.data)
        self.assertFalse(card.data['data']['can_change'])

    def test_member_order_list_reports_the_hold(self):
        _, group, _ = self.support_order()
        orders = self.api.get('/booking/snowland/api/member-center/').data['orders']
        order = next(row for row in orders if row['id'] == group.pk)
        self.assertEqual(order['payment_hold_status'], SUPPORT_CONFIRMATION_CODE)
        self.assertEqual(order['payment_status'], 'unpaid')

    def test_other_customer_cannot_probe_the_order(self):
        _, group, _ = self.support_order()
        other = APIClient()
        other.force_authenticate(self.create_other_member())
        self.assertEqual(other.get('/booking/snowland/api/payment-info/', {'reservation_group': group.pk}).status_code, 404)

    def create_other_member(self):
        from django.contrib.auth import get_user_model
        return get_user_model().objects.create_user('someone-else')

    def test_other_tenant_staff_cannot_assign_the_order(self):
        from Control.models import TenantStaffMembership
        from django.contrib.auth import get_user_model
        _, group, _ = self.support_order()
        foreign = Client.objects.create(name='Other', internal_code='other')
        user = get_user_model().objects.create_user('foreign-admin')
        TenantStaffMembership.objects.create(client=foreign, user=user, is_manager=True, role='hq_admin', all_campuses=True)
        api = APIClient()
        api.force_authenticate(user)
        reservation = group.reservations.get()
        response = api.put(f'/api/admin/other/orders/{group.pk}/', {
            'action': 'save', 'reservation_updates': [{'reservation_id': reservation.pk, 'coach_id': 1}],
        }, format='json')
        self.assertIn(response.status_code, (403, 404))
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, 'manual_assignment_needed')

    # ---- 指派後 ----

    def test_assigning_the_support_coach_opens_payment_and_starts_the_deadline(self):
        support, group, _ = self.support_order()
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        reservation = group.reservations.get()
        self.assertEqual(reservation.status, 'manually_assigned')
        self.assertEqual(get_group_payment_hold(group, check_capacity=True), (None, None))
        payment = group.payments.get()
        self.assertGreater(payment.expires_at, timezone.now())
        info = self.payment_info(group)
        self.assertEqual(info.status_code, 200, info.data)
        self.assertEqual(self.process_payment(group, 'bank_transfer').status_code, 200)

    def test_unassigning_locks_payment_again(self):
        support, group, _ = self.support_order()
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        self.assertEqual(self.assign(None, group).status_code, 200)
        self.assertEqual(get_group_payment_hold(group)[1], SUPPORT_CONFIRMATION_CODE)
        self.assertEqual(self.payment_info(group).status_code, 400)

    def test_passive_support_coach_still_waits_for_the_coach_before_payment(self):
        support, group, _ = self.support_order()
        Coach.objects.filter(pk=support.pk).update(availability_status='passive')
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        self.assertEqual(get_group_payment_hold(group)[1], 'pending_coach_approval')

    def test_payment_after_money_arrived_is_never_blocked_by_a_later_unassignment(self):
        support, group, _ = self.support_order()
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        Payment.objects.filter(reservation_group=group).update(status='paid')
        Reservation.objects.filter(group=group).update(status='manual_assignment_needed')
        self.assertEqual(get_group_payment_hold(group), (None, None))

    # ---- 逾期自動取消 ----

    def test_waiting_for_confirmation_is_never_auto_cancelled(self):
        support, group, _ = self.support_order()
        Payment.objects.filter(reservation_group=group).update(created_at=timezone.now() - timedelta(days=30))
        auto_cancel_unpaid_reservations()
        payment = group.payments.get()
        self.assertEqual(payment.status, 'unpaid')
        self.assertEqual(group.reservations.get().status, 'manual_assignment_needed')
        # 就算期限被寫成過去，等客服期間也不取消。
        Payment.objects.filter(pk=payment.pk).update(expires_at=timezone.now() - timedelta(days=1))
        self.assertEqual(expire_unpaid_payment(payment.pk), (0, 0))
        self.assertEqual(group.reservations.get().status, 'manual_assignment_needed')

    def test_deadline_starts_when_staff_confirm_and_then_expires_normally(self):
        support, group, _ = self.support_order()
        Payment.objects.filter(reservation_group=group).update(created_at=timezone.now() - timedelta(days=30))
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        payment = group.payments.get()
        self.assertGreater(payment.expires_at, timezone.now() + timedelta(days=1))
        self.assertEqual(expire_unpaid_payment(payment.pk), (0, 0))
        Payment.objects.filter(pk=payment.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(expire_unpaid_payment(payment.pk), (1, 1))

    # ---- 沒開自動排課的雪場：既有行為不變 ----

    def test_unflagged_created_order_without_auto_scheduling_stays_payable(self):
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['requires_payment'])
        reservation = Reservation.objects.get()
        self.assertEqual(reservation.status, 'created')
        self.assertFalse(reservation.requires_support_confirmation)
        self.assertEqual(get_group_payment_hold(reservation.group), (None, None))

    # ---- 第 1 輪審查修正 ----

    def test_non_zero_padded_date_is_still_flagged(self):
        """日期 2026-1-5 與 2026-01-05 是同一天：不能因格式不同繞過標記與付款鎖。"""
        self.fill_own_coaches()
        self.support()
        day = self.day
        body = deepcopy(self.payload)
        body['cart'][0]['courses'][0]['date'] = f'{day.year}-{day.month}-{day.day}'
        response = self.api.post(self.submit_url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        reservation = Reservation.objects.get(group_id=response.data['reservation_group_ids'][0])
        self.assertTrue(reservation.requires_support_confirmation)
        self.assertEqual(reservation.status, 'manual_assignment_needed')
        self.assertEqual(get_group_payment_hold(reservation.group)[1], SUPPORT_CONFIRMATION_CODE)

    def test_cart_item_needs_support_normalizes_the_date_and_matches_the_resort(self):
        item = {'resort': 'A', 'courses': [{
            'courseTemplateId': 7, 'date': '2026-1-5', 'timeSlotStart': '09:00', 'timeSlotEnd': '13:00',
        }]}
        slots = {(7, 11, '2026-01-05', '09:00', '13:00')}
        self.assertTrue(cart_item_needs_support(item, slots, {'A': 11}))
        self.assertFalse(cart_item_needs_support(item, slots, {'A': 12}), '同模板同時段但不同雪場不算')
        self.assertFalse(cart_item_needs_support({**item, 'resort': 'B'}, slots, {'A': 11}))

    def test_full_slot_with_forged_flag_and_no_support_coach_is_still_rejected(self):
        self.fill_own_coaches()
        before = self.counts()
        body = {**self.payload, 'support_confirmation_needed': True, 'requires_support_confirmation': True}
        response = self.api.post(self.submit_url, body, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.counts(), before)

    # ---- 鎖的判斷 ----

    def test_lock_holds_while_unassigned_even_if_status_was_changed_elsewhere(self):
        _, group, _ = self.support_order()
        Reservation.objects.filter(group=group).update(status='form_filled')  # 舊流程改了狀態，但還沒指派教練
        self.assertTrue(group_awaiting_support_confirmation(group))
        self.assertEqual(get_group_payment_hold(group)[1], SUPPORT_CONFIRMATION_CODE)

    def test_lock_releases_after_assignment_and_ignores_cancelled(self):
        support, group, _ = self.support_order()
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        self.assertFalse(group_awaiting_support_confirmation(group))
        Reservation.objects.filter(group=group).update(preferred_coach=None, status='cancelled')
        self.assertFalse(group_awaiting_support_confirmation(group))
        Reservation.objects.filter(group=group).update(status='deleted')
        self.assertFalse(group_awaiting_support_confirmation(group))

    # ---- 其他付款入口與通知 ----

    def test_admin_payment_entries_and_legacy_payment_reject_before_assignment(self):
        _, group, _ = self.support_order()
        admin = self.admin_client()
        link = admin.get(f'/api/admin/snowland/orders/{group.pk}/payment-link/')
        self.assertIn(link.status_code, (400, 409), link.content)
        card = admin.put(f'/api/admin/snowland/orders/{group.pk}/card-payment/', {}, format='json')
        self.assertIn(card.status_code, (400, 409), card.content)
        legacy = self.api.post('/booking/api/process_payment/', {
            'reservation_group_id': group.pk, 'payment_type': 'bank_transfer', 'sender_account': '12345',
        }, format='json')
        self.assertIn(legacy.status_code, (400, 401, 403, 404, 409), legacy.content)
        self.assertEqual(group.payments.get().status, 'unpaid')

    def test_order_created_notification_waits_for_the_assignment(self):
        from unittest import mock
        with mock.patch('booking.operations.schedule_group_notifications') as schedule:
            support, group, _ = self.support_order()
            created = [call for call in schedule.call_args_list if call.args[1:2] == ('order_created',)]
            self.assertEqual(created, [], '下單時不寄訂單成立通知')
            self.assertEqual(self.assign(support.pk, group).status_code, 200)
            created = [call for call in schedule.call_args_list if call.args[1:2] == ('order_created',)]
            self.assertEqual(len(created), 1, '指派後才寄')

    def legacy_mail_checkout(self):
        support, group, _ = self.support_order()
        NotificationTemplate.objects.create(
            client=group.client, name='QA order created', event='order_created', channel='email',
            subject='QA order created', body='{customer_name}|{payment_url}', days_before=0,
        )
        return support, group

    def mark_legacy_checkout(self, group):
        # Old nodes kept the same audit snapshots but did not mark the order for tracking.
        ReservationGroup.objects.filter(pk=group.pk).update(arrangement_tracked=False)

    def coach_acceptance(self, support, group):
        coach_user = User.objects.create_user('cutover-support-coach')
        profile = coach_user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        Coach.objects.filter(pk=support.pk).update(availability_status='passive', user=coach_user)
        api = APIClient()
        api.force_authenticate(coach_user)
        return api, f'/api/admin/snowland/coach/confirm/{group.reservations.get().pk}/'

    def assert_waiting_before_first_arrangement(self, group):
        self.assertIsNone(group.payments.get().expires_at)
        self.assertFalse(group.notification_deliveries.filter(template__event='order_created').exists())

    def assert_first_arrangement_sends_once(self, group):
        group.refresh_from_db()
        deadline = group.payments.get().expires_at
        self.assertIsNotNone(deadline)
        with patch.dict(os.environ, {NOT_BEFORE_ENV: (timezone.now() - timedelta(hours=1)).isoformat()}):
            for _ in range(2):
                call_command('send_due_notification_emails', stdout=StringIO())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [group.booking_contact['email']])
        delivery = group.notification_deliveries.exclude(payload__has_key='in_app_mirror_of').get(
            template__event='order_created', template__channel='email',
        )
        self.assertEqual(delivery.status, 'sent')
        self.assertIn('first_arranged_at_us', delivery.payload)
        self.assertEqual(group.payments.get().expires_at, deadline)

    def test_legacy_support_order_assigned_after_cutover_sends_when_coach_accepts(self):
        support, group = self.legacy_mail_checkout()
        self.mark_legacy_checkout(group)
        coach, url = self.coach_acceptance(support, group)
        response = self.assign(support.pk, group)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(group.reservations.get().status, 'pending_coach_confirmation')
        self.assert_waiting_before_first_arrangement(group)
        response = coach.post(url, {'action': 'accept'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_first_arrangement_sends_once(group)

    def test_legacy_support_order_already_waiting_for_coach_acceptance_sends(self):
        support, group = self.legacy_mail_checkout()
        coach, url = self.coach_acceptance(support, group)
        response = self.assign(support.pk, group)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(group.reservations.get().status, 'pending_coach_confirmation')
        self.mark_legacy_checkout(group)
        self.assert_waiting_before_first_arrangement(group)
        response = coach.post(url, {'action': 'accept'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_first_arrangement_sends_once(group)

    def test_legacy_support_order_sends_when_coach_rejects_and_replacement_is_assigned(self):
        support, group = self.legacy_mail_checkout()
        self.mark_legacy_checkout(group)
        coach, url = self.coach_acceptance(support, group)
        response = self.assign(support.pk, group)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_waiting_before_first_arrangement(group)
        response = coach.post(url, {'action': 'reject'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        reassigned = group.reservations.get()
        self.assertEqual(reassigned.status, 'auto_assigned')
        self.assertNotEqual(reassigned.preferred_coach_id, support.pk)
        self.assert_first_arrangement_sends_once(group)

    def test_legacy_support_order_edited_before_assignment_still_sends(self):
        support, group = self.legacy_mail_checkout()
        self.mark_legacy_checkout(group)
        bookings = group.reservations.get().bookings.live().order_by('pk')
        response = self.admin_client().put(f'/api/admin/snowland/orders/{group.pk}/', {
            'action': 'save',
            'booking_updates': [{
                'booking_id': booking.pk, 'date': booking.date.isoformat(),
                'start_time': '10:00', 'end_time': f'{10 + booking.end_time.hour - booking.start_time.hour:02d}:00',
            } for booking in bookings],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_waiting_before_first_arrangement(group)
        response = self.assign(support.pk, group)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_first_arrangement_sends_once(group)

    def test_sync_without_a_payment_row_creates_it_and_sends_order_created(self):
        from unittest import mock
        from .operations import sync_group_payment_window
        support, group, _ = self.support_order()
        self.assertEqual(self.assign(support.pk, group).status_code, 200)
        group.payments.all().delete()
        with mock.patch('booking.operations.schedule_group_notifications') as schedule:
            payment = sync_group_payment_window(group)
        self.assertIsNotNone(payment)
        schedule.assert_called_once_with(group, 'order_created')
