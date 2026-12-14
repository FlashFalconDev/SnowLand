"""支援教練訂單：自家教練額滿、支援教練有空時可下單，但客服指派教練前不能付款（後端擋）。"""
from copy import deepcopy
from datetime import timedelta

from django.core import mail
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client, SiteContent
from Coach.models import Coach
from . import tests_capacity_recheck as capacity_fixtures
from .api_views import SUPPORT_CONFIRMATION_CODE, get_group_payment_hold
from .models import Payment, Reservation, ReservationGroup
from .tasks import auto_cancel_unpaid_reservations, expire_unpaid_payment
from .tests_support_coach import SupportCoachCapacityTests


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
    support = SupportCoachCapacityTests.support
    fill_own_coaches = SupportCoachCapacityTests.fill_own_coaches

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
        # 後台產生付款連結／刷卡也被擋。
        admin = self.admin_client()
        link = admin.get(f'/api/admin/snowland/orders/{group.pk}/payment-link/')
        self.assertEqual(link.status_code, 400, link.data)
        card = admin.get(f'/api/admin/snowland/orders/{group.pk}/card-payment/')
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
