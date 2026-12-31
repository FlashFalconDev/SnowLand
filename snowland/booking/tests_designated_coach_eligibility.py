"""LINE 2026-12-11 20:55: a selectable designated coach must also be schedulable.

The coach picker, checkout and the scheduler share one campus, language and
availability check. A failed designated order shows why, and a group with
extra courses still checks out as one order.
"""
from copy import deepcopy
from datetime import time, timedelta

from django.test import TestCase
from django.utils import timezone

from Control.models import TenantStaffMembership
from Coach.models import Coach
from Coursekit.models import CourseSession
from Resorts.models import Campus
from API.tests_staff_booking_link_edit import StaffLinkFixture
from .models import Booking, Payment, Reservation, ReservationGroup, StaffBookingLink
from .scheduler import assign_coachs
from . import tests_capacity_recheck as recheck  # module import: do not re-run its tests here


MISMATCHES = {
    'campus_mismatch': '不屬於此校區',
    'missing_language': '語言不含中文',
    'unavailable_status': '目前不可接課',
}


class DesignatedCoachEligibilityTests(TestCase):
    no_default_coach = True
    coach = recheck.CapacityRecheckTests.coach
    book_coach = recheck.CapacityRecheckTests.book_coach
    admin_client = recheck.CapacityRecheckTests.admin_client

    def setUp(self):
        recheck.CapacityRecheckTests.setUp(self)
        self.resort.auto_scheduling_enabled = True
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        self.other_campus = Campus.objects.create(client=self.client_record, name='另一校區', code='other')
        self.other_campus.resorts.add(self.resort)

    def ineligible_coach(self, code):
        coach = self.coach(f'Elma {code}')
        if code == 'campus_mismatch':
            coach.campuses.set([self.other_campus])
        elif code == 'missing_language':
            Coach.objects.filter(pk=coach.pk).update(languages=['en'])
        else:
            Coach.objects.filter(pk=coach.pk).update(availability_status='unavailable')
        coach.refresh_from_db()
        return coach

    def coach_ids(self, **params):
        response = self.api.get('/booking/snowland/api/coaches/', {
            'resort': self.resort.name, 'courseTemplate': self.private_template.pk,
            'courseDates': self.day.isoformat(), 'timeSlot': self.session.pk, 'abilityLevel': 'no_exp',
            'campus_id': self.campus.pk, 'language': 'zh', **params,
        })
        self.assertEqual(response.status_code, 200, response.data)
        return [coach['pk'] for coach in response.data['coach_list']]

    def test_mismatched_coach_is_hidden_and_checkout_is_blocked_with_reason(self):
        good = self.coach('可排教練')
        for code, message in MISMATCHES.items():
            with self.subTest(code=code):
                coach = self.ineligible_coach(code)
                self.assertNotIn(coach.pk, self.coach_ids())
                self.assertIn(good.pk, self.coach_ids())
                result = self.book_coach(coach)
                self.assertEqual(result.status_code, 400, result.data)
                self.assertIn(message, result.data['msg'])
                self.assertIn(coach.name, result.data['msg'])
                self.assertEqual(result.data['reason_codes'], [code])
                self.assertFalse(ReservationGroup.objects.exists())
                self.assertFalse(Payment.objects.exists())

    def test_eligible_designated_coach_is_listed_and_scheduled(self):
        coach = self.coach('Elma')
        self.assertIn(coach.pk, self.coach_ids())
        result = self.book_coach(coach)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(result.data['scheduling_failed'])
        reservation = Reservation.objects.get()
        self.assertEqual((reservation.preferred_coach_id, reservation.status), (coach.pk, 'auto_assigned'))

    def test_picker_and_direct_checkout_use_inclusive_employment_dates(self):
        coach = self.coach('有離職日的教練')
        self.coach('其他可排教練')
        Coach.objects.filter(pk=coach.pk).update(employment_end=self.day - timedelta(days=1))
        self.assertNotIn(coach.pk, self.coach_ids())
        result = self.book_coach(coach)
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['code'], 'outside_employment')
        self.assertEqual(result.data['message'], '這位教練這一天沒有開課，請換一天或換教練。')
        self.assertFalse(ReservationGroup.objects.exists())

        Coach.objects.filter(pk=coach.pk).update(employment_start=self.day, employment_end=self.day)
        self.assertIn(coach.pk, self.coach_ids())
        result = self.book_coach(coach)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(Reservation.objects.get().preferred_coach_id, coach.pk)

    def test_discount_preview_explains_when_the_selected_coach_cannot_teach(self):
        coach = self.coach('有離職日的教練')
        Coach.objects.filter(pk=coach.pk).update(employment_end=self.day - timedelta(days=1))
        payload = deepcopy(self.payload)
        payload['cart'][0]['coach'] = coach.pk
        result = self.api.post('/booking/snowland/api/discount-preview/', payload, format='json')
        self.assertEqual(result.status_code, 400, result.data)
        self.assertEqual(result.data['code'], 'outside_employment')
        self.assertEqual(result.data['message'], '這位教練這一天沒有開課，請換一天或換教練。')

    def test_staff_link_campus_filters_coach_list(self):
        from .models import StaffBookingLink
        coach = self.ineligible_coach('campus_mismatch')
        link = StaffBookingLink.objects.create(
            client=self.client_record, campus=self.campus, created_by=self.user, title='代客',
            expires_at=timezone.now() + timedelta(days=1),
        )
        # The link's campus wins over a campus parameter from the browser.
        self.assertNotIn(coach.pk, self.coach_ids(staff_link=str(link.token), campus_id=self.other_campus.pk))
        self.assertIn(coach.pk, self.coach_ids(campus_id=self.other_campus.pk))

    def test_unknown_campus_is_not_treated_as_no_campus(self):
        coach = self.ineligible_coach('campus_mismatch')
        self.assertIn(coach.pk, self.coach_ids(campus_id=self.other_campus.pk))
        self.assertEqual(self.coach_ids(campus_id=999999), [], '帶了不存在的校區不可降級成不篩校區而列出全部教練')
        self.assertEqual(self.coach_ids(campus_id='abc'), [])
        self.assertEqual(self.coach_ids(staff_link='00000000-0000-0000-0000-000000000000', campus_id=999999), [])

    def designated_failure(self, code):
        """An order created before this fix: designated coach that the scheduler rejects."""
        coach = self.ineligible_coach(code)
        group = ReservationGroup.objects.create(client=self.client_record, campus=self.campus, user=self.user)
        reservation = Reservation.objects.create(
            group=group, resort=self.resort, course_template=self.private_template, language='zh',
            course_type=self.private_template.course_type, course_fee=1000, number_of_people=2,
            max_ability_level='no_exp', preferred_coach=coach, is_preferred_coach=True,
        )
        Booking.objects.create(reservation=reservation, date=self.day, start_time=time(9), end_time=time(13))
        return coach, group, reservation

    def test_scheduler_reports_the_specific_reason(self):
        for code, message in MISMATCHES.items():
            with self.subTest(code=code):
                coach, _, reservation = self.designated_failure(code)
                success, report = assign_coachs([reservation], new_order=True)
                self.assertFalse(success)
                self.assertEqual(report['reason_codes'], [code])
                self.assertIn(message, report['conflict_details']['reason'])
                self.assertIn(coach.name, report['conflict_details']['reason'])
                reservation.refresh_from_db()
                self.assertEqual(reservation.preferred_coach_id, coach.pk)

    def order_detail(self, api, group):
        response = api.get(f'/api/admin/snowland/orders/{group.pk}/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data.get('data', response.data)

    def test_order_detail_explains_failed_designated_coach_read_only(self):
        api = self.admin_client()
        for code in MISMATCHES:
            with self.subTest(code=code):
                coach, group, reservation = self.designated_failure(code)
                Reservation.objects.filter(pk=reservation.pk).update(status='auto_assignment_failed')
                [item] = self.order_detail(api, group)['reservations']
                check = item['designated_coach_check']
                self.assertEqual((check['status'], check['coach_name']), ('ok', coach.name))
                self.assertIn(code, check['reason_codes'])
                self.assertTrue(all(row['message'] for row in check['reason_details']))
                reservation.refresh_from_db()
                self.assertEqual(reservation.status, 'auto_assignment_failed')

    def test_order_detail_omits_check_for_scheduled_or_undesignated(self):
        _, group, reservation = self.designated_failure('campus_mismatch')
        [item] = self.order_detail(self.admin_client(), group)['reservations']
        self.assertNotIn('designated_coach_check', item)


class SameGroupCheckoutTests(TestCase):
    """Wu's case: a 2-person and a 1-person group over two days check out as two orders."""
    no_default_coach = True

    def setUp(self):
        recheck.CapacityRecheckTests.setUp(self)
        CourseSession.objects.create(template=self.private_template, start_time=time(13, 30), end_time=time(17, 30))

    def group(self, people, lessons):
        group = deepcopy(self.payload['cart'][0])
        group.update(peopleCount=people, abilityLevelCounts={'no_exp': people})
        group['courses'] = [{**group['courses'][0], 'date': str(day), 'timeSlotStart': start, 'timeSlotEnd': end}
                            for day, start, end in lessons]
        return group

    def checkout(self, cart):
        result = self.api.post(self.submit_url, {**self.payload, 'cart': cart}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        return result

    def test_courses_added_to_the_same_group_open_one_order(self):
        first, second = self.day, self.day + timedelta(days=1)
        pair = self.group(2, [(first, '09:00', '13:00'), (second, '09:00', '13:00')])
        single = self.group(1, [(first, '09:00', '13:00'), (second, '13:30', '17:30')])
        self.checkout([pair, single])
        self.assertEqual(ReservationGroup.objects.count(), 2)
        self.assertEqual(Booking.objects.count(), 4)
        counts = sorted(ReservationGroup.objects.values_list('reservations__number_of_people', flat=True).distinct())
        self.assertEqual(counts, [1, 2])

    def test_separate_groups_still_open_one_order_each(self):
        first, second = self.day, self.day + timedelta(days=1)
        cart = [self.group(2, [(first, '09:00', '13:00')]), self.group(2, [(second, '09:00', '13:00')]),
                self.group(1, [(first, '09:00', '13:00')]), self.group(1, [(second, '13:30', '17:30')])]
        self.checkout(cart)
        self.assertEqual(ReservationGroup.objects.count(), 4)


class StaffLinkDesignatedCoachTests(StaffLinkFixture, TestCase):
    list_url = '/api/admin/snowland/staff-booking-links/'

    def test_link_without_capacity_hold_rejects_coach_outside_employment(self):
        coach = Coach.objects.create(
            client=self.tenant, name='已離職', languages=['zh'], employment_end=timezone.localdate(),
        )
        coach.campuses.add(self.campus)
        cart = [{**self.cart[0], 'coach': coach.pk}]
        response = self.api_for(self.author).post(self.list_url, {
            'campus': self.campus.pk, 'title': '指定教練', 'cart_snapshot': cart,
            'expires_at': (timezone.now() + timedelta(days=2)).isoformat(),
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        message = str(response.data['cart_snapshot'])
        self.assertIn('不在職', message)
        self.assertIn(coach.name, message)
        self.assertIn(self.cart[0]['courses'][0]['date'], message)
        self.assertFalse(StaffBookingLink.objects.filter(client=self.tenant, title='指定教練').exists())

    def test_link_cannot_save_a_coach_from_another_campus(self):
        other = Coach.objects.create(client=self.tenant, name='Elma', languages=['zh'])
        other.campuses.add(self.other_campus)
        cart = [{**self.cart[0], 'coach': other.pk, 'coachName': other.name}]
        created = self.api_for(self.author).post(self.list_url, {
            'campus': self.campus.pk, 'title': '指定教練', 'cart_snapshot': cart,
            'expires_at': (timezone.now() + timedelta(days=2)).isoformat(),
        }, format='json')
        self.assertEqual(created.status_code, 400, created.data)
        self.assertIn('不屬於此校區', str(created.data['cart_snapshot']))
        self.assertEqual(list(map(str, created.data['reason_codes'])), ['campus_mismatch'])

    def test_changing_only_the_campus_rechecks_the_saved_designated_coaches(self):
        coach = Coach.objects.create(client=self.tenant, name='Elma', languages=['zh'])
        coach.campuses.add(self.campus)
        self.other_campus.resorts.add(self.resort)
        saved = [{key: value for key, value in self.cart[0].items() if key != 'campusId'}
                 | {'coach': coach.pk, 'coachName': coach.name}]
        StaffBookingLink.objects.filter(pk=self.link.pk).update(cart_snapshot=saved)
        both = self.manager('two-campus-manager', self.campus)
        TenantStaffMembership.objects.get(user=both).campuses.add(self.other_campus)
        response = self.api_for(both).patch(self.admin_url, {'campus': self.other_campus.pk}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('不屬於此校區', str(response.data['cart_snapshot']))
        self.link.refresh_from_db()
        self.assertEqual(self.link.campus_id, self.campus.pk, '沒通過檢查就不改校區')
