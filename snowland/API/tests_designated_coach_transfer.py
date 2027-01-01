from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from threading import Barrier, Event
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Coursekit.models import CourseSession, CourseTemplate, CourseType
from Resorts.models import ResortFee, Resorts
from booking.assessment import COACH_DRAFT_KEY
from booking.capacity import Slot, held_coach_slots
from booking.designated_coach_transfer import CoachTransferPlanner, ReoptimizationTimedOut, _maximum_matching
from booking.email_dispatch import AutomaticEmailSender, EmailOnlySender
from booking.lesson_coach_fees import POLICY_KEY, SNAPSHOT_KEY
from booking.loyalty import DEFAULT_RULES
from booking.models import (
    Booking, CheckoutSubmission, CourseEvaluation, MemberDetail, MemberLoyaltyAccount, MemberLoyaltyEntry, MemberLoyaltyPolicy,
    NotificationDelivery, NotificationTemplate,
    OrderRevision, Payment, Reservation, ReservationGroup, StaffBookingLink, StaffLinkCoachHold,
)
from booking.schedule_publication import GROUP_DETAILS_DISCLOSED, movable_assignments
from booking.scheduler import manual_assignment_occupancy
from booking.staff_link_holds import create_holds
from booking.tasks import auto_cancel_unpaid_reservations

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
    def test_checkout_transfer_keeps_the_existing_charge_and_pays_the_replacement_once(self):
        from Coach.models import CoachPayRule
        from Coach.payroll import calculate_payroll_statement, discipline_for
        from booking.one_time_charges import seed_allocations, store_allocations

        Payment.objects.create(reservation_group=self.original.group, user=self.old_member, status='paid')
        Reservation.objects.filter(pk=self.original.pk).update(coach_fee=1000)
        self.original.refresh_from_db()
        lessons = list(self.original.bookings.order_by('date'))
        for booking in lessons:
            booking.fee_snapshot = {**booking.fee_snapshot, 'coach': 500}
            booking.save(update_fields=['fee_snapshot'])
        store_allocations(lessons, seed_allocations(self.original, lessons))
        before = [booking.one_time_charge_allocations for booking in lessons]
        for coach in (self.scheduled_coach, self.replacement):
            CoachPayRule.objects.create(coach=coach, discipline=discipline_for(lessons[0]), course_type=self.kind,
                                        hourly_rate=1000, specified_fee=500)

        result = self.checkout()
        self.assertEqual(result.status_code, 200, result.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.replacement.pk)
        self.assertEqual(list(self.original.bookings.order_by('date').values_list('one_time_charge_allocations', flat=True)),
                         before)
        Reservation.objects.filter(pk=self.original.pk).update(status='completed')
        awards = [calculate_payroll_statement(coach=coach, campus=self.campus, period_start=self.day,
                                             period_end=self.next_day).specified_fees
                  for coach in (self.scheduled_coach, self.replacement)]
        self.assertEqual(awards, [0, 500])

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

    def test_transfer_hold_checkout_keeps_the_approved_per_lesson_quote(self):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'Booking'})
        ModuleSetting.objects.update_or_create(client=self.tenant, module=module, defaults={
            'settings': {POLICY_KEY: {'enabled': True}},
        })
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=800)
        hq = self.headquarters('transfer-quote-hq', permissions=[
            'booking_links', 'order_edit', 'order_payments', 'scheduling',
        ])
        cart = self.designated_cart(None, self.day, self.next_day)
        cart[0]['courses'][1]['coachFeeOverride'] = {'mode': 'waive', 'reason': 'QA approved waiver'}
        preview = self.api_for(hq).post(self.list_url + 'preview-new/', {
            'campus': self.campus.pk, 'title': 'QA transfer with quote', 'cart_snapshot': cart,
            'expires_at': self.link.expires_at.isoformat(), 'hold_capacity': True,
        }, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['groups'][0]['new']['coach_fee'], 800)
        link = self.take_hold(user=hq, cart=cart, expected_quote={key: preview.data[key] for key in ('subtotal', 'total')})
        self.assertEqual(set(StaffLinkCoachHold.objects.filter(capacity_hold__staff_link=link)
                             .values_list('coach_id', flat=True)), {self.replacement.pk})
        body = self.checkout_body(link=link)
        self.assertNotIn('coachFeeOverride', body['cart'][0]['courses'][1])
        result = self.checkout(body)
        self.assertEqual(result.status_code, 200, result.data)
        reservation = Reservation.objects.get(group_id=result.data['reservation_group_ids'][0])
        self.assertEqual(reservation.preferred_coach_id, self.scheduled_coach.pk)
        self.assertEqual(reservation.payment_amount, link.quoted_total)
        fees = list(reservation.bookings.order_by('date').values_list('fee_snapshot', flat=True))
        self.assertEqual([fee['coach'] for fee in fees], [800, 0])
        self.assertEqual(fees[1][SNAPSHOT_KEY]['source'], 'staff_link')
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.replacement.pk)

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

    def test_transfer_replacement_must_be_employed_for_every_original_lesson(self):
        Coach.objects.filter(pk=self.replacement.pk).update(employment_end=self.day)
        self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        result = self.checkout()
        self.assertEqual(result.status_code, 409, result.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        self.assertFalse(OrderRevision.objects.filter(group=self.original.group).exists())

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

    def test_hold_expiry_stays_inside_publication_and_hq_can_release_with_an_edit(self):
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
            'snapshot_version': link.snapshot_version, 'cart_snapshot': self.cart_for(self.day), 'hold_capacity': False,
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

    def test_checkout_reuses_the_order_after_changing_display_locale(self):
        self.assert_checkout_replays(
            {'checkout_locale': 'en', 'loyalty_revision': 1, 'loyalty_discount': 0},
            {'checkout_locale': 'ja'},
        )

    def test_checkout_reuses_the_order_when_price_preview_arrives_before_retry(self):
        self.assert_checkout_replays({}, {'loyalty_revision': 1, 'loyalty_discount': 0})

    def assert_checkout_replays(self, first_fields, retry_fields):
        body = self.checkout_body()
        body['cart'][0]['coach'] = 'any'
        body.update(currency='TWD', reward_points=0)
        first = self.checkout({**body, **first_fields})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertTrue(first.data['requires_payment'])

        replay = self.checkout({**body, **retry_fields})
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data, first.data)
        self.assertEqual(ReservationGroup.objects.count(), 2)
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(CheckoutSubmission.objects.count(), 1)

    def test_claimed_payment_notice_without_group_information_preserves_the_held_transfer(self):
        link = self.take_hold(cart=self.designated_cart())
        template = NotificationTemplate.objects.create(
            client=self.tenant, name='付款完成信', event='payment_confirmed', channel='email', body='fixture',
        )
        NotificationDelivery.objects.create(
            template=template, group=self.original.group, recipient='old@example.test',
            scheduled_at=timezone.now(), status='sending',
        )
        response = self.checkout(self.checkout_body(link=link))
        self.assertEqual(response.status_code, 200, response.data)
        link.refresh_from_db()
        self.original.refresh_from_db()
        self.assertIsNotNone(link.used_at)
        self.assertEqual(self.original.preferred_coach_id, self.replacement.pk)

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


class DesignatedCoachTransferReviewTests(TransferFixture, TestCase):
    def assertHeldCheckoutWithoutTransfer(self, link):
        self.assertIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster(link=link)])
        slot = self.slots(coach_id=self.scheduled_coach.pk, staff_link=str(link.token))
        self.assertFalse(slot.get('is_coach_occupied', False), slot)
        self.assertFalse(slot['is_full'], slot)
        response = self.checkout(self.checkout_body(link=link))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['requires_payment'])
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        self.assertFalse(self.original.group.revisions.exists())
        self.assertEqual(list(held_coach_slots(client_id=self.tenant.pk)), [])

    def test_hold_converts_without_transfer_after_original_payment_expires(self):
        payment = Payment.objects.create(reservation_group=self.original.group, user=self.old_member, status='unpaid',
                                         expires_at=timezone.now() + timedelta(hours=2))
        link = self.take_hold(cart=self.designated_cart())
        Payment.objects.filter(pk=payment.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        auto_cancel_unpaid_reservations()
        self.assertHeldCheckoutWithoutTransfer(link)

    def test_hold_converts_without_transfer_after_original_is_cancelled(self):
        link = self.take_hold(cart=self.designated_cart())
        Reservation.objects.filter(pk=self.original.pk).update(status='cancelled')
        self.assertHeldCheckoutWithoutTransfer(link)

    def test_hold_converts_without_transfer_after_original_moves_off_the_held_slot(self):
        link = self.take_hold(cart=self.designated_cart())
        self.original.bookings.filter(date=self.day).update(date=self.day + timedelta(days=5))
        self.assertHeldCheckoutWithoutTransfer(link)

    def test_ordinary_hold_on_a_free_coach_still_converts(self):
        Reservation.objects.filter(pk=self.original.pk).update(status='cancelled')
        self.assertHeldCheckoutWithoutTransfer(self.take_hold(cart=self.designated_cart()))

    def test_branch_manager_edits_preserve_held_resources_and_cannot_replace_them(self):
        manager = self.api_for(self.manager('booking-links-manager', self.campus))
        hq = self.api_for(self.hq)
        for coach, other in ((self.replacement, self.scheduled_coach), (self.scheduled_coach, self.replacement)):
            with self.subTest(coach=coach.pk):
                link = self.take_hold(cart=self.designated_cart(coach))
                original = list(held_coach_slots(client_id=self.tenant.pk))
                url = f'{self.list_url}{link.pk}/'
                for cart in (self.designated_cart(coach, self.day + timedelta(days=9)), self.designated_cart(other)):
                    response = manager.patch(url, {'cart_snapshot': cart, 'snapshot_version': link.snapshot_version}, format='json')
                    self.assertEqual(response.status_code, 400, response.data)
                cart = self.designated_cart(coach)
                cart[0]['peopleCount'] = 2
                same_slot = manager.patch(url, {'cart_snapshot': cart, 'snapshot_version': link.snapshot_version}, format='json')
                self.assertEqual(same_slot.status_code, 200, same_slot.data)
                self.assertCountEqual(held_coach_slots(client_id=self.tenant.pk), original)
                self.assertEqual(manager.post(f'{url}release-hold/').status_code, 403)
                self.assertEqual(hq.post(f'{url}release-hold/').status_code, 200)

    def test_unassigned_english_order_keeps_its_only_qualified_coach(self):
        Coach.objects.filter(pk=self.replacement.pk).update(languages=['zh', 'en'])
        waiting = self.original_reservation(None, days=(self.day,))
        Reservation.objects.filter(pk=waiting.pk).update(language='en', status='manual_assignment_needed')
        waiting.bookings.update(is_scheduled=False)
        self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        self.assertEqual(self.checkout().status_code, 409)
        third = self.add_coach('中文接手教練')
        self.assertIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, third.pk)

    def test_unnamed_english_hold_keeps_its_only_qualified_coach_and_can_convert(self):
        Coach.objects.filter(pk=self.replacement.pk).update(languages=['zh', 'en'])
        cart = self.cart_for(self.day)
        cart[0]['language'] = 'en'
        held = self.take_hold(cart=cart)
        third = self.add_coach('中文接手教練')
        accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, third.pk)
        converted = self.checkout(self.checkout_body(link=held))
        self.assertEqual(converted.status_code, 200, converted.data)
        self.assertTrue(converted.data['requires_payment'])

    def test_waiting_order_keeps_its_only_coach_after_ability_and_rejections(self):
        third = self.add_coach('不合程度的接手教練')
        fourth = self.add_coach('被拒絕的接手教練')
        advanced = CoachCourseLevel._meta.get_field('ability_levels').choices[-1][0]
        CoachCourseLevel.objects.filter(coach__in=[self.replacement, fourth]).update(ability_levels=[advanced])
        waiting = self.original_reservation(None, days=(self.day,))
        Reservation.objects.filter(pk=waiting.pk).update(max_ability_level=advanced, status='manual_assignment_needed')
        waiting.rejected_coaches.add(fourth)
        waiting.bookings.update(is_scheduled=False)
        accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.original.refresh_from_db()
        self.assertNotEqual(self.original.preferred_coach_id, self.replacement.pk)
        self.assertIn(self.original.preferred_coach_id, {third.pk, fourth.pk})

    def test_preexisting_unstaffable_demand_does_not_block_transfer(self):
        self.add_coach('額外中文教練')
        waiting = self.original_reservation(None, days=(self.day,))
        Reservation.objects.filter(pk=waiting.pk).update(language='en', status='manual_assignment_needed')
        waiting.bookings.update(is_scheduled=False)
        accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)

    def test_ordinary_designation_does_not_apply_transfer_rules_to_waiting_english_holds(self):
        Reservation.objects.filter(pk=self.original.pk).update(status='cancelled')
        Coach.objects.filter(pk=self.replacement.pk).update(languages=['zh', 'en'])
        cart = self.cart_for(self.day)
        cart[0]['language'] = 'en'
        self.take_hold(cart=cart)
        result = self.checkout(self.checkout_body(self.replacement))
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(self.original.group.revisions.exists())

    def test_publication_cutoff_and_protected_original_states_still_block(self):
        deadline = self.original.assignment_unpublished_until
        for changes in (
            {'status': 'completed'}, {'status': 'form_filled'}, {'status': 'pending_coach_confirmation'},
            {'assignment_unpublished_until': timezone.now() - timedelta(seconds=1)},
            {'requires_support_confirmation': True},
        ):
            with self.subTest(changes=changes):
                values = {'status': 'auto_assigned', 'assignment_unpublished_until': deadline, 'requires_support_confirmation': False}
                Reservation.objects.filter(pk=self.original.pk).update(**(values | changes))
                self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
                self.assertEqual(self.checkout().status_code, 409)
        Reservation.objects.filter(pk=self.original.pk).update(requires_support_confirmation=False)
        self.original.bookings.filter(date=self.next_day).update(date=timezone.localdate() + timedelta(days=1))
        self.assertEqual(self.checkout().status_code, 409)

    def test_cancelled_order_cannot_replay_as_payable(self):
        body = self.checkout_body()
        first = self.checkout(body)
        self.assertEqual(first.status_code, 200, first.data)
        Reservation.objects.filter(group_id__in=first.data['reservation_group_ids']).update(status='cancelled')
        repeated = self.checkout(body)
        self.assertEqual(repeated.status_code, 409, repeated.data)
        self.assertEqual(repeated.data['code'], 'checkout_order_unavailable')
        self.assertNotIn('payment_url', repeated.data)
        self.assertEqual(CheckoutSubmission.objects.count(), 1)

    def test_scheduling_failed_response_can_be_replayed(self):
        Reservation.objects.filter(pk=self.original.pk).update(status='cancelled')
        body = self.checkout_body()
        body['cart'] = self.cart_for(self.day)
        body['cart'][0].pop('totalPrice', None)
        body['cart'][0]['language'] = 'en'
        first = self.checkout(body)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertTrue(first.data['scheduling_failed'])
        self.assertEqual(self.checkout(body).data, first.data)

    def test_unsubmitted_draft_follows_the_original_lessons_to_the_new_coach(self):
        draft = CourseEvaluation.objects.create(
            booking=self.original.bookings.first(), member=MemberDetail.objects.create(reservation=self.original),
            coach=self.scheduled_coach, coach_assessment={COACH_DRAFT_KEY: True},
        )
        result = self.checkout()
        self.assertEqual(result.status_code, 200, result.data)
        draft.refresh_from_db()
        self.assertEqual(draft.coach_id, self.replacement.pk)

    def test_calendar_lists_replacement_hold_on_a_day_outside_the_parent_hold(self):
        link = self.take_hold(cart=self.designated_cart())
        day = self.next_day.isoformat()
        calendar = '/api/admin/snowland/bookings/'
        params = {'start': day, 'end': day}
        api = self.api_for(self.hq)
        response = api.get(calendar, params)
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['data']['holds']
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]['kind'], 'coach_transfer')
        self.assertEqual(rows[0]['coaches'], [{'id': self.replacement.pk, 'name': self.replacement.name}])
        self.assertEqual(rows[0]['date'], day)
        self.assertEqual(api.post(f'{self.list_url}{link.pk}/release-hold/').status_code, 200)
        self.assertEqual(api.get(calendar, params).data['data']['holds'], [])

    def test_calendar_and_roster_query_counts_do_not_grow_with_possible_transfers(self):
        calendar = f'/booking/snowland/api/course-templates/{self.template.pk}/available-dates/'
        month = (timezone.localdate().replace(day=1) + timedelta(days=62)).replace(day=1)
        params = {'month': month.strftime('%Y-%m'), 'resort': self.resort.name, 'coach_id': self.scheduled_coach.pk}
        api = self.api_for(self.member)
        calendar_counts = []
        for days in (0, 7, 28):
            Reservation.objects.all().update(status='cancelled')
            for offset in range(days):
                self.original_reservation(self.scheduled_coach, days=(month + timedelta(days=offset),))
            with CaptureQueriesContext(connection) as queries:
                response = api.get(calendar, params)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertIn(month.isoformat(), response.data['available_dates'])
            calendar_counts.append(len(queries))
        self.assertEqual(calendar_counts, [calendar_counts[0]] * 3)

        roster_counts = []
        movable = [self.scheduled_coach]
        for count in (1, 5, 10):
            while len(movable) < count:
                movable.append(self.add_coach(f'自動排課教練 {len(movable)}'))
                self.add_coach(f'空檔教練 {len(movable)}')
            Reservation.objects.all().update(status='cancelled')
            for coach in movable:
                self.original_reservation(coach, days=(self.day,))
            with CaptureQueriesContext(connection) as queries:
                roster = {row['pk'] for row in self.roster()}
            self.assertTrue({coach.pk for coach in movable} <= roster)
            roster_counts.append(len(queries))
        self.assertEqual(roster_counts, [roster_counts[0]] * 3)


class DesignatedCoachMatchingTests(TransferFixture, TestCase):
    def test_middle_day_transfer_keeps_cantonese_coach_for_unassigned_orders_on_other_days(self):
        Coach.objects.filter(pk=self.replacement.pk).update(languages=['zh', 'en'])
        cantonese_coach = self.add_coach('英文及粵語教練')
        Coach.objects.filter(pk=cantonese_coach.pk).update(languages=['en', 'yue'])
        last_day = self.next_day + timedelta(days=1)
        self.original.bookings.filter(date=self.day).delete()
        cart = self.cart_for(self.day, self.next_day, last_day)
        cart[0]['language'] = 'en'
        hold = self.take_hold(cart=cart)
        first_day, self.day = self.day, self.next_day
        for day in (first_day, last_day):
            waiting = self.original_reservation(None, days=(day,))
            Reservation.objects.filter(pk=waiting.pk).update(language='yue', status='manual_assignment_needed')
            waiting.bookings.update(is_scheduled=False)

        rejected = self.checkout()
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        self.assertNotIn(self.scheduled_coach.pk, {coach['pk'] for coach in self.roster()})
        converted = self.checkout(self.checkout_body(link=hold))
        self.assertEqual(converted.status_code, 200, converted.data)
        self.assertTrue(converted.data['requires_payment'])

    def second_course(self, resort):
        self.template.resorts.add(resort)
        kind = CourseType.objects.create(category=self.kind.category, name='第二類課程')
        template = CourseTemplate.objects.create(course_type=kind, name='第二類半天課', duration_hours=4)
        template.resorts.add(resort)
        return template

    def unrelated_waiting_orders(self, days):
        resort = Resorts.objects.create(client=self.tenant, name='Manual', display_name='人工雪場', auto_scheduling_enabled=False)
        self.campus.resorts.add(resort)
        second = self.second_course(resort)
        for index in range(8):
            coach = Coach.objects.create(client=self.tenant, name=f'人工雪場教練 {index}', languages=['zh'])
            coach.campuses.add(self.campus)
            CoachResort.objects.create(coach=coach, resort=resort)
            for kind in (self.kind, second.course_type):
                CoachCourseLevel.objects.create(coach=coach, course_type=kind, ability_levels=['no_exp'])
        for day in days:
            for template in (self.template, second):
                for _ in range(6):
                    group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.old_member)
                    reservation = Reservation.objects.create(
                        group=group, resort=resort, course_type=template.course_type, course_template=template,
                        language='zh', max_ability_level='no_exp', status='created',
                    )
                    Booking.objects.create(reservation=reservation, course_template=template, date=day,
                                           start_time=time(9), end_time=time(13))

    def dual_course_holds(self, day):
        second = self.second_course(self.resort)
        dual_course_coaches = [self.scheduled_coach] + [self.add_coach(f'雙類別教練 {index}') for index in range(7)]
        for coach in dual_course_coaches:
            CoachCourseLevel.objects.create(coach=coach, course_type=second.course_type, ability_levels=['no_exp'])
        for template in (self.template, second):
            for _ in range(6):
                cart = self.cart_for(day)
                cart[0]['courses'][0]['courseTemplateId'] = template.pk
                link = StaffBookingLink.objects.create(client=self.tenant, campus=self.campus, created_by=self.hq,
                                                       expires_at=self.link.expires_at, cart_snapshot=cart)
                create_holds(link, [(Slot(template, day, time(9), time(13)), self.resort.name)], self.hq)

    def calendar(self, day):
        url = f'/booking/snowland/api/course-templates/{self.template.pk}/available-dates/'
        response = self.api_for(self.member).get(url, {
            'month': day.strftime('%Y-%m'), 'resort': self.resort.name, 'coach_id': self.scheduled_coach.pk,
        })
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['available_dates']

    def assert_calendar_ignores_unrelated_waiting_orders(self, count):
        Reservation.objects.filter(pk=self.original.pk).update(status='cancelled')
        month = (self.day.replace(day=1) + timedelta(days=32)).replace(day=1)
        days = [month + timedelta(days=index + 5) for index in range(count)]
        self.unrelated_waiting_orders(days)
        for day in days:
            self.original_reservation(self.scheduled_coach, days=(day,))
        with patch('booking.designated_coach_transfer._maximum_matching', wraps=_maximum_matching) as matcher:
            with CaptureQueriesContext(connection) as queries:
                self.assertTrue({day.isoformat() for day in days} <= set(self.calendar(month)))
            matcher.assert_not_called()
        self.assertLessEqual(len(queries), 30)
        self.day = days[0]
        accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertTrue(accepted.data['requires_payment'])

    def test_four_day_calendar_ignores_another_resorts_eight_coach_queue(self):
        self.assert_calendar_ignores_unrelated_waiting_orders(4)

    def test_eight_day_calendar_ignores_another_resorts_eight_coach_queue(self):
        self.assert_calendar_ignores_unrelated_waiting_orders(8)

    def test_same_resort_roster_with_eight_dual_course_coaches_and_twelve_holds(self):
        self.dual_course_holds(self.day)
        with patch('booking.designated_coach_transfer._maximum_matching', wraps=_maximum_matching) as matcher:
            with CaptureQueriesContext(connection) as queries:
                roster = {coach['pk'] for coach in self.roster()}
        self.assertIn(self.replacement.pk, roster)
        self.assertNotIn(self.scheduled_coach.pk, roster)
        self.assertGreater(matcher.call_count, 0)
        self.assertLessEqual(matcher.call_count, 12)
        self.assertLessEqual(len(queries), 40)

    def test_transfer_preserves_maximum_when_twelve_waiting_for_eight_cannot_all_fit(self):
        self.dual_course_holds(self.next_day)
        original_match = _maximum_matching
        maxima = []

        def record(choices, check, *, target=None):
            result = original_match(choices, check, target=target)
            if len(choices) == 12:
                maxima.append((target, result))
            return result

        with patch('booking.designated_coach_transfer._maximum_matching', side_effect=record):
            self.assertIn(self.scheduled_coach.pk, {coach['pk'] for coach in self.roster()})
            accepted = self.checkout()
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertIn((None, 8), maxima)
        self.assertIn((8, 8), maxima)

    def test_maximum_matching_uses_augmenting_paths_and_bounds_work_on_shortage(self):
        check = Mock()
        self.assertEqual(_maximum_matching([(1, 2), (2, 3), (1, 2)], check), 3)
        check.reset_mock()
        self.assertEqual(_maximum_matching([tuple(range(8))] * 12, check), 8)
        self.assertLessEqual(check.call_count, 12 * (8 * 8 + 1))
        self.assertEqual(_maximum_matching([tuple(range(7))] * 12, Mock(), target=8), 7)

    def test_calendar_uses_one_transfer_deadline_and_keeps_an_unoccupied_day_visible(self):
        month = (self.day.replace(day=1) + timedelta(days=32)).replace(day=1)
        occupied = (month + timedelta(days=5), month + timedelta(days=6))
        for day in occupied:
            self.original_reservation(self.scheduled_coach, days=(day,))
        with patch('booking.designated_coach_transfer._deadline_check') as deadline:
            deadline.return_value.side_effect = ReoptimizationTimedOut
            offered = self.calendar(month)
        deadline.assert_called_once()
        deadline.return_value.assert_called_once()
        self.assertTrue({day.isoformat() for day in occupied}.isdisjoint(offered))
        self.assertIn((month + timedelta(days=7)).isoformat(), offered)

    def test_roster_keeps_a_free_coach_when_transfer_search_times_out(self):
        with patch('booking.designated_coach_transfer._deadline_check') as deadline:
            deadline.return_value.side_effect = ReoptimizationTimedOut
            roster = {coach['pk'] for coach in self.roster()}
        self.assertIn(self.replacement.pk, roster)
        self.assertNotIn(self.scheduled_coach.pk, roster)

    def test_calendar_only_skips_the_day_that_exhausts_its_transfer_budget(self):
        month = (self.day.replace(day=1) + timedelta(days=32)).replace(day=1)
        days = [month + timedelta(days=offset) for offset in (5, 6, 7)]
        for day in days:
            self.original_reservation(self.scheduled_coach, days=(day,))
        clock = [100.0]
        solution_check = CoachTransferPlanner._solution_check

        def slow_middle_day(planner, parts, wanted, requests, *, include_support):
            if requests[0][0].date == days[1]:
                clock[0] += 0.6  # Exceeds a single day's share of the 2-second request.
                planner.check()
            return solution_check(planner, parts, wanted, requests, include_support=include_support)

        with (
            patch('booking.designated_coach_transfer.monotonic', side_effect=lambda: clock[0]),
            patch('booking.order_scheduler.monotonic', side_effect=lambda: clock[0]),
            patch.object(CoachTransferPlanner, '_solution_check', slow_middle_day),
        ):
            offered = self.calendar(month)
        self.assertIn(days[0].isoformat(), offered)
        self.assertNotIn(days[1].isoformat(), offered)
        self.assertIn(days[2].isoformat(), offered)

    def test_afternoon_transfer_cannot_strand_a_full_day_staff_hold(self):
        Coach.objects.filter(pk=self.scheduled_coach.pk).update(languages=['zh', 'ja'])
        Coach.objects.filter(pk=self.replacement.pk).update(languages=['ja'])
        morning = self.add_coach('上午英文及全天中文')
        afternoon = self.add_coach('全天中文及下午日文')
        Coach.objects.filter(pk=morning.pk).update(languages=['zh', 'en'])
        Coach.objects.filter(pk=afternoon.pk).update(languages=['zh', 'ja'])
        for start, end in ((13, 17), (9, 17)):
            CourseSession.objects.create(template=self.template, start_time=time(start), end_time=time(end))
        self.original.bookings.exclude(date=self.day).delete()
        self.original.bookings.update(start_time=time(13), end_time=time(17))
        Reservation.objects.filter(pk=self.original.pk).update(language='ja')

        links = {}
        for language, start, end in (('en', '09:00', '13:00'), ('zh', '09:00', '17:00'), ('ja', '13:00', '17:00')):
            cart = self.cart_for(self.day)
            cart[0]['language'] = language
            cart[0]['courses'][0].update(timeSlotStart=start, timeSlotEnd=end)
            links[language] = self.take_hold(cart=cart)

        body = self.checkout_body()
        body['cart'][0]['courses'][0].update(timeSlotStart='13:00', timeSlotEnd='17:00')
        rejected = self.checkout(body)
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.original.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.scheduled_coach.pk)
        self.assertFalse(self.original.group.revisions.exists())

        accepted = self.checkout(self.checkout_body(link=links['zh']))
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertTrue(accepted.data['requires_payment'])
        full_day = Reservation.objects.get(group_id=accepted.data['reservation_group_ids'][0])
        self.assertIn(full_day.preferred_coach_id, {morning.pk, afternoon.pk})
        lesson = full_day.bookings.get()
        self.assertEqual((lesson.start_time, lesson.end_time), (time(9), time(17)))


class DesignatedCoachTransferNotificationTests(TransferFixture, TestCase):
    def notification(self, event, *, status='sent', body='', channel='email', payload=None):
        template = NotificationTemplate.objects.create(
            client=self.tenant, name=event, event=event, channel=channel, body=body,
        )
        now = timezone.now()
        return NotificationDelivery.objects.create(
            template=template, group=self.original.group, recipient='old@example.test', status=status,
            scheduled_at=now, sent_at=now if status == 'sent' else None, payload=payload or {},
        )

    def test_sent_order_payment_and_mirrored_notices_allow_transfer_without_resending(self):
        order = self.notification('order_created')
        paid = self.notification('payment_confirmed')
        for notice in (order, paid):
            NotificationDelivery.objects.create(
                template=notice.template, group=notice.group, recipient=str(self.old_member.pk), scheduled_at=notice.sent_at,
                sent_at=notice.sent_at, status='sent', payload={'in_app_mirror_of': notice.pk},
            )
        self.notification('order_created', status='sending')
        self.notification('payment_confirmed', status='failed')
        self.assertFalse(movable_assignments().filter(pk=self.original.pk).exists())
        self.assertIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        before = list(NotificationDelivery.objects.filter(group=self.original.group).order_by('pk').values())
        result = self.checkout()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(before, list(NotificationDelivery.objects.filter(group=self.original.group).order_by('pk').values()))

    def test_manual_course_line_and_current_group_details_still_block(self):
        for event, channel in (('manual', 'email'), ('pre_course', 'email'), ('order_created', 'line')):
            with self.subTest(event=event, channel=channel):
                notice = self.notification(event, channel=channel)
                self.assertEqual(self.checkout().status_code, 409)
                notice.delete()
        for field, value in (('line_group_url', 'https://line.example/group'), ('line_group_qr', 'synthetic.png')):
            with self.subTest(field=field):
                ReservationGroup.objects.filter(pk=self.original.group_id).update(**{field: value})
                self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
                self.assertEqual(self.checkout().status_code, 409)
                ReservationGroup.objects.filter(pk=self.original.group_id).update(**{field: ''})

    def test_link_rendered_in_automatic_order_email_still_blocks_after_link_is_removed(self):
        self.assertSentLinkTreatsOrderAsPublished('order_created')

    def test_link_rendered_in_automatic_payment_email_still_blocks_after_link_is_removed(self):
        Payment.objects.create(reservation_group=self.original.group, user=self.old_member, status='paid')
        self.assertSentLinkTreatsOrderAsPublished('payment_confirmed')

    def assertSentLinkTreatsOrderAsPublished(self, event):
        group_url = 'https://line.example/group'
        ReservationGroup.objects.filter(pk=self.original.group_id).update(line_group_url=group_url)
        notice = self.notification(event, status='scheduled', body='群組 {line_group_url}')
        sender = EmailOnlySender()
        sender.window_start = notice.scheduled_at - timedelta(minutes=1)
        sender.only_ids = [notice.pk]
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=1) as send:
            self.assertEqual(sender.run(timezone.now())[:2], (1, 0))
        self.assertIn(group_url, send.call_args.args[0].body)
        notice.refresh_from_db()
        self.assertIs(notice.payload[GROUP_DETAILS_DISCLOSED], True)
        mirror = NotificationDelivery.objects.get(group=notice.group, payload__in_app_mirror_of=notice.pk)
        self.assertIs(mirror.payload[GROUP_DETAILS_DISCLOSED], True)
        ReservationGroup.objects.filter(pk=self.original.group_id).update(line_group_url='')
        self.assertNotIn(self.scheduled_coach.pk, [row['pk'] for row in self.roster()])
        self.assertEqual(self.checkout().status_code, 409)

    def test_automatic_notice_rendered_without_link_does_not_block(self):
        notice = self.notification('order_created', status='scheduled', body='群組 {line_group_url}')
        sender = EmailOnlySender()
        sender.window_start = notice.scheduled_at - timedelta(minutes=1)
        sender.only_ids = [notice.pk]
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=1):
            self.assertEqual(sender.run(timezone.now())[:2], (1, 0))
        notice.refresh_from_db()
        self.assertNotIn(GROUP_DETAILS_DISCLOSED, notice.payload)
        self.assertEqual(self.checkout().status_code, 200)

    def test_legacy_mirror_with_group_url_blocks_even_after_current_url_was_cleared(self):
        for event in ('order_created', 'payment_confirmed'):
            with self.subTest(event=event):
                source = self.notification(event)
                mirror = NotificationDelivery.objects.create(
                    template=source.template, group=source.group, recipient=str(self.old_member.pk),
                    scheduled_at=source.scheduled_at, sent_at=source.sent_at, status='sent',
                    payload={'in_app_mirror_of': source.pk, 'in_app_group_url': 'https://line.example/group'},
                )
                self.assertFalse(movable_assignments(ignore_private_order_emails=True).filter(pk=self.original.pk).exists())
                self.assertNotIn(self.scheduled_coach.pk, {coach['pk'] for coach in self.roster()})
                self.assertEqual(self.checkout().status_code, 409)
                for empty in ('', None):
                    NotificationDelivery.objects.filter(pk=mirror.pk).update(payload={
                        'in_app_mirror_of': source.pk, 'in_app_group_url': empty,
                    })
                    self.assertTrue(movable_assignments(ignore_private_order_emails=True).filter(pk=self.original.pk).exists())

    def test_payment_email_lock_error_before_smtp_requeues_then_sends_exactly_once(self):
        Payment.objects.create(reservation_group=self.original.group, user=self.old_member, status='paid')
        for error in (1205, 1213):
            with self.subTest(error=error):
                notice = self.notification('payment_confirmed', status='scheduled')
                sender = EmailOnlySender()
                sender.window_start = notice.scheduled_at - timedelta(minutes=1)
                sender.only_ids = [notice.pk]
                transport = 'booking.management.commands.process_snowland_jobs.send_tenant_email'
                with patch(transport, return_value=1) as send:
                    with patch.object(sender, '_prepare_payment_email', side_effect=OperationalError(error, 'fixture')):
                        self.assertEqual(sender.run(timezone.now())[:2], (0, 0))
                    send.assert_not_called()
                    notice.refresh_from_db()
                    self.assertEqual((notice.status, notice.error_message, notice.sent_at), ('scheduled', '', None))
                    self.assertEqual(sender.run(timezone.now())[:2], (1, 0))
                    self.assertEqual(sender.run(timezone.now())[:2], (0, 0))
                    send.assert_called_once()
                notice.refresh_from_db()
                self.assertEqual(notice.status, 'sent')
                self.assertEqual(NotificationDelivery.objects.filter(payload__in_app_mirror_of=notice.pk).count(), 1)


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
    def test_payment_email_can_send_between_planning_and_locking_without_disrupting_transfer(self):
        Payment.objects.create(reservation_group=self.original.group, user=self.old_member, status='paid')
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
                    delivery = sender._claim_payment(notice.pk, now, False)
                    self.assertIsNotNone(delivery)
                    with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=1) as send:
                        self.assertEqual(sender._transmit_payment_email(delivery, now), (1, 0))
                        send.assert_called_once()
                finally:
                    claimed.set()
                result = checkout.result(timeout=20)

        self.assertEqual(result.status_code, 200, result.data)
        self.original.refresh_from_db()
        notice.refresh_from_db()
        self.assertEqual(self.original.preferred_coach_id, self.replacement.pk)
        self.assertEqual(notice.status, 'sent')
        self.assertEqual(NotificationDelivery.objects.filter(group=self.original.group).count(), 2)
        self.assertEqual(ReservationGroup.objects.count(), 2)
