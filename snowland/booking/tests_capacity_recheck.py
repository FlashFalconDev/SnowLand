from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from API.admin_serializers import CampusManagerOrderSerializer
from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseSession, CourseTemplate, CourseType
from . import tests_advanced_booking_scope, tests_tenant_gateway, views
from .capacity import PAID_CAPACITY_REVISION_REASON, Slot, capacity_payment_hold, occupied_count
from .schedule_publication import movable_assignments
from .staff_link_holds import hold_conflicts
from .models import Booking, BookingClosure, MemberDetail, OrderRevision, Payment, Reservation, ReservationGroup, StaffBookingLink


class CapacityRecheckTests(TestCase):
    no_default_coach = True

    def setUp(self):
        tests_advanced_booking_scope.AdvancedBookingScopeTests.setUp(self)
        self.submit_url = '/booking/snowland/api/create-reservation/'
        self.lesson = self.payload['cart'][0]['courses'][0]
        self.day = date.fromisoformat(self.lesson['date'])
        self.slot = Slot(self.private_template, self.day, time(9), time(13))
        self.session = CourseSession.objects.create(
            template=self.private_template, start_time=self.slot.start_time, end_time=self.slot.end_time,
        )
        self.user = User.objects.get(username='pricing-member')
        self.credentials = {'MerchantID': 'A-merchant', 'HashKey': 'K' * 32, 'HashIV': 'I' * 16}

    def set_limit(self, coaches):
        # A private slot is bounded by free qualified coaches, not by max_capacity.
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        for index in range(coaches):
            self.coach(f'QA 池 {index}')

    def opt_out(self):
        ModuleSetting.objects.create(
            client=self.client_record,
            module=ModuleInfo.objects.create(module_sid='booking', module_name='預約'),
            settings={'booking_capacity_recheck_enabled': False},
        )

    def create_booking(self, *, template=None, group=None, status='created', **booking_fields):
        template = template or self.private_template
        group = group or ReservationGroup.objects.create(client=self.client_record, campus=self.campus, user=self.user)
        reservation = Reservation.objects.create(
            group=group, resort=self.resort, course_template=template,
            course_type=template.course_type, course_fee=1000, number_of_people=4, status=status,
        )
        return self.add_lesson(reservation, **booking_fields)

    def add_lesson(self, reservation, **fields):
        return Booking.objects.create(reservation=reservation, **{
            'date': self.day, 'start_time': self.slot.start_time, 'end_time': self.slot.end_time, **fields,
        })

    def sessions(self, **params):
        return self.api.get('/booking/snowland/api/course-sessions/', {
            'template_id': self.private_template.pk, 'date': self.day.isoformat(), 'resort': self.resort.name, **params,
        })

    def dates(self, **params):
        return self.api.get(f'/booking/snowland/api/course-templates/{self.private_template.pk}/available-dates/', {
            'month': self.day.strftime('%Y-%m'), 'resort': self.resort.name, **params,
        }).data

    def coach(self, name, *, status='active'):
        coach = Coach.objects.create(client=self.client_record, name=name, languages=['zh'], availability_status=status)
        coach.campuses.add(self.campus)
        CoachResort.objects.create(coach=coach, resort=self.resort)
        CoachCourseLevel.objects.create(
            coach=coach, course_type=self.private_template.course_type, ability_levels=['no_exp'],
        )
        return coach

    def book_coach(self, coach):
        body = deepcopy(self.payload)
        body['cart'][0].update(coach=coach.pk, courses=[self.lesson])
        return self.api.post(self.submit_url, body, format='json')

    def coach_choices(self):
        return self.api.get('/booking/snowland/api/coaches/', {
            'resort': self.resort.name, 'courseTemplate': self.private_template.pk,
            'courseDates': self.day.isoformat(), 'timeSlot': self.session.pk, 'abilityLevel': 'no_exp',
        }).data

    def counts(self):
        return tuple(model.objects.count() for model in (ReservationGroup, Reservation, Booking, Payment, MemberDetail, OrderRevision))

    def payment_info(self, group):
        return self.api.get('/booking/snowland/api/payment-info/', {'reservation_group': group.pk})

    def process_payment(self, group, method):
        return self.api.post('/booking/snowland/api/process-payment/', {
            'reservation_group_id': group.pk, 'payment_type': method, 'sender_account': '12345',
        }, format='json')

    def notify(self, group, **kwargs):
        kwargs.setdefault('trade_no', f'QA-CAPACITY-{group.pk}')
        return tests_tenant_gateway.TenantGatewayTests.notify(
            self, school='snowland', order=group.pk, **kwargs,
        )

    def admin_client(self):
        admin = APIClient()
        user = User.objects.create_user('capacity-finance')
        TenantStaffMembership.objects.create(
            client=self.client_record, user=user, is_manager=True, role='hq_admin', all_campuses=True,
        )
        admin.force_authenticate(user)
        return admin

    def legacy_checkout(self, **changes):
        return self.api.post('/booking/api/create_reservation/', {
            'tunnel': 'super_schedule',
            'courses': [{
                'resort': self.resort.name, 'courseType': self.private_template.course_type_id,
                'booking': [{'timeSlot': self.private_template.pk, 'date': self.day.isoformat(), 'course': '私人課'}],
                'peopleCount': 2, 'language': '中文', 'abilityLevel': 'no_exp', **changes,
            }],
        }, format='json')

    def test_display_matches_original_count_and_response(self):
        # The sibling per-person template shares the pool, so one more coach than the old count of 6.
        self.set_limit(7)
        live = self.create_booking(course_template=self.per_person_template)
        self.add_lesson(live.reservation)
        for _ in range(4):
            self.create_booking()
        self.create_booking(status='cancelled')
        self.create_booking(status='deleted')
        self.create_booking(is_deleted=True)
        archived = self.create_booking()
        ReservationGroup.objects.filter(pk=archived.reservation.group_id).update(is_deleted=True)
        deleted = self.create_booking()
        Reservation.objects.filter(pk=deleted.reservation_id).update(is_deleted=True)
        self.create_booking(template=self.per_person_template)
        self.create_booking(date=self.day + timedelta(days=1))
        self.create_booking(start_time=time(13), end_time=time(17))
        self.create_booking(start_time=time(14), end_time=time(18))
        foreign = Client.objects.create(name='Other', internal_code='other')
        kind = CourseType.objects.create(category=CourseCategory.objects.create(client=foreign, name='Other'), name='Other')
        foreign_template = CourseTemplate.objects.create(course_type=kind, name='Other', duration_hours=4)
        foreign_group = ReservationGroup.objects.create(client=foreign)
        self.create_booking(group=foreign_group, template=foreign_template)
        self.opt_out()
        for expected_count in (5, 6):
            with self.subTest(expected_count=expected_count):
                old_count = Reservation.objects.live().filter(
                    course_template=self.private_template, bookings__is_deleted=False, bookings__date=self.day,
                    bookings__start_time=self.slot.start_time, bookings__end_time=self.slot.end_time,
                ).exclude(status__in=['cancelled', 'deleted']).values('pk').distinct().count()
                self.assertEqual(old_count, expected_count)
                self.assertEqual(occupied_count(self.slot), old_count)
                self.assertEqual(self.sessions().data, [{
                    'id': self.session.pk, 'template_id': self.private_template.pk,
                    'start_time': '09:00', 'end_time': '13:00', 'is_active': True,
                    'is_full': old_count >= 6, 'shared_class': None,
                    'is_closed': False, 'closed_reason_zh': '',
                    **({'unavailable_reason_zh': f'所選的 {self.day} 09:00–13:00 目前沒有可用教練，請改選其他日期或時段。'}
                       if old_count >= 6 else {}),
                }])
                self.create_booking()
        self.assertFalse(self.sessions(date='').data[0]['is_full'])

    def test_specified_pending_coach_is_blocked_across_entry_points_without_closing_template(self):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        first = self.coach('QA 指定', status='passive')
        other = self.coach('QA 同模板')
        result = self.book_coach(first)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(result.data['pending_coach_confirmation'])
        booking = Booking.objects.get()
        self.assertTrue(booking.is_scheduled)
        self.assertEqual(booking.reservation.preferred_coach_id, first.pk)

        choices = self.coach_choices()
        self.assertEqual([coach['pk'] for coach in choices['coach_list']], [other.pk])
        self.assertIn('占用', choices['unavailable_reason_zh'])
        self.assertIn(str(self.day), self.dates()['available_dates'])
        self.assertFalse(self.sessions().data[0]['is_full'])
        self.assertNotIn(str(self.day), self.dates(coach_id=first.pk)['available_dates'])
        self.assertTrue(self.sessions(coach_id=first.pk).data[0]['is_coach_occupied'])
        self.assertFalse(self.sessions(coach_id=other.pk).data[0].get('is_coach_occupied', False))
        for url in ('/booking/snowland/api/coach_bookings/', '/booking/api/coach_bookings/'):
            booked = self.api.get(url, {'coach_id': first.pk}).json()['booked_slots']
            self.assertEqual(booked[str(self.day)][0]['start_time'], '09:00')

        old = self.api.post('/booking/snowland/api/create_reservation/', {'courses': [{
            'coach': first.pk, 'resort': self.resort.name, 'courseType': self.private_template.course_type_id,
            'booking': [{'timeSlot': self.session.pk, 'session_id': self.session.pk, 'date': str(self.day)}],
        }]}, format='json')
        self.assertEqual(old.status_code, 409, old.content)
        self.assertEqual(old.json()['code'], 'coach_occupied')
        replay = self.book_coach(first)
        self.assertEqual(replay.status_code, 409, replay.data)
        self.assertEqual(replay.data['code'], 'coach_occupied')
        same_slot = self.book_coach(other)
        self.assertEqual(same_slot.status_code, 200, same_slot.data)
        self.assertFalse(same_slot.data['scheduling_failed'])

    def test_cross_template_hard_occupancy_survives_both_opt_outs(self):
        coach = self.coach('QA 跨模板')
        self.opt_out()
        for assignment_status in ('manually_assigned', 'pending_coach_confirmation', 'form_filled', 'completed'):
            with self.subTest(assignment_status=assignment_status):
                self.assertFalse(self.resort.auto_scheduling_enabled)
                booking = self.create_booking(template=self.per_person_template, status=assignment_status,
                                              start_time=time(12), end_time=time(16), is_scheduled=True)
                Reservation.objects.filter(pk=booking.reservation_id).update(preferred_coach=coach, is_preferred_coach=False)
                result = self.book_coach(coach)
                self.assertEqual(result.status_code, 409, result.data)
                self.assertEqual(result.data['conflicts'][0]['code'], 'coach_occupied')
                self.assertTrue(self.sessions(coach_id=coach.pk).data[0]['is_coach_occupied'])
                booking.reservation.delete()
        result = self.book_coach(coach)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(Booking.objects.live().get().is_scheduled)
        self.assertEqual(self.book_coach(coach).data['code'], 'coach_occupied')

    def test_unpublished_assignment_blocks_picker_staff_hold_and_checkout(self):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        coach = self.coach('QA 已排課教練')
        other = self.coach('QA 尚有空教練')
        self.day = timezone.localdate() + timedelta(days=25)
        self.lesson['date'] = self.day.isoformat()
        booking = self.create_booking(template=self.per_person_template, status='auto_assigned', is_scheduled=True)
        Reservation.objects.filter(pk=booking.reservation_id).update(
            preferred_coach=coach, assignment_unpublished_until=timezone.now() + timedelta(days=10),
        )
        self.assertTrue(movable_assignments().filter(pk=booking.reservation_id).exists())
        choices = self.coach_choices()
        self.assertEqual([item['pk'] for item in choices['coach_list']], [other.pk])
        self.assertIn('占用', choices['unavailable_reason_zh'])
        slot = Slot(self.private_template, self.day, time(9), time(13))
        hold_reasons = hold_conflicts(self.client_record, [(slot, self.resort.name, coach.pk)])
        self.assertEqual([reason.code for reason in hold_reasons], ['coach_occupied'])
        result = self.book_coach(coach)
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['code'], 'coach_occupied')
        ordinary = deepcopy(self.payload)
        ordinary['cart'][0]['courses'] = [self.lesson]
        result = self.api.post(self.submit_url, ordinary, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(result.data['scheduling_failed'])
        self.assertEqual(
            Reservation.objects.get(group_id__in=result.data['reservation_group_ids']).preferred_coach_id,
            other.pk,
        )
        booking.refresh_from_db()
        self.assertTrue(booking.is_scheduled)
        self.assertEqual(booking.reservation.preferred_coach_id, coach.pk)
        self.assertEqual(booking.reservation.status, 'auto_assigned')

    def test_started_slot_is_rejected_at_start_and_available_one_minute_before(self):
        self.set_limit(1)
        start = timezone.make_aware(datetime.combine(self.day, time(9)))
        with patch('django.utils.timezone.now', return_value=start):
            self.assertTrue(self.sessions().data[0]['is_closed'])
            self.assertEqual(self.dates()['unavailable_dates'][str(self.day)]['code'], 'started')
            for url in (self.submit_url, self.url):
                result = self.api.post(url, self.payload, format='json')
                self.assertEqual(result.status_code, 409, result.data)
                self.assertEqual(result.data['code'], 'slot_started')
            self.assertFalse(ReservationGroup.objects.exists())
        with patch('django.utils.timezone.now', return_value=start - timedelta(minutes=1)):
            self.assertIn(str(self.day), self.dates()['available_dates'])
            result = self.api.post(self.submit_url, self.payload, format='json')
            self.assertEqual(result.status_code, 200, result.data)

    def test_calendar_requires_an_open_slot_with_remaining_capacity(self):
        self.set_limit(1)
        self.create_booking()
        result = self.dates()
        self.assertNotIn(str(self.day), result['available_dates'])
        self.assertEqual(result['unavailable_dates'][str(self.day)]['code'], 'full')
        CourseSession.objects.create(template=self.private_template, start_time=time(13), end_time=time(17))
        self.assertIn(str(self.day), self.dates()['available_dates'])

    def test_calendar_reports_only_the_first_reason_when_slots_are_blocked_differently(self):
        # The date legend explains the shown label only; it must not claim the whole day.
        self.set_limit(1)
        self.create_booking()
        CourseSession.objects.create(template=self.private_template, start_time=time(13), end_time=time(17))

        def close(start, end):
            return BookingClosure.objects.create(
                client=self.client_record, resort=self.resort, date_from=self.day, date_to=self.day,
                start_time=start, end_time=end,
            )

        def shown_code():
            result = self.dates()
            self.assertNotIn(str(self.day), result['available_dates'])
            return result['unavailable_dates'][str(self.day)]['code']

        later = close(time(13), time(17))
        self.assertEqual(shown_code(), 'full')  # morning full, afternoon closed
        later.delete()
        close(time(9), time(13))
        self.add_lesson(self.create_booking(start_time=time(13), end_time=time(17)).reservation,
                        date=self.day + timedelta(days=1))
        self.assertEqual(shown_code(), 'closed')  # morning closed and full, afternoon full

    def test_legacy_page_uses_school_in_url_and_checkout_rejects_stale_session(self):
        self.api.force_login(self.user)
        page = self.api.get('/booking/snowland/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'api/course-sessions/')
        self.assertEqual(self.api.get('/booking/no-such-school/').status_code, 404)
        body = deepcopy(self.payload)
        body['cart'][0]['courses'][0]['timeSlotStart'] = '09:01'
        result = self.api.post(self.submit_url, body, format='json')
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['code'], 'slot_closed')
        self.assertFalse(ReservationGroup.objects.exists())

    def test_available_slot_then_full_slot_for_both_checkout_routes(self):
        self.set_limit(1)
        response = self.api.post(self.submit_url, self.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        before = self.counts()
        for url in (self.submit_url, self.url):
            with self.subTest(url=url):
                response = self.api.post(url, self.payload, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['code'], 'slot_full')
                self.assertIn(f'{self.day} 09:00–13:00', response.data['message'])
                self.assertEqual(response.data['conflicts'][0]['code'], 'full')
                self.assertIn('沒有可用教練', response.data['message'])
                self.assertEqual(self.counts(), before)

    def test_opt_out_allows_checkout_and_payment_while_display_stays_full(self):
        self.set_limit(1)
        self.create_booking()
        self.opt_out()
        self.assertTrue(self.sessions().data[0]['is_full'])
        response = self.api.post(self.submit_url, self.payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        group = ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])
        self.assertEqual(self.payment_info(group).status_code, 200)
        self.assertEqual(self.process_payment(group, 'bank_transfer').status_code, 200)

    def test_mixed_templates_reject_the_whole_cart(self):
        self.set_limit(1)
        body = deepcopy(self.payload)
        body['cart'][0]['courses'][1].update(courseTemplateId=self.per_person_template.pk)
        self.create_booking(template=self.per_person_template, date=self.day + timedelta(days=1))
        before = self.counts()
        for url in (self.submit_url, self.url):
            response = self.api.post(url, body, format='json')
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual([slot['template_id'] for slot in response.data['conflicts']], [self.per_person_template.pk])
            self.assertEqual(self.counts(), before)

    def test_batch_that_would_exceed_capacity_is_rejected_before_creating_any_row(self):
        self.set_limit(1)
        body = deepcopy(self.payload)
        body['cart'] = [{**body['cart'][0], 'courses': [self.lesson]} for _ in range(2)]
        for url in (self.submit_url, self.url):
            response = self.api.post(url, body, format='json')
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data['conflicts'][0]['code'], 'full')
            self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0))

    def test_checkout_rejects_duplicate_lessons_in_one_group_before_creating_rows(self):
        self.set_limit(2)
        body = deepcopy(self.payload)
        body['cart'][0]['courses'] = [self.lesson, self.lesson]
        for url in (self.url, self.submit_url):
            response = self.api.post(url, body, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0))

    def test_checkout_still_counts_the_same_lesson_once_per_group(self):
        self.set_limit(2)
        body = deepcopy(self.payload)
        body['cart'] = [{**body['cart'][0], 'courses': [self.lesson]} for _ in range(2)]
        response = self.api.post(self.submit_url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Reservation.objects.count(), 2)
        self.assertEqual(Booking.objects.count(), 2)
        self.assertEqual(occupied_count(self.slot), 2)

    def test_staff_selected_full_slot_does_not_consume_link(self):
        self.set_limit(1)
        self.create_booking()
        link = StaffBookingLink.objects.create(
            client=self.client_record, campus=self.campus, created_by=self.user, title='代客測試',
            expires_at=timezone.now() + timedelta(days=1),
        )
        before = self.counts()
        response = self.api.post(self.submit_url, {**self.payload, 'staff_link': str(link.token)}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        link.refresh_from_db()
        self.assertIsNone(link.used_at)
        self.assertEqual(self.counts(), before)

    def test_legacy_checkout_rechecks_before_creating_any_rows(self):
        self.set_limit(1)
        self.create_booking()
        before = self.counts()
        response = self.legacy_checkout()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['code'], 'slot_full')
        self.assertEqual(self.counts(), before)

    def test_legacy_checkout_preserves_order_data_and_creates_each_time_segment(self):
        self.set_limit(2)
        resolve_slot = views.legacy_course_slot

        def split_slot(slot_id):
            slot = resolve_slot(slot_id)
            slot.main_time = '09:00-13:00 / 14:00-18:00'
            return slot

        def create_and_snapshot():
            response = self.legacy_checkout()
            self.assertEqual(response.status_code, 200, response.content)
            group = ReservationGroup.objects.get(pk=response.json()['group_id'])
            payment = group.payments.get()
            reservation = group.reservations.get()
            return {
                'group': (group.user_id, group.client_id, group.campus_id),
                'payment': (payment.status, payment.payment_method, payment.DataJSON),
                'reservation': (reservation.course_type_id, reservation.course_template_id, reservation.resort_id,
                                reservation.status, reservation.language, reservation.number_of_people,
                                reservation.course_fee, reservation.total_fee),
                'bookings': list(reservation.bookings.order_by('start_time').values_list(
                    'course_template_id', 'course_type', 'course_name', 'date', 'start_time', 'end_time', 'is_scheduled',
                )),
            }

        with patch('booking.views.legacy_course_slot', side_effect=split_slot), patch(
            'booking.views.assign_coachs', return_value=(True, {}),
        ):
            checked = create_and_snapshot()
            self.opt_out()
            self.assertEqual(checked, create_and_snapshot())
        self.assertEqual(checked['group'], (self.user.pk, self.client_record.pk, None))
        self.assertEqual(checked['reservation'][1], None)
        self.assertEqual(checked['bookings'], [
            (self.private_template.pk, '私人課', self.private_template.name, self.day, time(9), time(13), False),
            (self.private_template.pk, '私人課', self.private_template.name, self.day, time(14), time(18), False),
        ])

    def test_legacy_invalid_slot_keeps_original_error_and_rolls_back(self):
        response = self.legacy_checkout(booking=[{'timeSlot': 99999, 'date': self.day.isoformat()}])
        self.assertEqual(response.status_code, 500, response.content)
        self.assertEqual(response.json()['error'], '無效的時段ID: 99999')
        self.assertEqual(self.counts(), (0, 0, 0, 0, 0, 0))

    def test_payment_excludes_own_reservations_and_preserves_the_limit_boundary(self):
        self.set_limit(1)
        reservation = self.create_booking().reservation
        group = reservation.group
        self.add_lesson(reservation)
        self.assertTrue(self.sessions().data[0]['is_full'])
        self.assertEqual(occupied_count(self.slot, exclude_group_id=group.pk), 0)
        payment = Payment.objects.create(reservation_group=group)
        self.assertEqual(self.payment_info(group).status_code, 200)
        response = self.process_payment(group, 'bank_transfer')
        self.assertEqual(response.status_code, 200, response.data)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'pending')

    def test_full_slot_holds_payment_info_card_form_and_transfer(self):
        self.set_limit(1)
        self.create_booking()
        group = self.create_booking().reservation.group
        self.assertEqual(self.payment_info(group).data['code'], 'slot_full_at_payment')
        payment = Payment.objects.create(reservation_group=group)
        with patch('booking.api_views.neweb_pay_request') as form:
            for response in (
                self.payment_info(group), self.process_payment(group, 'newebpay'),
                self.process_payment(group, 'bank_transfer'),
            ):
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['code'], 'slot_full_at_payment')
                self.assertFalse(response.data['requires_payment'])
                self.assertIn('客服', response.data['message'])
            form.assert_not_called()
        payment.refresh_from_db()
        group.refresh_from_db()
        self.assertEqual(payment.status, 'unpaid')
        self.assertFalse(group.newebpay_form_issued)

    def test_paid_order_does_not_recheck(self):
        self.set_limit(1)
        group = self.create_booking().reservation.group
        Payment.objects.create(reservation_group=group, status='paid')
        self.create_booking()
        with patch('booking.capacity.group_capacity_conflicts') as capacity:
            self.assertEqual(self.payment_info(group).data['payment_status'], 'paid')
            self.assertEqual(self.process_payment(group, 'bank_transfer').status_code, 400)
            capacity.assert_not_called()

    def test_only_the_seventh_unpaid_group_is_blocked(self):
        self.set_limit(6)
        groups = [self.create_booking().reservation.group for _ in range(7)]
        for group in groups:
            Payment.objects.create(reservation_group=group)
        self.assertEqual([self.payment_info(group).status_code for group in groups], [200] * 6 + [409])
        self.assertEqual([self.process_payment(group, 'bank_transfer').status_code for group in groups], [200] * 6 + [409])

    def test_six_paid_groups_block_even_an_earlier_unpaid_group(self):
        self.set_limit(6)
        unpaid = self.create_booking().reservation.group
        for _ in range(6):
            reservation = self.create_booking().reservation
            self.add_lesson(reservation)
            Payment.objects.create(reservation_group=reservation.group, status='paid')
        Payment.objects.create(reservation_group=unpaid)
        self.assertEqual(occupied_count(self.slot, exclude_group_id=unpaid.pk), 6)
        self.assertEqual(self.payment_info(unpaid).data['code'], 'slot_full_at_payment')
        self.assertEqual(self.process_payment(unpaid, 'bank_transfer').data['code'], 'slot_full_at_payment')

    def test_pending_transfer_keeps_pending_status_without_a_capacity_hold(self):
        self.set_limit(1)
        self.create_booking()
        group = self.create_booking().reservation.group
        payment = Payment.objects.create(reservation_group=group, status='pending', payment_method='TT')
        response = self.payment_info(group)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['payment_status'], 'pending')
        self.assertEqual(self.process_payment(group, 'bank_transfer').status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'pending')

    def test_scheduled_groups_bypass_capacity_but_keep_pending_coach_hold(self):
        self.set_limit(1)
        self.create_booking()
        for status, scheduled in [('created', True), ('manually_assigned', False), ('pending_coach_confirmation', False)]:
            with self.subTest(status=status, scheduled=scheduled):
                group = self.create_booking(status=status, is_scheduled=scheduled).reservation.group
                payment = Payment.objects.create(reservation_group=group)
                self.assertEqual(capacity_payment_hold(group, payment), (None, None))
                response = self.payment_info(group)
                if status == 'pending_coach_confirmation':
                    self.assertEqual(response.data['payment_status'], 'pending_coach_approval')
                else:
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual(self.process_payment(group, 'bank_transfer').status_code, 200)

    def test_admin_can_change_card_payment_and_reissue_guest_link_for_a_full_slot(self):
        self.set_limit(1)
        self.create_booking()
        group = ReservationGroup.objects.create(client=self.client_record, campus=self.campus)
        self.create_booking(group=group)
        payment = Payment.objects.create(reservation_group=group)
        self.assertEqual(capacity_payment_hold(group, payment)[1], 'slot_full_at_payment')
        admin = self.admin_client()
        path = f'/api/admin/snowland/orders/{group.pk}'
        response = admin.get(f'{path}/card-payment/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['can_change'])
        response = admin.put(f'{path}/card-payment/', {'enabled': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        group.refresh_from_db()
        self.assertFalse(group.newebpay_override)
        response = admin.get(f'{path}/payment-link/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(f'reservation_group={group.pk}', response.data['data']['path'])

    def test_full_signed_callback_keeps_payment_and_marks_conflict_only_once(self):
        self.set_limit(1)
        group = self.create_booking(status='manually_assigned', is_scheduled=True).reservation.group
        payment = Payment.objects.create(reservation_group=group, DataJSON={'original': 'keep'})
        other = self.create_booking().reservation.group
        Payment.objects.create(reservation_group=other, status='paid')
        self.assertEqual(self.notify(group, signature='BAD').status_code, 400)
        self.assertEqual(self.notify(group, amount=999, trade_no='QA-CAPACITY-MISMATCH').status_code, 409)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'unpaid')
        self.assertEqual(self.notify(group).status_code, 200)
        payment.refresh_from_db()
        marker = payment.DataJSON['capacity_conflict']
        self.assertEqual(payment.status, 'paid')
        self.assertEqual(payment.DataJSON['original'], 'keep')
        self.assertIn('detected_at', marker)
        self.assertEqual(marker['conflicts'][0]['date'], self.day.isoformat())
        self.assertEqual(marker['conflicts'][0]['code'], 'full')
        self.assertEqual(self.notify(group).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.DataJSON['capacity_conflict'], marker)
        self.assertEqual(list(group.revisions.values_list('reason', flat=True)), [PAID_CAPACITY_REVISION_REASON])
        self.assertEqual(group.reservations.get().status, 'manually_assigned')
        self.assertTrue(group.reservations.get().bookings.get().is_scheduled)

    def test_signed_callback_with_capacity_has_no_marker(self):
        self.set_limit(1)
        self.create_booking()
        group = self.create_booking().reservation.group
        payment = Payment.objects.create(reservation_group=group)
        other = self.create_booking().reservation.group
        Payment.objects.create(reservation_group=other)
        self.assertEqual(self.notify(group).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'paid')
        self.assertNotIn('capacity_conflict', payment.DataJSON)
        self.assertFalse(group.revisions.exists())

    def test_only_the_seventh_paid_callback_is_marked(self):
        self.set_limit(6)
        payments = [Payment.objects.create(reservation_group=self.create_booking().reservation.group) for _ in range(7)]
        for index, payment in enumerate(payments):
            self.assertEqual(self.notify(payment.reservation_group).status_code, 200)
            payment.refresh_from_db()
            self.assertEqual(payment.status, 'paid')
            self.assertEqual('capacity_conflict' in payment.DataJSON, index == 6)
        self.assertEqual(payments[-1].DataJSON['capacity_conflict']['conflicts'][0]['code'], 'full')

    def test_paid_capacity_check_can_be_disabled(self):
        self.set_limit(1)
        group = self.create_booking().reservation.group
        other = self.create_booking().reservation.group
        Payment.objects.create(reservation_group=other, status='paid')
        self.opt_out()
        payment = Payment.objects.create(reservation_group=group)
        self.assertEqual(self.notify(group).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'paid')
        self.assertNotIn('capacity_conflict', payment.DataJSON)
        self.assertFalse(group.revisions.exists())

    def test_bank_reconciliation_marks_capacity_conflict_visible_in_admin(self):
        self.set_limit(1)
        group = self.create_booking().reservation.group
        payment = Payment.objects.create(reservation_group=group, status='pending')
        other = self.create_booking().reservation.group
        Payment.objects.create(reservation_group=other, status='paid')
        admin = self.admin_client()
        orders = '/api/admin/snowland/orders/'
        detail = f'{orders}{group.pk}/'
        def mark_paid():
            response = admin.patch(detail, {'action': 'save', 'payment_status': 'paid'}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            payment.refresh_from_db()
            return payment.DataJSON['capacity_conflict']

        first_marker = mark_paid()
        self.assertEqual(mark_paid(), first_marker)
        data = admin.get(detail).data['data']
        self.assertEqual(data['payment_status'], 'paid')
        self.assertEqual(data['capacity_conflict']['conflicts'][0]['code'], 'full')
        self.assertEqual(group.revisions.filter(reason=PAID_CAPACITY_REVISION_REASON).count(), 1)
        row = next(order for order in admin.get(orders).data['data']['list'] if order['id'] == group.pk)
        self.assertEqual(row['capacity_conflict'], data['capacity_conflict'])

    def test_campus_serializer_handles_old_markers_and_reveals_only_visible_slot_fields(self):
        group = self.create_booking().reservation.group
        payment = Payment.objects.create(reservation_group=group, DataJSON={'capacity_conflict': {'detected_at': 'old'}})
        serializer = CampusManagerOrderSerializer()
        self.assertIsNone(serializer.get_capacity_conflict(group))
        slot = {'date': self.day.isoformat(), 'start_time': '09:00', 'end_time': '13:00',
                'template_name': self.private_template.name}
        payment.DataJSON['capacity_conflict']['conflicts'] = [
            {**slot, 'occupied': 7, 'capacity': 6, 'template_id': self.private_template.pk},
            {**slot, 'date': (self.day + timedelta(days=1)).isoformat()},
        ]
        payment.save(update_fields=['DataJSON'])
        self.assertEqual(serializer.get_capacity_conflict(group), {'conflicts': [slot]})


class PrivateCheckoutConcurrencyTests(TransactionTestCase):
    no_default_coach = True
    setUp = CapacityRecheckTests.setUp
    set_limit = CapacityRecheckTests.set_limit
    coach = CapacityRecheckTests.coach

    @skipUnlessDBFeature('has_select_for_update')
    def test_two_members_compete_for_the_last_private_group(self):
        self.set_limit(1)
        first = self.user
        second = User.objects.create_user('other-capacity-member')
        start = Barrier(2)

        def checkout(member):
            api = APIClient()
            api.force_authenticate(member)
            try:
                start.wait(timeout=10)
                return api.post(self.submit_url, self.payload, format='json').status_code
            finally:
                connections['default'].close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(checkout, [first, second])), [200, 409])
        self.assertEqual(ReservationGroup.objects.count(), 1)
        self.assertEqual(occupied_count(self.slot), 1)


class PrivateCapacityPerLessonTests(TestCase):
    no_default_coach = True
    setUp = CapacityRecheckTests.setUp
    set_limit = CapacityRecheckTests.set_limit
    create_booking = CapacityRecheckTests.create_booking
    add_lesson = CapacityRecheckTests.add_lesson
    sessions = CapacityRecheckTests.sessions
    dates = CapacityRecheckTests.dates
    coach = CapacityRecheckTests.coach
    book_coach = CapacityRecheckTests.book_coach
    coach_choices = CapacityRecheckTests.coach_choices
    legacy_checkout = CapacityRecheckTests.legacy_checkout
    """max_capacity is people per lesson; a private slot is bounded by free qualified coaches."""

    def checkout_status(self, **cart_changes):
        body = deepcopy(self.payload)
        body['cart'][0]['courses'] = [self.lesson]
        body['cart'][0].update(cart_changes)
        return self.api.post(self.submit_url, body, format='json')

    def test_more_than_six_bookings_in_one_slot_stay_bookable_while_coaches_remain(self):
        self.set_limit(9)
        for _ in range(7):
            self.create_booking()
        self.assertFalse(self.sessions().data[0]['is_full'])
        self.assertIn(str(self.day), self.dates()['available_dates'])
        for _ in range(2):
            response = self.checkout_status()
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Booking.objects.live().filter(date=self.day).count(), 9)
        full = self.checkout_status()
        self.assertEqual(full.status_code, 409, full.data)
        self.assertEqual(full.data['code'], 'slot_full')
        self.assertTrue(self.sessions().data[0]['is_full'])

    def test_people_in_one_booking_are_limited_by_max_capacity(self):
        self.set_limit(2)
        self.private_template.max_capacity = 3
        self.private_template.save(update_fields=['max_capacity'])
        too_many = self.checkout_status(
            peopleCount=4, abilityLevelCounts={'no_exp': 4}, abilityLevel='no_exp',
        )
        self.assertEqual(too_many.status_code, 400, too_many.data)
        self.assertIn('最多 3 人，您選了 4 人', str(too_many.data))
        self.assertFalse(Reservation.objects.exists())
        allowed = self.checkout_status(peopleCount=3, abilityLevelCounts={'no_exp': 3})
        self.assertEqual(allowed.status_code, 200, allowed.data)
        reasons = self.sessions(people_count=4).data[0]
        self.assertIn('最多 3 人', reasons['unavailable_reason_zh'])
        self.assertNotIn('unavailable_reason_zh', self.sessions(people_count=3).data[0])
        legacy = self.legacy_checkout(peopleCount=4)
        self.assertEqual(legacy.status_code, 400, legacy.content)
        self.assertIn('最多 3 人', legacy.json()['message'])

    def test_all_coaches_busy_reports_no_coach_not_a_count_limit(self):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        only = self.coach('QA 唯一')
        self.assertEqual(self.book_coach(only).status_code, 200)
        data = self.sessions().data[0]
        self.assertTrue(data['is_full'])
        self.assertIn('沒有可用教練', data['unavailable_reason_zh'])
        self.assertNotIn('滿額', data['unavailable_reason_zh'])
        self.assertEqual(self.dates()['unavailable_dates'][str(self.day)]['code'], 'full')
        self.assertIn('沒有可用教練', self.coach_choices()['unavailable_reason_zh'])

    def test_unspecified_coach_requests_cannot_oversell_the_qualified_pool(self):
        self.set_limit(3)
        for _ in range(2):
            self.create_booking()
        body = deepcopy(self.payload)
        body['cart'] = [{**body['cart'][0], 'courses': [self.lesson]} for _ in range(2)]
        response = self.api.post(self.submit_url, body, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'slot_full')
        self.assertEqual(self.checkout_status().status_code, 200)

    def test_unqualified_coaches_do_not_count_as_free(self):
        self.set_limit(1)
        extra = self.coach('QA 另一位')
        CoachCourseLevel.objects.filter(coach=extra).delete()
        self.create_booking()
        self.assertTrue(self.sessions().data[0]['is_full'])

    def test_coach_list_lists_free_coaches_when_six_bookings_already_exist(self):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        coaches = [self.coach(f'QA 教練 {index}') for index in range(8)]
        for _ in range(6):
            self.create_booking()
        choices = self.coach_choices()
        self.assertEqual({coach['pk'] for coach in choices['coach_list']}, {coach.pk for coach in coaches})
        self.assertEqual(choices['unavailable_reason_zh'], '')

    def test_held_slot_still_reserves_its_snapshot_coach(self):
        from .capacity import PrivateCoachAvailability

        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        held, free = self.coach('QA 保留'), self.coach('QA 空閒')
        availability = PrivateCoachAvailability(self.private_template, [self.day], self.resort.pk)
        self.assertEqual(availability.free(self.day, time(9), time(13)), 2)
        with patch('booking.capacity.held_coach_slots', return_value=iter([(held.pk, (self.day, time(9), time(13)))])):
            availability = PrivateCoachAvailability(self.private_template, [self.day], self.resort.pk)
        self.assertEqual(availability.free(self.day, time(9), time(13)), 1)
        self.assertEqual(availability.free(self.day, time(13), time(17)), 2)
        self.assertNotEqual(held.pk, free.pk)

    def test_shared_class_capacity_logic_is_unchanged(self):
        from .capacity import slot_unavailable_reasons

        template = self.private_template
        template.shared_class_enabled = True
        template.max_capacity = 4
        shared_slot = Slot(template, self.day, time(9), time(13))
        reasons = slot_unavailable_reasons(shared_slot, requested_students=5)
        self.assertEqual([reason.code for reason in reasons], ['full'])
        self.assertEqual((reasons[0].occupied, reasons[0].capacity), (0, 4))
        self.assertEqual(slot_unavailable_reasons(shared_slot, requested_students=4), [])


class PrivateCapacityReviewTests(TestCase):
    """第 1 輪審查修正：教練池共用、空池擋單、逾期釋放、去重、保留名額、同車重疊。"""
    no_default_coach = True
    setUp = CapacityRecheckTests.setUp
    set_limit = CapacityRecheckTests.set_limit
    create_booking = CapacityRecheckTests.create_booking
    add_lesson = CapacityRecheckTests.add_lesson
    sessions = CapacityRecheckTests.sessions
    coach = CapacityRecheckTests.coach
    legacy_checkout = CapacityRecheckTests.legacy_checkout

    def free(self, template=None, **kwargs):
        from .capacity import PrivateCoachAvailability

        return PrivateCoachAvailability(
            template or self.private_template, [self.day], self.resort.pk, **kwargs,
        ).free(self.day, time(9), time(13))

    def hold(self, template, snapshot, rows=1):
        from .models import StaffLinkCapacityHold

        expires = timezone.now() + timedelta(hours=1)
        link = StaffBookingLink.objects.create(
            client=self.client_record, campus=self.campus, created_by=self.user, title='保留',
            expires_at=expires, cart_snapshot=snapshot,
        )
        for _ in range(rows):
            StaffLinkCapacityHold.objects.create(
                client=self.client_record, staff_link=link, course_template=template, resort=self.resort,
                date=self.day, start_time=time(9), end_time=time(13), expires_at=expires,
            )
        return link

    def item(self, template, coach=None):
        item = {'resort': self.resort.name, 'courses': [{
            'courseTemplateId': template.pk, 'date': self.day.isoformat(),
            'timeSlotStart': '09:00', 'timeSlotEnd': '13:00',
        }]}
        return {**item, 'coach': coach.pk} if coach else item

    # 1 跨模板與可移動排課
    def test_movable_assignment_of_another_template_still_occupies_its_coach(self):
        self.set_limit(1)
        coach = Coach.objects.get()
        booking = self.create_booking(template=self.per_person_template, is_scheduled=True)
        Reservation.objects.filter(pk=booking.reservation_id).update(preferred_coach=coach)
        self.assertEqual(self.free(), 0)
        with patch('booking.schedule_publication.movable_assignments', return_value=Reservation.objects.all()):
            self.assertEqual(self.free(), 0)

    def test_coachless_bookings_and_holds_of_a_sibling_template_use_the_shared_pool(self):
        self.set_limit(3)
        self.create_booking(template=self.per_person_template)
        self.assertEqual(self.free(), 2)
        self.hold(self.per_person_template, [self.item(self.per_person_template)])
        self.assertEqual(self.free(), 1)

    # 2 空池
    def test_empty_pool_blocks_private_lessons_but_not_photography(self):
        from .capacity import PrivateCoachAvailability

        only = self.coach('QA 唯一')
        self.hold(self.private_template, [self.item(self.private_template, only)])
        self.assertEqual(self.free(), 0)
        Coach.objects.filter(pk=only.pk).update(availability_status='unavailable')
        self.assertLessEqual(self.free(), 0)
        response = self.legacy_checkout()
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['code'], 'slot_full')
        category = self.private_template.course_type.category
        category.service_type = 'photo'
        category.save(update_fields=['service_type'])
        availability = PrivateCoachAvailability(self.private_template, [self.day], self.resort.pk)
        self.assertIsNone(availability.pool)

    # 3 逾期未付款
    def test_expired_unpaid_coachless_booking_no_longer_takes_a_coach(self):
        self.set_limit(1)
        booking = self.create_booking(status='auto_assigned')
        payment = Payment.objects.create(
            reservation_group=booking.reservation.group, status='unpaid',
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.assertEqual(self.free(), 0)
        Payment.objects.filter(pk=payment.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.free(), 1)

    # 4 同一預約拆多段
    def test_one_reservation_split_into_overlapping_lessons_needs_one_coach(self):
        self.set_limit(2)
        booking = self.create_booking(start_time=time(9), end_time=time(11))
        self.add_lesson(booking.reservation, start_time=time(10), end_time=time(12))
        self.assertEqual(self.free(), 1)

    # 5 保留名額
    def test_hold_with_named_and_unnamed_rows_takes_both_coaches(self):
        self.set_limit(3)
        named = Coach.objects.order_by('pk').first()
        self.hold(self.private_template, [self.item(self.private_template, named), self.item(self.private_template)], rows=2)
        self.assertEqual(self.free(), 1)

    def test_hold_whose_snapshot_coach_left_the_pool_still_takes_a_coach(self):
        self.set_limit(2)
        left = Coach.objects.order_by('pk').first()
        self.hold(self.private_template, [self.item(self.private_template, left)])
        self.assertEqual(self.free(), 1)
        Coach.objects.filter(pk=left.pk).update(availability_status='unavailable')
        self.assertEqual(self.free(), 0)

    # 6 同車重疊
    def test_overlapping_requests_in_one_cart_share_the_pool(self):
        from .capacity import checkout_conflicts, concurrent_requests

        self.set_limit(1)
        long_slot = Slot(self.private_template, self.day, time(9), time(15), self.resort.pk)
        short_slot = Slot(self.per_person_template, self.day, time(9), time(12), self.resort.pk)
        later = Slot(self.per_person_template, self.day, time(13), time(15), self.resort.pk)
        needed = concurrent_requests({long_slot: 1, short_slot: 1, later: 1})
        self.assertEqual((needed[long_slot], needed[short_slot], needed[later]), (2, 2, 2))
        self.assertEqual(concurrent_requests({short_slot: 1, later: 1}), {short_slot: 1, later: 1})
        self.assertTrue(checkout_conflicts([long_slot, short_slot]))
        self.assertEqual(checkout_conflicts([short_slot, later]), [])
        self.coach('QA 第二位')
        self.assertEqual(checkout_conflicts([long_slot, short_slot]), [])

    # 8 人數超上限的場次不可選
    def test_session_list_marks_party_too_large_as_closed(self):
        self.set_limit(2)
        self.private_template.max_capacity = 3
        self.private_template.save(update_fields=['max_capacity'])
        data = self.sessions(people_count=4).data[0]
        self.assertTrue(data['is_closed'])
        self.assertIn('最多 3 人', data['closed_reason_zh'])
        self.assertFalse(self.sessions(people_count=3).data[0]['is_closed'])

    # 9、10 人數驗證
    def test_checkout_rejects_zero_empty_null_and_bad_people_counts(self):
        from .api_views import parse_people_count

        self.set_limit(2)
        body = deepcopy(self.payload)
        body['cart'][0]['courses'] = [self.lesson]
        for bad in (0, None, '', 'abc', -1, True):
            with self.subTest(people=bad):
                response = self.api.post(
                    '/booking/snowland/api/create-reservation/',
                    {**body, 'cart': [{**body['cart'][0], 'peopleCount': bad}]}, format='json',
                )
                self.assertEqual(response.status_code, 400, response.data)
                response = self.legacy_checkout(peopleCount=bad)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(parse_people_count({}), 1)
        self.assertEqual(parse_people_count({'peopleCount': '3'}), 3)
        self.assertFalse(Reservation.objects.exists())


class PrivateCapacityRound2Tests(TestCase):
    """第 2 輪審查修正：限定模板不被別模板的教練誤扣、人工排課雪場空池、匯入與補單的同時需求。"""
    no_default_coach = True
    setUp = CapacityRecheckTests.setUp
    set_limit = CapacityRecheckTests.set_limit
    create_booking = CapacityRecheckTests.create_booking
    add_lesson = CapacityRecheckTests.add_lesson
    sessions = CapacityRecheckTests.sessions
    coach = CapacityRecheckTests.coach
    legacy_checkout = CapacityRecheckTests.legacy_checkout
    hold = PrivateCapacityReviewTests.hold
    item = PrivateCapacityReviewTests.item
    free = PrivateCapacityReviewTests.free

    def pool(self):
        from .capacity import private_coach_pool

        return private_coach_pool(self.private_template, self.resort.pk)

    def manual(self):
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])

    # 必修 1
    def restricted_pool(self):
        """private_template may only use `senior`; the sibling template uses both coaches."""
        junior, senior = self.coach('QA 初級'), self.coach('QA 高階')
        self.private_template.allowed_coaches.add(senior)
        self.assertEqual(self.pool(), [senior.pk])
        return junior, senior

    def test_movable_assignment_of_a_coach_outside_the_pool_does_not_take_a_pool_coach(self):
        junior, _ = self.restricted_pool()
        booking = self.create_booking(template=self.per_person_template, is_scheduled=True)
        Reservation.objects.filter(pk=booking.reservation_id).update(preferred_coach=junior)
        with patch('booking.schedule_publication.movable_assignments', return_value=Reservation.objects.all()):
            self.assertEqual(self.free(), 1)
            self.assertEqual(self.free(self.per_person_template), 1)
        self.assertEqual(self.free(), 1)

    def test_hold_naming_a_working_coach_outside_the_pool_does_not_take_a_pool_coach(self):
        junior, senior = self.restricted_pool()
        self.hold(self.per_person_template, [self.item(self.per_person_template, junior)])
        self.assertEqual(self.free(), 1)
        self.assertEqual(self.free(self.per_person_template), 1)
        Coach.objects.filter(pk=junior.pk).update(availability_status='unavailable')
        self.assertEqual(self.free(), 0)

    def test_coachless_booking_still_takes_a_pool_coach(self):
        self.restricted_pool()
        self.create_booking(template=self.per_person_template)
        self.assertEqual(self.free(), 0)

    # 必修 2：每種組合
    def test_manual_resort_without_any_coach_links_is_not_blocked(self):
        self.manual()
        self.assertIsNone(self.pool())
        self.assertEqual(self.free(), float('inf'))
        self.assertFalse(self.sessions().data[0]['is_full'])
        self.assertEqual(self.legacy_checkout().status_code, 200)

    def test_manual_resort_with_coaches_only_for_another_course_type_is_not_blocked(self):
        self.manual()
        other = self.coach('QA 他課')
        CoachCourseLevel.objects.filter(coach=other).update(course_type=self.per_person_template.course_type)
        if self.per_person_template.course_type_id != self.private_template.course_type_id:
            self.assertIsNone(self.pool())

    def test_manual_resort_with_all_coaches_unavailable_is_blocked(self):
        self.manual()
        self.coach('QA 離線', status='unavailable')
        self.assertEqual(self.pool(), [])
        self.assertEqual(self.free(), 0)

    def test_manual_resort_with_configured_coaches_is_bounded_by_them(self):
        self.manual()
        self.coach('QA 一號')
        self.assertEqual(self.free(), 1)
        self.create_booking()
        self.assertEqual(self.free(), 0)

    def auto(self):
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])

    def test_auto_resort_without_coaches_is_blocked(self):
        self.auto()
        self.assertEqual(self.pool(), [])
        self.assertEqual(self.free(), 0)
        self.assertTrue(self.sessions().data[0]['is_full'])

    def test_auto_resort_with_coaches_moved_out_is_blocked(self):
        self.auto()
        coach = self.coach('QA 移出')
        CoachResort.objects.filter(coach=coach).delete()
        self.assertEqual(self.pool(), [])

    def test_manual_resort_photography_stays_exempt(self):
        self.manual()
        category = self.private_template.course_type.category
        category.service_type = 'photo'
        category.save(update_fields=['service_type'])
        self.assertIsNone(self.pool())

    def test_hold_still_counts_when_manual_resort_has_coaches(self):
        self.manual()
        self.coach('QA 一號')
        self.hold(self.private_template, [self.item(self.private_template)])
        self.assertEqual(self.free(), 0)

    # 必修 3
    def import_lesson(self, template, start, end, row=1):
        from types import SimpleNamespace

        return SimpleNamespace(
            slot=Slot(template, self.day, start, end), resort=self.resort, coach=None, row_number=row,
        )

    def placement(self, lessons, **kwargs):
        from types import SimpleNamespace

        from .order_import.service import placement_issues
        from .order_import.validation import CAMPUS

        order = SimpleNamespace(lessons=lessons, fields={CAMPUS: self.campus}, key='k', first_row=1)
        return [item['code'] for item in placement_issues(self.client_record, order, check_coach=False, **kwargs)]

    def test_import_placement_counts_overlapping_lessons_of_one_order(self):
        self.set_limit(1)
        long, short = (self.import_lesson(self.private_template, time(9), time(13)),
                       self.import_lesson(self.per_person_template, time(10), time(12), row=2))
        self.assertEqual(self.placement([long]), [])
        self.assertEqual(self.placement([long, short]), ['full', 'full'])
        self.coach('QA 第二位')
        self.assertEqual(self.placement([long, short]), [])

    def test_import_preview_counts_overlapping_lessons_of_preceding_orders(self):
        from collections import Counter

        from .order_import.service import resort_slot

        self.set_limit(1)
        earlier = Counter([resort_slot(self.import_lesson(self.per_person_template, time(10), time(12)))])
        later = self.import_lesson(self.private_template, time(9), time(13))
        self.assertEqual(self.placement([later]), [])
        self.assertEqual(self.placement([later], prior_slots=earlier), ['full'])

    def test_recovery_plan_counts_overlapping_lessons_across_templates(self):
        from .order_recovery import RecoveryConflict, _capacity_plan

        self.set_limit(1)
        group = ReservationGroup.objects.create(client=self.client_record, campus=self.campus, user=self.user)
        # Recovery plans lessons of cancelled orders, which hold no coach yet.
        first = self.create_booking(group=group, status='cancelled')
        second = self.create_booking(
            group=group, template=self.per_person_template, status='cancelled', start_time=time(10), end_time=time(12),
        )
        reservations = [first.reservation, second.reservation]
        lessons = {first.reservation_id: [first], second.reservation_id: [second]}
        with self.assertRaises(RecoveryConflict):
            _capacity_plan(group, reservations, lessons, {})
        self.coach('QA 第二位')
        self.assertEqual(len(_capacity_plan(group, reservations, lessons, {})), 2)
