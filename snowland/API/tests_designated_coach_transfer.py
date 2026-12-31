from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Resorts.models import Resorts
from booking.capacity import Slot, held_coach_slots
from booking.designated_coach_transfer import CoachTransferPlanner
from booking.email_dispatch import AutomaticEmailSender, EmailOnlySender
from booking.loyalty import DEFAULT_RULES
from booking.models import (
    Booking, CheckoutSubmission, MemberLoyaltyAccount, MemberLoyaltyEntry, MemberLoyaltyPolicy,
    NotificationDelivery, NotificationTemplate,
    OrderRevision, Payment, Reservation, ReservationGroup, StaffBookingLink, StaffLinkCoachHold,
)
from booking.schedule_publication import movable_assignments
from booking.scheduler import manual_assignment_occupancy
from booking.staff_link_holds import create_holds

from .tests_staff_link_capacity_holds import StaffHoldFixture


class TransferFixture(StaffHoldFixture):
    def setUp(self):
        super().setUp()
        self.scheduled_coach = self.pool_coach
        self.replacement = self.add_coach('接手教練')
        self.old_member = get_user_model().objects.create_user('old-member')
        self.next_day = self.day + timedelta(days=1)
        self.original = self.original_reservation(self.scheduled_coach)

    def add_coach(self, name):
        coach = Coach.objects.create(client=self.tenant, name=name, languages=['zh'])
        coach.campuses.add(self.campus)
        CoachResort.objects.create(coach=coach, resort=self.resort)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.kind, ability_levels=['no_exp'])
        return coach

    def original_reservation(self, coach, *, days=None, **fields):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.old_member)
        reservation = Reservation.objects.create(
            group=group, resort=self.resort, course_type=self.kind, course_template=self.template,
            max_ability_level='no_exp', language='zh', status='auto_assigned', preferred_coach=coach,
            assignment_unpublished_until=timezone.now() + timedelta(days=10), course_fee=18100,
            discount_amount=500, **fields,
        )
        for day in days or (self.day, self.next_day):
            Booking.objects.create(
                reservation=reservation, course_template=self.template, date=day, start_time=time(9),
                end_time=time(13), is_scheduled=True, fee_snapshot={'course': 9050},
            )
        return reservation

    def designated_cart(self, coach=None, *days):
        cart = self.cart_for(*(days or (self.day,)))
        cart[0]['coach'] = (coach or self.scheduled_coach).pk
        cart[0].pop('totalPrice', None)
        return cart

    def checkout_body(self, coach=None, *, link=None):
        if link:
            body = self.use_link(link)
        else:
            body = self.load_tab()
            body.pop('staff_link')
            body.pop('staff_link_version')
            body['cart'] = self.designated_cart(coach)
            body['contact']['referralSource'] = '其他'
        body['checkout_request_id'] = str(uuid4())
        body['contact']['email'] = 'synthetic@example.test'
        return body

    def checkout(self, body=None, *, user=None):
        return self.api_for(user or self.member).post(self.checkout_url, body or self.checkout_body(), format='json')

    def roster(self, *, link=None, days=None):
        params = {
            'resort': self.resort.name, 'courseTemplate': self.template.pk, 'campus_id': self.campus.pk,
            'courseDates': ','.join(map(str, days or (self.day,))),
            'timeSlot': self.template.sessions.get().pk, 'abilityLevel': 'no_exp', 'language': 'zh',
        }
        if link:
            params['staff_link'] = str(link.token)
        return self.api_for(self.member).get('/booking/snowland/api/coaches/', params).data['coach_list']


class DesignatedCoachTransferTests(TransferFixture, TestCase):
    def test_picker_and_checkout_move_the_entire_group_with_financial_fields_untouched(self):
        payment = Payment.objects.create(reservation_group=self.original.group, user=self.old_member, status='paid')
        old_payment = Payment.objects.filter(pk=payment.pk).values().get()
        old_reservation = Reservation.objects.filter(pk=self.original.pk).values().get()
        old_bookings = list(self.original.bookings.order_by('pk').values())

        coach = next(row for row in self.roster(days=(self.day, self.next_day)) if row['pk'] == self.scheduled_coach.pk)
        self.assertTrue(coach['requires_checkout_confirmation'])
        self.assertFalse(self.slots(coach_id=self.scheduled_coach.pk).get('is_coach_occupied', False))
        calendar = f'/booking/snowland/api/course-templates/{self.template.pk}/available-dates/'
        dates = self.api_for(self.member).get(calendar, {
            'month': self.day.strftime('%Y-%m'), 'resort': self.resort.name, 'coach_id': self.scheduled_coach.pk,
        }).data
        self.assertIn(str(self.day), dates['available_dates'])

        result = self.checkout()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['requires_payment'])
        new = Reservation.objects.get(group_id=result.data['reservation_group_ids'][0])
        self.assertEqual(new.preferred_coach_id, self.scheduled_coach.pk)
        self.assertTrue(new.is_preferred_coach)
        self.assertTrue(new.bookings.get().is_scheduled)
        self.assertEqual(Payment.objects.filter(pk=payment.pk).values().get(), old_payment)
        self.assertEqual(Reservation.objects.filter(pk=self.original.pk).values().get(),
                         {**old_reservation, 'preferred_coach_id': self.replacement.pk})
        self.assertEqual(list(self.original.bookings.order_by('pk').values()), old_bookings)
        revision = OrderRevision.objects.get(group=self.original.group)
        self.assertEqual(revision.difference_amount, 0)
        self.assertEqual(revision.snapshot['designated_coach_transfers'], [{
            'reservation_id': self.original.pk, 'previous_coach_id': self.scheduled_coach.pk,
            'coach_id': self.replacement.pk,
        }])

    def test_published_locked_customer_selected_or_manual_assignments_still_block(self):
        for changes in (
            {'assignment_unpublished_until': None},
            {'scheduling_locked': True},
            {'is_preferred_coach': True},
            {'status': 'manually_assigned'},
        ):
            with self.subTest(changes=changes):
                values = {'assignment_unpublished_until': self.original.assignment_unpublished_until,
                          'scheduling_locked': False, 'is_preferred_coach': False, 'status': 'auto_assigned'}
                Reservation.objects.filter(pk=self.original.pk).update(**(values | changes))
                self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
                self.assertEqual(self.checkout().status_code, 409)
        self.assertEqual(ReservationGroup.objects.count(), 1)
        self.assertFalse(OrderRevision.objects.exists())

    def test_full_calendar_replacement_publishes_the_transfer_so_it_cannot_be_moved_again(self):
        Coach.objects.filter(pk=self.replacement.pk).update(schedule_visibility='full')
        result = self.checkout()
        self.assertEqual(result.status_code, 200, result.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.replacement.pk)
        self.assertIsNone(self.original.assignment_unpublished_until)
        self.assertFalse(movable_assignments().filter(pk=self.original.pk).exists())

    def test_alternate_must_cover_each_old_day_and_cannot_overlap_another_resort(self):
        leave = CoachLeaveRequest.objects.create(
            coach=self.replacement, start_date=self.next_day, end_date=self.next_day, status='approved',
        )
        self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        self.assertEqual(self.checkout().status_code, 409)
        leave.delete()
        other = self.original_reservation(self.replacement, days=(self.next_day,))
        resort = Resorts.objects.create(client=self.tenant, name='OtherQA', display_name='第二雪場')
        Reservation.objects.filter(pk=other.pk).update(resort=resort)
        self.assertEqual(self.checkout().status_code, 409)
        other.delete()
        self.template.allowed_coaches.add(self.scheduled_coach)
        self.assertEqual(self.checkout().status_code, 409)

    def test_old_day_transfer_cannot_use_the_last_coach_for_an_unnamed_hold_at_another_resort(self):
        resort = Resorts.objects.create(client=self.tenant, name='OtherQA', display_name='第二雪場')
        self.campus.resorts.add(resort)
        self.template.resorts.add(resort)
        CoachResort.objects.create(coach=self.replacement, resort=resort)
        cart = self.cart_for(self.next_day)
        cart[0].update(resort=resort.name, resortName=resort.display_name)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=self.hq,
            expires_at=self.link.expires_at, cart_snapshot=cart,
        )
        create_holds(link, [(Slot(self.template, self.next_day, time(9), time(13)), resort.name)], self.hq)
        self.assertEqual(self.create_link(cart=self.designated_cart(), hold_capacity=True).status_code, 409)
        self.assertEqual(self.checkout().status_code, 409)

        free_coach = self.add_coach('第二位接手教練')
        accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, free_coach.pk)

    def test_hold_reserves_both_coaches_and_releases_on_cancel_or_expiry(self):
        link = self.take_hold(cart=self.designated_cart())
        held = list(held_coach_slots(client_id=self.tenant.pk))
        self.assertCountEqual(held, [
            (self.scheduled_coach.pk, (self.day, time(9), time(13))),
            (self.replacement.pk, (self.day, time(9), time(13))),
            (self.replacement.pk, (self.next_day, time(9), time(13))),
        ])
        manual_busy = manual_assignment_occupancy([self.replacement.pk], [self.next_day], hold_client_id=self.tenant.pk)
        self.assertIn((None, (self.next_day, time(9), time(13))), manual_busy[self.replacement.pk])
        self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        self.assertIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster(link=link)])
        self.assertEqual(self.checkout(self.checkout_body(self.replacement)).status_code, 409)
        self.assertEqual(self.checkout().status_code, 409)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        released = self.api_for(self.hq).post(f'{self.list_url}{link.pk}/release-hold/')
        self.assertEqual(released.status_code, 200, released.data)
        self.assertEqual(list(held_coach_slots(client_id=self.tenant.pk)), [])

        link = self.take_hold(cart=self.designated_cart())
        link.capacity_holds.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(list(held_coach_slots(client_id=self.tenant.pk)), [])
        self.assertEqual(self.checkout(self.checkout_body(link=link)).status_code, 409)

    def test_hold_expiry_stays_inside_publication_and_replacing_a_version_releases_it(self):
        cutoff = timezone.now() + timedelta(hours=4)
        Reservation.objects.filter(pk=self.original.pk).update(assignment_unpublished_until=cutoff)
        link = self.take_hold(cart=self.designated_cart())
        self.assertEqual(link.capacity_holds.get().expires_at, cutoff)
        api = self.api_for(self.hq)
        detail = f'{self.list_url}{link.pk}/'
        original_body = self.checkout_body(link=link)
        extended = api.patch(detail, {'expires_at': (timezone.now() + timedelta(days=3)).isoformat()}, format='json')
        self.assertEqual(extended.status_code, 200, extended.data)
        self.assertEqual(link.capacity_holds.get().expires_at, cutoff)

        edited = api.patch(detail, {
            'snapshot_version': link.snapshot_version, 'cart_snapshot': self.cart_for(self.day),
        }, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(list(held_coach_slots(client_id=self.tenant.pk)), [])
        rejected = self.checkout(original_body)
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertEqual(rejected.data['error'], 'staff_link_updated')

    def test_transfer_and_checkout_rollback_on_scheduler_or_payment_failure(self):
        link = self.take_hold(cart=self.designated_cart())
        body = self.checkout_body(link=link)
        MemberLoyaltyPolicy.objects.create(client=self.tenant, revision=1, rules={**DEFAULT_RULES, 'enabled': True})
        account = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.member, reward_balance=60)
        body.update(reward_points=20, loyalty_revision=1, loyalty_discount=20)
        with patch('booking.scheduler.assign_coachs', return_value=(False, {'error': 'fixture'})):
            response = self.checkout(body)
            self.assertEqual(response.status_code, 409, response.data)
        with patch('booking.operations.schedule_group_notifications', side_effect=RuntimeError('fixture')):
            response = self.checkout(body)
            self.assertEqual(response.status_code, 500, response.data)
        link.refresh_from_db()
        self.original.refresh_from_db()
        self.assertIsNone(link.used_at)
        self.assertIsNone(link.capacity_holds.get().released_at)
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        self.assertEqual(StaffLinkCoachHold.objects.count(), 2)
        self.assertEqual(ReservationGroup.objects.count(), 1)
        account.refresh_from_db()
        self.assertEqual(account.reward_balance, 60)
        for model in (Payment, CheckoutSubmission, MemberLoyaltyEntry, OrderRevision, NotificationDelivery):
            self.assertFalse(model.objects.exists())

    def test_hold_converts_once_and_replay_returns_the_same_order_and_notification(self):
        template = NotificationTemplate.objects.create(
            client=self.tenant, name='成交信', event='order_created', channel='email', body='fixture',
        )
        old_delivery = NotificationDelivery.objects.create(
            template=template, group=self.original.group, recipient='old@example.test',
            scheduled_at=timezone.now() + timedelta(days=1), payload={'marker': 'original'},
        )
        link = self.take_hold(cart=self.designated_cart(self.scheduled_coach, self.day, self.next_day))
        body = self.checkout_body(link=link)
        first = self.checkout(body)
        self.assertEqual(first.status_code, 200, first.data)
        replay = self.checkout(body)
        self.assertEqual(first.data, replay.data)
        changed = self.checkout({**body, 'contact': {**body['contact'], 'name': 'changed'}})
        self.assertEqual(changed.status_code, 409, changed.data)
        self.assertEqual(changed.data['code'], 'checkout_request_changed')
        self.assertEqual(ReservationGroup.objects.count(), 2)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(CheckoutSubmission.objects.count(), 1)
        self.assertEqual(self.original.group.revisions.count(), 1)
        new_id = first.data['reservation_group_ids'][0]
        new_notice = NotificationDelivery.objects.get(group_id=new_id)
        sender = AutomaticEmailSender()
        sender.window_start = timezone.now() - timedelta(minutes=5)
        sender.only_ids = [new_notice.pk]
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=1) as send:
            self.assertEqual(sender.run(timezone.now())[:2], (1, 0))
            self.assertEqual(sender.run(timezone.now())[:2], (0, 0))
            send.assert_called_once()
        old_delivery.refresh_from_db()
        self.assertEqual(old_delivery.payload, {'marker': 'original'})
        self.assertEqual(list(held_coach_slots(client_id=self.tenant.pk)), [])
        self.assertEqual(link.capacity_holds.filter(converted_at__isnull=False).count(), 2)

    def test_claimed_notice_invalidates_a_held_transfer_without_consuming_the_link(self):
        link = self.take_hold(cart=self.designated_cart())
        template = NotificationTemplate.objects.create(
            client=self.tenant, name='付款完成信', event='payment_confirmed', channel='email', body='fixture',
        )
        NotificationDelivery.objects.create(
            template=template, group=self.original.group, recipient='old@example.test',
            scheduled_at=timezone.now(), status='sending',
        )
        self.assertEqual(self.checkout(self.checkout_body(link=link)).status_code, 409)
        link.refresh_from_db()
        self.original.refresh_from_db()
        self.assertIsNone(link.used_at)
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)

    def test_transfer_with_cookie_auth_requires_csrf_and_staff_resolution_sets_a_cookie(self):
        link = self.take_hold(cart=self.designated_cart())
        body = self.checkout_body(link=link)
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(self.member)
        denied = client.post(self.checkout_url, body, format='json')
        self.assertEqual(denied.status_code, 403, denied.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        response = client.get(self.public_url)
        self.assertEqual(response.status_code, 200, response.data)
        success = client.post(
            self.checkout_url, body, format='json', HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value,
        )
        self.assertEqual(success.status_code, 200, success.data)


class DesignatedCoachTransferConcurrencyTests(TransferFixture, TransactionTestCase):
    def compete(self, coaches):
        other_member = get_user_model().objects.create_user('second-member')
        bodies = [self.checkout_body(coach) for coach in coaches]
        ready = Barrier(2)

        def post(args):
            user, body = args
            try:
                ready.wait(timeout=15)
                response = self.checkout(body, user=user)
                return response.status_code, response.data
            finally:
                connections['default'].close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(post, zip((self.member, other_member), bodies)))

    @skipUnlessDBFeature('has_select_for_update')
    def test_two_new_customers_cannot_both_get_a(self):
        results = self.compete((self.scheduled_coach, self.scheduled_coach))
        self.assertEqual(sorted(code for code, _ in results), [200, 409], results)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.replacement.pk)
        self.assertEqual(self.original.group.revisions.count(), 1)

    @skipUnlessDBFeature('has_select_for_update')
    def test_two_original_groups_cannot_both_get_b(self):
        second = self.add_coach('另一位原教練')
        second_original = self.original_reservation(second)
        results = self.compete((self.scheduled_coach, second))
        self.assertEqual(sorted(code for code, _ in results), [200, 409], results)
        self.assertEqual(Reservation.objects.filter(
            pk__in=[self.original.pk, second_original.pk], preferred_coach=self.replacement,
        ).count(), 1)

    @skipUnlessDBFeature('has_select_for_update')
    def test_payment_email_claim_between_planning_and_locking_prevents_transfer(self):
        template = NotificationTemplate.objects.create(
            client=self.tenant, name='付款完成信', event='payment_confirmed', channel='email', body='fixture',
        )
        now = timezone.now()
        notice = NotificationDelivery.objects.create(
            template=template, group=self.original.group, recipient='old@example.test', scheduled_at=now,
        )
        body = self.checkout_body()
        first_plan_ready = Event()
        claimed = Event()
        sender = EmailOnlySender()
        sender.window_start = now - timedelta(minutes=1)
        original_plan = CoachTransferPlanner.plan

        def pause_after_first_plan(planner, *args, **kwargs):
            result = original_plan(planner, *args, **kwargs)
            if result and not first_plan_ready.is_set():
                first_plan_ready.set()
                if not claimed.wait(timeout=15):
                    raise RuntimeError('fixture: email claim did not complete')
            return result

        def checkout_in_thread():
            try:
                return self.checkout(body)
            finally:
                connections['default'].close()

        with patch.object(CoachTransferPlanner, 'plan', pause_after_first_plan):
            with ThreadPoolExecutor(max_workers=1) as pool:
                checkout = pool.submit(checkout_in_thread)
                try:
                    self.assertTrue(first_plan_ready.wait(timeout=15))
                    self.assertIsNotNone(sender._claim_payment(notice.pk, now, False))
                finally:
                    claimed.set()
                result = checkout.result(timeout=20)

        self.assertEqual(result.status_code, 409, result.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        self.assertEqual(ReservationGroup.objects.count(), 1)
