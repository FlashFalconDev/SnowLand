from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.core import mail
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coursekit.models import CourseSession
from booking.coach_yield import AUDIT_PREFIX, REVISION_REASON, yieldable_reservation_ids
from booking.schedule_publication import TAIPEI
from booking.models import (
    Booking, MemberDetail, NotificationDelivery, NotificationTemplate, OrderRevision, Payment, Reservation,
    ReservationGroup, StaffBookingLink,
)
from booking.operations import record_order_revision

from .tests_staff_link_capacity_holds import StaffHoldFixture


class CoachYieldFixture(StaffHoldFixture):
    """Coach X is the designated coach of the link cart. Another order holds X manually."""

    def setUp(self):
        super().setUp()
        self.coach_x = self.pool_coach
        self.coach_x.customer_selectable = True
        self.coach_x.save(update_fields=['customer_selectable'])
        self.helper = Coach.objects.create(client=self.tenant, name='備用教練', languages=['zh'], availability_status='active')
        self.helper.campuses.add(self.campus)
        CoachResort.objects.create(coach=self.helper, resort=self.resort)
        CoachCourseLevel.objects.create(coach=self.helper, course_type=self.kind, ability_levels=['no_exp'])
        self.module = ModuleInfo.objects.create(module_sid='booking', module_name='預約')
        self.setting = ModuleSetting.objects.create(client=self.tenant, module=self.module, settings={})
        self.designated_cart = [{**self.cart[0], 'coach': self.coach_x.pk, 'coachName': self.coach_x.name, 'totalPrice': 11000}]
        self.link.cart_snapshot = self.designated_cart
        self.link.save(update_fields=['cart_snapshot'])
        self.manual = None

    def turn_on(self, value=True):
        self.setting.settings = {'staff_link_coach_yield_enabled': value}
        self.setting.save(update_fields=['settings'])

    def manual_order(self, *, coach=None, day=None, start=time(9), end=time(13), pay='unpaid', history=True,
                     evidence=True, tenant=None, **fields):
        tenant = tenant or self.tenant
        coach = coach or self.coach_x
        owner = self.member
        group = ReservationGroup.objects.create(client=tenant, campus=self.campus, user=owner)
        reservation = Reservation.objects.create(
            group=group, resort=self.resort, course_template=self.template, course_type=self.kind,
            course_fee=10000, total_fee=10000, payment_amount=10000, number_of_people=1,
            status=fields.pop('status', 'manually_assigned'), preferred_coach=coach, **fields,
        )
        Booking.objects.create(
            reservation=reservation, date=day or self.day, start_time=start, end_time=end, is_scheduled=True,
            fee_snapshot={'course': 10000},
        )
        if pay:
            Payment.objects.create(
                reservation_group=group, user=owner, status=pay, payment_method='TT',
                expires_at=timezone.now() + timedelta(days=3) if pay == 'unpaid' else None,
            )
        if history:
            record_order_revision(
                group, user=self.hq, reason='後台排定教練',
                staff_assignments={reservation.pk: coach.pk} if evidence else None,
            )
        self.manual = reservation
        return reservation

    def fresh(self):
        return Reservation.objects.get(pk=self.manual.pk)

    def checkout(self, link=None, **kwargs):
        link = link or self.link
        payload = self.use_link(link)
        return self.api_for(self.member).post(self.checkout_url, payload, format='json', **kwargs)

    def assertUntouched(self, reservation=None):
        reservation = self.fresh() if reservation is None else reservation
        self.assertEqual(reservation.status, 'manually_assigned')
        self.assertEqual(reservation.preferred_coach_id, self.coach_x.pk)
        self.assertTrue(reservation.bookings.get().is_scheduled)


class CoachYieldCheckoutTests(CoachYieldFixture, TestCase):
    def test_default_off_keeps_coach_occupied(self):
        self.manual_order()
        response = self.checkout()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'coach_occupied')
        self.assertUntouched()

    def test_only_json_true_turns_it_on(self):
        self.manual_order()
        for value in ('true', 1, None, 'yes', []):
            self.turn_on(value)
            self.assertEqual(self.checkout().status_code, 409)
            self.assertUntouched()

    def test_enabled_moves_unpaid_manual_lesson_to_staff_queue(self):
        manual = self.manual_order()
        before = Reservation.objects.filter(pk=manual.pk).values(
            'course_fee', 'coach_fee', 'language_fee', 'equipment_rental_fee', 'addon_fee', 'total_fee',
            'discount_amount', 'payment_amount',
        ).get()
        payment_before = Payment.objects.filter(reservation_group=manual.group).values('status', 'payment_method').get()
        sent_before = NotificationDelivery.all_objects.filter(group=manual.group).count()
        self.turn_on()
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        moved = self.fresh()
        self.assertEqual(moved.status, 'manual_assignment_needed')
        self.assertIsNone(moved.preferred_coach_id)
        self.assertFalse(moved.bookings.get().is_scheduled)
        self.assertEqual(Reservation.objects.filter(pk=manual.pk).values(*before).get(), before)
        self.assertEqual(Payment.objects.filter(reservation_group=manual.group).values('status', 'payment_method').get(),
                         payment_before)
        # The unpaid deadline pauses until staff schedule the lesson again.
        self.assertIsNone(Payment.objects.get(reservation_group=manual.group).expires_at)
        revision = OrderRevision.objects.filter(group=manual.group).order_by('-version').first()
        self.assertEqual(revision.reason, REVISION_REASON)
        self.assertEqual(revision.snapshot['displaced_reservation_ids'], [manual.pk])
        self.assertEqual(revision.difference_amount, 0)
        audit = LogEntry.objects.get(object_id=str(manual.group.pk), change_message__startswith=AUDIT_PREFIX)
        self.assertIn(str(manual.pk), audit.change_message)
        # The new order owns coach X. Nothing was rescheduled, mailed or re-notified for the old order.
        new = Reservation.objects.exclude(pk=manual.pk).get()
        self.assertEqual(new.preferred_coach_id, self.coach_x.pk)
        self.assertEqual(NotificationDelivery.all_objects.filter(group=manual.group).count(), sent_before)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(self.fresh().status, 'manual_assignment_needed')

    def test_paid_order_keeps_payment_and_fees(self):
        manual = self.manual_order(pay='paid')
        self.turn_on()
        self.assertEqual(self.checkout().status_code, 200)
        self.assertEqual(self.fresh().status, 'manual_assignment_needed')
        self.assertEqual(Payment.objects.get(reservation_group=manual.group).status, 'paid')
        self.assertEqual(self.fresh().payment_amount, 10000)

    def test_ordinary_checkout_without_link_stays_strict(self):
        self.manual_order()
        self.turn_on()
        payload = self.load_tab()
        del payload['staff_link'], payload['staff_link_version']
        response = self.api_for(self.member).post(self.checkout_url, payload, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertUntouched()

    def test_lesson_window_boundaries_use_a_fixed_clock(self):
        now = datetime(2026, 12, 16, 10, 0, tzinfo=TAIPEI)
        cases = (
            ('fourteen_days', 14, False), ('fourteen_days', 15, True),
            ('ten_days', 10, False), ('ten_days', 11, True),
            ('full', 60, False), ('fourteen_days', 2, False),
        )
        for visibility, days, allowed in cases:
            with self.subTest(visibility=visibility, days=days):
                Reservation.objects.all().delete()
                Coach.objects.filter(pk=self.coach_x.pk).update(schedule_visibility=visibility)
                self.manual_order(day=(now + timedelta(days=days)).date(), start=time(10), end=time(12))
                self.assertEqual(
                    yieldable_reservation_ids({self.coach_x.pk}, now=now) == {self.manual.pk}, allowed,
                )

    def test_exactly_48_hours_and_the_second_before_are_blocked(self):
        now = datetime(2026, 12, 16, 10, 0, tzinfo=TAIPEI)
        for delta in (timedelta(hours=48), timedelta(hours=48) - timedelta(seconds=1)):
            with self.subTest(delta=delta):
                Reservation.objects.all().delete()
                target = now + delta
                self.manual_order(day=target.date(), start=target.time().replace(microsecond=0), end=time(23, 59))
                self.assertEqual(yieldable_reservation_ids({self.coach_x.pk}, now=now), set())

    def blocked(self, mutate, *, revision=True, evidence=True):
        manual = self.manual_order(history=revision, evidence=evidence)
        mutate(manual)
        self.turn_on()
        response = self.checkout()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'coach_occupied')
        manual.refresh_from_db()
        self.assertNotEqual(manual.status, 'manual_assignment_needed')
        self.assertIsNotNone(manual.preferred_coach_id)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_blocked_cases(self):
        def locked(r):
            Reservation.objects.filter(pk=r.pk).update(scheduling_locked=True)

        def customer_designated(r):
            Reservation.objects.filter(pk=r.pk).update(is_preferred_coach=True)

        def coach_fee(r):
            Reservation.objects.filter(pk=r.pk).update(coach_fee=500)

        def snapshot_fee(r):
            Booking.objects.filter(reservation=r).update(fee_snapshot={'course': 10000, 'coach': 300})

        def snapshot_addon(r):
            Booking.objects.filter(reservation=r).update(fee_snapshot={'course': 10000, 'addon': 500})

        def fee_unknown(r):
            Booking.objects.filter(reservation=r).update(
                fee_snapshot={'course': 10000, 'coach': 0, 'coach_fee_known': False},
            )

        def reservation_addon(r):
            Reservation.objects.filter(pk=r.pk).update(addon_fee=500)

        def visible_to_coach(r):
            Coach.objects.filter(pk=self.coach_x.pk).update(schedule_visibility='full')

        def line_group(r):
            ReservationGroup.objects.filter(pk=r.group_id).update(line_group_url='https://line.me/x')

        def course_history(r):
            MemberDetail.objects.create(reservation=r, filled_by='coach')

        def passive(r):
            Coach.objects.filter(pk=self.coach_x.pk).update(availability_status='passive')

        def shared(r):
            Reservation.objects.filter(pk=r.pk).update(status='pending_coach_confirmation')

        def refunded(r):
            Payment.objects.filter(reservation_group=r.group).update(status='refunded')

        def test_order(r):
            ReservationGroup.objects.filter(pk=r.group_id).update(is_test=True)

        for name, mutate in (
            ('locked', locked), ('customer_designated', customer_designated), ('coach_fee', coach_fee),
            ('snapshot_fee', snapshot_fee), ('snapshot_addon', snapshot_addon), ('fee_unknown', fee_unknown),
            ('reservation_addon', reservation_addon), ('visible_to_coach', visible_to_coach), ('line_group', line_group), ('course_history', course_history),
            ('passive', passive), ('pending', shared),
            ('refunded', refunded), ('test_order', test_order),
        ):
            with self.subTest(name):
                Reservation.objects.all().delete()
                ReservationGroup.objects.all().delete()
                Coach.objects.filter(pk=self.coach_x.pk).update(availability_status='active', schedule_visibility='fourteen_days')
                StaffBookingLink.objects.filter(pk=self.link.pk).update(used_at=None, used_by=None)
                self.blocked(mutate)

    def test_missing_or_pending_acceptance_evidence_blocks(self):
        with self.subTest('no revision history'):
            self.blocked(lambda r: None, revision=False)
        with self.subTest('was pending confirmation'):
            Reservation.objects.all().delete()
            ReservationGroup.objects.all().delete()

            def was_pending(r):
                Reservation.objects.filter(pk=r.pk).update(status='pending_coach_confirmation')
                record_order_revision(r.group, user=self.hq, reason='待確認')
                Reservation.objects.filter(pk=r.pk).update(status='manually_assigned')

            self.blocked(was_pending)

    def test_payment_save_snapshot_is_not_assignment_evidence(self):
        # Coach accepted silently; finance later saved "paid", snapshotting manually_assigned.
        with self.subTest('only a plain snapshot'):
            self.blocked(lambda r: None, revision=True, evidence=False)
        with self.subTest('earlier snapshot without coach, then plain save'):
            Reservation.objects.all().delete()
            ReservationGroup.objects.all().delete()

            def silent_accept(r):
                OrderRevision.objects.filter(group=r.group).delete()
                Reservation.objects.filter(pk=r.pk).update(preferred_coach=None, status='created')
                record_order_revision(r.group, user=self.hq, change_type='create', reason='客戶建立訂單')
                Reservation.objects.filter(pk=r.pk).update(preferred_coach=self.coach_x, status='manually_assigned')
                record_order_revision(r.group, user=self.hq, reason='付款狀態已儲存')

            self.blocked(silent_accept)
        with self.subTest('a later pending snapshot cancels the evidence'):
            Reservation.objects.all().delete()
            ReservationGroup.objects.all().delete()

            def later_pending(r):
                Reservation.objects.filter(pk=r.pk).update(status='pending_coach_confirmation')
                record_order_revision(r.group, user=self.hq, reason='改回待確認')
                Reservation.objects.filter(pk=r.pk).update(status='manually_assigned')
                record_order_revision(r.group, user=self.hq, reason='付款狀態已儲存')

            self.blocked(later_pending)

    def assertNothingMoved(self, response, status_code):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertUntouched()
        self.assertEqual(Reservation.objects.count(), 1)
        self.assertFalse(OrderRevision.objects.filter(group=self.manual.group, reason=REVISION_REASON).exists())
        self.assertFalse(LogEntry.objects.filter(change_message__startswith=AUDIT_PREFIX).exists())
        self.assertTrue(Payment.objects.get(reservation_group=self.manual.group).expires_at)

    def test_invalid_discount_code_rolls_back_the_displaced_lesson(self):
        self.manual_order()
        self.turn_on()
        payload = {**self.use_link(self.link), 'discount_code': 'NO-SUCH-CODE'}
        response = self.api_for(self.member).post(self.checkout_url, payload, format='json')
        self.assertNothingMoved(response, 400)

    def test_scheduling_failure_rolls_back_the_displaced_lesson(self):
        self.manual_order()
        self.turn_on()
        with patch('booking.scheduler.assign_coachs', return_value=(False, {'error': '排不進去'})):
            response = self.checkout()
        self.assertNothingMoved(response, 409)

    def test_resort_without_auto_scheduling_rolls_back_the_displaced_lesson(self):
        self.manual_order()
        self.turn_on()
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        self.assertNothingMoved(self.checkout(), 409)

    def test_displaced_unpaid_order_must_stay_payable(self):
        # Only coach X can teach this slot: once the new order owns X the old order could not pay.
        CoachResort.objects.filter(coach=self.helper).delete()
        self.manual_order()
        self.turn_on()
        self.assertNothingMoved(self.checkout(), 409)

    def test_evidence_query_count_does_not_grow_with_orders(self):
        self.manual_order()
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(len(yieldable_reservation_ids({self.coach_x.pk})), 1)
        for hour in range(14, 20):
            self.manual_order(start=time(hour), end=time(hour, 30))
        with CaptureQueriesContext(connection) as many:
            self.assertEqual(len(yieldable_reservation_ids({self.coach_x.pk})), 7)
        self.assertEqual(len(many), len(one))

    def test_removed_evidence_after_menu_blocks_submit(self):
        manual = self.manual_order()
        self.turn_on()
        payload = self.use_link(self.link)
        Reservation.objects.filter(pk=manual.pk).update(scheduling_locked=True)
        response = self.api_for(self.member).post(self.checkout_url, payload, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_csrf_is_enforced_before_any_write(self):
        manual = self.manual_order()
        self.turn_on()
        payload = self.use_link(self.link)
        api = APIClient(enforce_csrf_checks=True)
        api.force_authenticate(self.member)
        response = api.post(self.checkout_url, payload, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.assertUntouched(Reservation.objects.get(pk=manual.pk))
        self.assertEqual(Reservation.objects.count(), 1)
        self.assertEqual(OrderRevision.objects.filter(group=manual.group).count(), 1)

    def test_get_is_not_accepted(self):
        self.assertEqual(self.api_for(self.member).get(self.checkout_url).status_code, 405)

    def test_other_school_manual_order_is_untouched(self):
        other = self.manual_order()
        self.turn_on()
        # Same coach row id cannot be reused across schools; a foreign order is outside the tenant filter.
        ReservationGroup.objects.filter(pk=other.group_id).update(client=self.other_tenant)
        response = self.checkout()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Reservation.objects.get(pk=other.pk).preferred_coach_id, self.coach_x.pk)

    def test_second_new_order_cannot_take_the_same_coach(self):
        self.manual_order()
        self.turn_on()
        second = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=self.link.created_by, title='第二張',
            expires_at=self.link.expires_at, cart_snapshot=self.designated_cart,
        )
        self.assertEqual(self.checkout().status_code, 200)
        response = self.checkout(second)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(Reservation.objects.filter(preferred_coach=self.coach_x).count(), 1)

    def test_menu_and_hold_use_the_same_rule(self):
        self.manual_order()
        hold = lambda: self.create_link(hold_capacity=True, cart=self.designated_cart)  # noqa: E731
        self.assertEqual(hold().status_code, 409)
        self.turn_on()
        response = hold()
        self.assertEqual(response.status_code, 201, response.data)
        link = StaffBookingLink.objects.get(pk=response.data['id'])
        self.assertEqual(self.checkout(link).status_code, 200)

    def test_coach_list_marks_yieldable_for_staff_only(self):
        self.manual_order()
        base = {
            'resort': self.resort.name, 'courseType': self.kind.pk, 'courseTemplate': self.template.pk,
            'abilityLevel': 'no_exp', 'timeSlot': CourseSession.objects.get().pk,
            'courseDates': self.day.isoformat(), 'language': 'zh', 'campus_id': self.campus.pk,
        }
        url = '/booking/snowland/api/coaches/'

        def listed(api, **extra):
            response = api.get(url, {**base, **extra})
            self.assertEqual(response.status_code, 200, response.data)
            return {row['pk']: row for row in response.data['coach_list']}

        link = {'staff_link': str(self.link.token)}
        prepare = {'staff_prepare': '1'}
        # Off: coach X is occupied for everyone, including a link and staff preparing a new link.
        for api, extra in ((APIClient(), link), (self.api_for(self.hq), link), (self.api_for(self.hq), prepare)):
            self.assertNotIn(self.coach_x.pk, listed(api, **extra))
        self.turn_on()
        # A customer on the link sees the coach but no sign of another order. Staff see the marker.
        self.assertNotIn('coach_yield', listed(APIClient(), **link)[self.coach_x.pk])
        self.assertTrue(listed(self.api_for(self.hq), **link)[self.coach_x.pk]['coach_yield'])
        self.assertTrue(listed(self.api_for(self.hq), **prepare)[self.coach_x.pk]['coach_yield'])
        # Ordinary visitors, and customers who only claim to be preparing, stay strict.
        self.assertNotIn(self.coach_x.pk, listed(APIClient()))
        self.assertNotIn(self.coach_x.pk, listed(APIClient(), **prepare))
        self.assertNotIn(self.coach_x.pk, listed(self.api_for(self.member), **prepare))


@skipUnlessDBFeature('has_select_for_update')
class CoachYieldConcurrencyTests(CoachYieldFixture, TransactionTestCase):
    def test_two_new_orders_race_for_one_coach(self):
        self.manual_order()
        self.turn_on()
        second = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=self.link.created_by, title='第二張',
            expires_at=self.link.expires_at, cart_snapshot=self.designated_cart,
        )
        payloads = [self.use_link(self.link), self.use_link(second)]
        barrier = Barrier(2)

        def submit(payload):
            try:
                barrier.wait(timeout=10)
                return self.api_for(self.member).post(self.checkout_url, payload, format='json').status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted(pool.map(submit, payloads))
        self.assertEqual(codes, [200, 409])
        self.assertEqual(Reservation.objects.filter(preferred_coach=self.coach_x, is_preferred_coach=True).count(), 1)
        self.assertEqual(self.fresh().status, 'manual_assignment_needed')
        self.assertEqual(OrderRevision.objects.filter(group=self.manual.group, reason=REVISION_REASON).count(), 1)


class CoachYieldRound2Tests(CoachYieldFixture, TestCase):
    def confirm_paid(self, group_id):
        from booking.capacity import record_paid_capacity_conflict

        group = ReservationGroup.objects.get(pk=group_id)
        record_paid_capacity_conflict(group, group.payments.get(), user=self.hq)

    def test_displaced_order_gets_no_payment_info_once_the_new_order_is_paid(self):
        original = self.manual_order()
        # The old lesson's template can only be taught by coach X, so once the new order pays X it has no coach pool.
        old_template = type(self.template).objects.get(pk=self.template.pk)
        old_template.pk = None
        old_template._state.adding = True
        old_template.name = 'Old lesson with one qualified coach'
        old_template.save(force_insert=True)
        old_template.allowed_coaches.set([self.coach_x])
        Reservation.objects.filter(pk=original.pk).update(course_template=old_template)
        Booking.objects.filter(reservation=original).update(course_template=old_template)
        self.turn_on()
        api = self.api_for(self.member)

        def payment_info():
            return api.get('/booking/snowland/api/payment-info/', {'reservation_group': original.group_id})

        checkout = self.checkout()
        self.assertEqual(checkout.status_code, 200, checkout.data)
        self.assertEqual(payment_info().status_code, 200)
        new_group_id = checkout.data['reservation_group_ids'][0]
        self.assertEqual(Payment.objects.filter(reservation_group_id=new_group_id, status='unpaid').update(status='paid'), 1)
        self.confirm_paid(new_group_id)
        result = payment_info()
        self.assertNotEqual(result.status_code, 200, result.data)
        self.assertFalse(result.data.get('requires_payment', False), result.data)

    def test_a_lesson_staff_rescheduled_is_no_longer_exempt(self):
        from booking.coach_yield import displaced_reservation_ids

        manual = self.manual_order()
        self.turn_on()
        self.assertEqual(self.checkout().status_code, 200)
        self.assertEqual(displaced_reservation_ids(manual.group), {manual.pk})
        Reservation.objects.filter(pk=manual.pk).update(status='manually_assigned', preferred_coach=self.helper)
        self.assertEqual(displaced_reservation_ids(manual.group), set())

    def test_coach_who_once_saw_the_full_schedule_is_never_displaced(self):
        # Visibility is not recorded over time; a coach with a login could have seen it, so block.
        user = self.hq.__class__.objects.create_user(username='coach-x-login', password='x')
        Coach.objects.filter(pk=self.coach_x.pk).update(user=user, schedule_visibility='full')
        self.manual_order()
        Coach.objects.filter(pk=self.coach_x.pk).update(schedule_visibility='fourteen_days')
        self.turn_on()
        response = self.checkout()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertUntouched()
        self.assertEqual(yieldable_reservation_ids({self.coach_x.pk}), set())

    def test_ordinary_manual_item_does_not_block_a_qualified_designated_yield(self):
        from copy import deepcopy

        resort = type(self.resort).objects.create(
            name='manual-resort', display_name='Manual Resort', client=self.tenant, auto_scheduling_enabled=False,
        )
        self.campus.resorts.add(resort)
        self.template.resorts.add(resort)
        pricing = type(self.pricing).objects.get(pk=self.pricing.pk)
        pricing.pk = None
        pricing._state.adding = True
        pricing.resort = resort
        pricing.save(force_insert=True)
        pricing.templates.add(self.template)
        item = deepcopy(self.cart[0])
        item.update(id='second-group', resort=resort.name, resortName=resort.display_name)
        self.link.cart_snapshot = [*self.designated_cart, item]
        self.link.save(update_fields=['cart_snapshot'])
        manual = self.manual_order()
        self.turn_on()
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.fresh().status, 'manual_assignment_needed')
        self.assertEqual(Reservation.objects.get(resort=resort).status, 'created')

    def test_other_day_manual_item_with_the_same_coach_does_not_fail_the_cart(self):
        from copy import deepcopy

        resort = type(self.resort).objects.create(
            name='manual-resort', display_name='Manual Resort', client=self.tenant, auto_scheduling_enabled=False,
        )
        self.campus.resorts.add(resort)
        self.template.resorts.add(resort)
        pricing = type(self.pricing).objects.get(pk=self.pricing.pk)
        pricing.pk = None
        pricing._state.adding = True
        pricing.resort = resort
        pricing.save(force_insert=True)
        pricing.templates.add(self.template)
        item = deepcopy(self.designated_cart[0])
        other_day = self.day + timedelta(days=1)
        item.update(id='second-group', resort=resort.name, resortName=resort.display_name)
        item['courses'] = [{**item['courses'][0], 'date': other_day.isoformat()}]
        self.link.cart_snapshot = [*self.designated_cart, item]
        self.link.save(update_fields=['cart_snapshot'])
        self.manual_order()
        self.turn_on()
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.fresh().status, 'manual_assignment_needed')
        self.assertEqual(Reservation.objects.get(resort=resort).status, 'created')


class CoachYieldMarkerTests(CoachYieldFixture, TestCase):
    """Round 4: the paid new order marks the displaced reservation; payment pages read only the mark."""

    def displaced_flow(self, *, extra_scheduled_item=False, recheck=True):
        original = self.manual_order()
        if extra_scheduled_item:
            other = Reservation.objects.create(
                group=original.group, resort=self.resort, course_template=self.template, course_type=self.kind,
                course_fee=1000, total_fee=1000, payment_amount=1000, number_of_people=1,
                status='manually_assigned', preferred_coach=self.helper,
            )
            Booking.objects.create(
                reservation=other, date=self.day + timedelta(days=9), start_time=time(9), end_time=time(10),
                is_scheduled=True, fee_snapshot={'course': 1000},
            )
        self.setting.settings = {'staff_link_coach_yield_enabled': True}
        if not recheck:
            self.setting.settings['booking_capacity_recheck_enabled'] = False
        self.setting.save(update_fields=['settings'])
        response = self.checkout()
        self.assertEqual(response.status_code, 200, response.data)
        return original, response.data['reservation_group_ids'][0]

    def info(self, original):
        return self.api_for(self.member).get('/booking/snowland/api/payment-info/', {'reservation_group': original.group_id})

    def pay(self, group_id):
        from booking.capacity import record_paid_capacity_conflict

        Payment.objects.filter(reservation_group_id=group_id, status='unpaid').update(status='paid')
        group = ReservationGroup.objects.get(pk=group_id)
        record_paid_capacity_conflict(group, group.payments.get(), user=self.hq)

    def test_unpaid_new_order_leaves_the_old_order_alone(self):
        original, _ = self.displaced_flow(recheck=False)
        self.assertEqual(self.info(original).status_code, 200)
        self.assertFalse(self.fresh().coach_slot_lapsed)

    def test_paid_new_order_marks_old_order_with_backup_coach_and_recheck_off(self):
        original, new_group = self.displaced_flow(recheck=False)
        self.pay(new_group)
        self.assertTrue(self.fresh().coach_slot_lapsed)
        result = self.info(original)
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['code'], 'slot_full_at_payment')
        self.assertTrue(LogEntry.objects.filter(object_id=str(original.group_id), change_message__startswith='指定教練名額已失效').exists())

    def test_old_order_with_another_scheduled_item_is_still_blocked(self):
        original, new_group = self.displaced_flow(extra_scheduled_item=True)
        self.assertEqual(self.info(original).status_code, 200)
        self.pay(new_group)
        self.assertEqual(self.info(original).status_code, 409)

    def test_another_link_holding_only_the_place_does_not_hide_the_mark(self):
        third = Coach.objects.create(client=self.tenant, name='第三教練', languages=['zh'], availability_status='active')
        third.campuses.add(self.campus)
        CoachResort.objects.create(coach=third, resort=self.resort)
        CoachCourseLevel.objects.create(coach=third, course_type=self.kind, ability_levels=['no_exp'])
        self.take_hold(cart=self.cart_for(self.day))
        original, new_group = self.displaced_flow()
        self.assertEqual(self.info(original).status_code, 200)
        self.assertFalse(self.fresh().coach_slot_lapsed)
        self.pay(new_group)
        self.assertEqual(self.info(original).status_code, 409)

    def test_staff_placing_the_lesson_again_ends_the_block(self):
        original, new_group = self.displaced_flow()
        self.pay(new_group)
        Reservation.objects.filter(pk=original.pk).update(status='manually_assigned', preferred_coach=self.helper)
        Booking.objects.filter(reservation=original).update(is_scheduled=True)
        self.assertEqual(self.info(original).status_code, 200)
