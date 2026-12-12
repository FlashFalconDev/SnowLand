from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from Client.models import Client
from Coach.models import Coach
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Control.models import TenantStaffMembership
from booking.models import StaffBookingLink, StaffLinkCapacityHold

from .tests_staff_link_capacity_holds import StaffHoldFixture


class ScheduleCalendarHoldsTests(StaffHoldFixture, TestCase):
    calendar_url = '/api/admin/snowland/bookings/'

    def calendar(self, user=None, first=None, last=None, **params):
        first = first or (self.day - timedelta(days=3))
        last = last or (self.day + timedelta(days=3))
        response = self.api_for(user or self.hq).get(
            self.calendar_url, {'start': first.isoformat(), 'end': last.isoformat(), **params},
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def scheduler(self, username, campus):
        user = get_user_model().objects.create_user(username)
        membership = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, is_manager=True, role='campus_manager',
            all_campuses=False, admin_permissions=['booking_links', 'scheduling'],
        )
        membership.campuses.add(campus)
        return user

    def test_live_hold_appears_with_documented_fields_and_coach(self):
        coach = Coach.objects.create(client=self.tenant, name='保留教練')
        coach.campuses.add(self.campus)  # a designated coach must belong to the link's campus
        cart = self.cart_for(self.day)
        cart[0]['coach'] = coach.pk
        cart[0].pop('totalPrice')
        link = self.take_hold(cart=cart)
        hold = link.capacity_holds.get()
        data = self.calendar()
        self.assertEqual(len(data['holds']), 1)
        row = data['holds'][0]
        self.assertEqual(row['id'], hold.pk)
        self.assertEqual(row['staff_link_id'], link.pk)
        self.assertEqual(row['link_title'], '私人課保留')
        self.assertEqual(row['campus_id'], self.campus.pk)
        self.assertEqual((row['date'], row['start_time'], row['end_time']), (self.day.isoformat(), '09:00', '13:00'))
        self.assertEqual(row['resort'], {'id': self.resort.pk, 'name': '測試雪場'})
        self.assertEqual((row['course_template_id'], row['course_name']), (self.template.pk, '半天課'))
        self.assertEqual(row['created_by'], self.hq.get_username())
        self.assertEqual(row['coaches'], [{'id': coach.pk, 'name': '保留教練'}])
        self.assertEqual(timezone.datetime.fromisoformat(row['expires_at']), hold.expires_at)
        self.assertIsNotNone(timezone.datetime.fromisoformat(row['expires_at']).utcoffset())

    def test_unspecified_coach_gives_empty_coach_list(self):
        self.take_hold()
        self.assertEqual(self.calendar()['holds'][0]['coaches'], [])

    def test_released_expired_used_and_inactive_links_are_not_listed(self):
        released = self.take_hold(cart=self.cart_for(self.day + timedelta(days=1)))
        expired = self.take_hold(cart=self.cart_for(self.day + timedelta(days=2)))
        used = self.take_hold(cart=self.cart_for(self.day - timedelta(days=1)))
        inactive = self.take_hold(cart=self.cart_for(self.day - timedelta(days=2)))
        live = self.take_hold()
        self.assertEqual(len(self.calendar()['holds']), 5)

        release = self.api_for(self.hq).post(f'{self.list_url}{released.pk}/release-hold/')
        self.assertEqual(release.status_code, 200, release.data)
        expired.capacity_holds.update(expires_at=timezone.now() - timedelta(minutes=1))
        StaffBookingLink.objects.filter(pk=used.pk).update(used_at=timezone.now())
        StaffBookingLink.objects.filter(pk=inactive.pk).update(is_active=False)

        rows = self.calendar()['holds']
        self.assertEqual([row['staff_link_id'] for row in rows], [live.pk])

    def test_expired_link_is_not_listed(self):
        link = self.take_hold()
        StaffBookingLink.objects.filter(pk=link.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.calendar()['holds'], [])

    def test_holds_outside_requested_range_are_not_listed(self):
        self.take_hold()
        self.assertEqual(self.calendar(first=self.day + timedelta(days=1), last=self.day + timedelta(days=5))['holds'], [])
        self.assertEqual(self.calendar(first=self.day - timedelta(days=5), last=self.day - timedelta(days=1))['holds'], [])
        self.assertEqual(len(self.calendar(first=self.day, last=self.day)['holds']), 1)

    def test_campus_manager_only_sees_holds_of_own_campus(self):
        self.other_campus.resorts.add(self.resort)
        near = timezone.localdate() + timedelta(days=3)
        cart = self.cart_for(near)
        mine = self.take_hold(cart=cart)
        other_cart = self.cart_for(near + timedelta(days=1))
        other_cart[0]['campusId'] = self.other_campus.pk
        theirs = self.api_for(self.hq).post(self.list_url, {
            'campus': self.other_campus.pk, 'title': '別校區保留', 'expires_at': self.link.expires_at.isoformat(),
            'cart_snapshot': other_cart, 'hold_capacity': True,
        }, format='json')
        self.assertEqual(theirs.status_code, 201, theirs.data)
        manager = self.scheduler('own-campus-manager', self.campus)
        window = {'first': near - timedelta(days=1), 'last': near + timedelta(days=2)}
        self.assertEqual(
            sorted(row['staff_link_id'] for row in self.calendar(**window)['holds']),
            sorted([mine.pk, theirs.data['id']]),
        )
        seen = self.calendar(manager, **window)['holds']
        self.assertEqual([row['staff_link_id'] for row in seen], [mine.pk])
        self.assertEqual(seen[0]['campus_id'], self.campus.pk)

    def test_holds_never_change_list_or_daily_summary(self):
        coach = Coach.objects.create(client=self.tenant, name='空檔教練')
        coach.campuses.add(self.campus)
        before = self.calendar()
        self.assertEqual(before['holds'], [])
        cart = self.cart_for(self.day)
        cart[0]['coach'] = coach.pk
        cart[0].pop('totalPrice')
        self.take_hold(cart=cart)
        after = self.calendar()
        self.assertEqual(len(after['holds']), 1)
        for key in ('list', 'total', 'daily_summary', 'coaches', 'leaves'):
            self.assertEqual(after[key], before[key], key)

    def designated_cart(self, day, coach):
        cart = self.cart_for(day)
        cart[0]['coach'] = coach.pk
        cart[0].pop('totalPrice')
        return cart

    def test_other_tenant_holds_and_coaches_never_leak(self):
        foreign = self.other_tenant
        campus = type(self.campus).objects.create(client=foreign, code='x', name='外校區')
        resort = type(self.resort).objects.create(client=foreign, name='ForeignResort', display_name='外校雪場', auto_scheduling_enabled=False)
        campus.resorts.add(resort)
        kind = CourseType.objects.create(category=CourseCategory.objects.create(client=foreign, name='外課'), name='外板')
        template = CourseTemplate.objects.create(course_type=kind, name='外課程', duration_hours=4)
        template.resorts.add(resort)
        foreign_coach = Coach.objects.create(client=foreign, name='他租戶教練')
        own_coach = Coach.objects.create(client=self.tenant, name='本租戶教練')
        own_coach.campuses.add(self.campus)
        creator = get_user_model().objects.create_user('foreign-creator')
        foreign_link = StaffBookingLink.objects.create(
            client=foreign, campus=campus, created_by=creator, title='他租戶連結',
            expires_at=timezone.now() + timedelta(days=2), cart_snapshot=[],
        )
        StaffLinkCapacityHold.objects.create(
            client=foreign, staff_link=foreign_link, course_template=template, resort=resort, date=self.day,
            start_time=time(9), end_time=time(13), expires_at=foreign_link.expires_at, created_by=creator,
        )
        self.assertEqual(self.calendar()['holds'], [])
        # A snapshot that names another tenant's coach id must not reveal that coach.
        link = self.take_hold(cart=self.designated_cart(self.day, own_coach))
        self.assertEqual(self.calendar()['holds'][0]['coaches'], [{'id': own_coach.pk, 'name': '本租戶教練'}])
        link.cart_snapshot = self.designated_cart(self.day, foreign_coach)
        link.save(update_fields=['cart_snapshot'])
        row = self.calendar()['holds'][0]
        self.assertEqual(row['staff_link_id'], link.pk)
        self.assertEqual(row['coaches'], [])
        self.assertNotIn('他租戶', str(self.calendar()))

    def test_hq_selected_campus_filters_holds_by_header_and_query(self):
        self.other_campus.resorts.add(self.resort)
        mine = self.take_hold(cart=self.cart_for(self.day))
        other_cart = self.cart_for(self.day + timedelta(days=1))
        other_cart[0]['campusId'] = self.other_campus.pk
        theirs = self.api_for(self.hq).post(self.list_url, {
            'campus': self.other_campus.pk, 'title': '別校區保留', 'expires_at': self.link.expires_at.isoformat(),
            'cart_snapshot': other_cart, 'hold_capacity': True,
        }, format='json')
        self.assertEqual(theirs.status_code, 201, theirs.data)
        both = sorted([mine.pk, theirs.data['id']])
        self.assertEqual(sorted(r['staff_link_id'] for r in self.calendar()['holds']), both)
        api = self.api_for(self.hq)
        params = {'start': (self.day - timedelta(days=3)).isoformat(), 'end': (self.day + timedelta(days=3)).isoformat()}
        for kwargs, expected in (
            ({'HTTP_X_CAMPUS_ID': str(self.campus.pk)}, [mine.pk]),
            ({'HTTP_X_CAMPUS_ID': str(self.other_campus.pk)}, [theirs.data['id']]),
        ):
            response = api.get(self.calendar_url, params, **kwargs)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual([r['staff_link_id'] for r in response.data['data']['holds']], expected)
        response = api.get(self.calendar_url, {**params, 'campus_id': self.other_campus.pk})
        self.assertEqual([r['staff_link_id'] for r in response.data['data']['holds']], [theirs.data['id']])

    def test_campus_manager_holds_stop_at_the_ten_day_window(self):
        today = timezone.localdate()
        inside = self.take_hold(cart=self.cart_for(today + timedelta(days=10)))
        self.take_hold(cart=self.cart_for(today + timedelta(days=11)))
        manager = self.scheduler('window-manager', self.campus)
        window = {'first': today, 'last': today + timedelta(days=30)}
        seen = self.calendar(manager, **window)['holds']
        self.assertEqual([row['staff_link_id'] for row in seen], [inside.pk])
        self.assertEqual(len(self.calendar(**window)['holds']), 2)

    def test_coach_without_a_name_falls_back_to_a_numbered_label(self):
        coach = Coach.objects.create(client=self.tenant, name=None)
        coach.campuses.add(self.campus)
        self.take_hold(cart=self.designated_cart(self.day, coach))
        self.assertEqual(self.calendar()['holds'][0]['coaches'], [{'id': coach.pk, 'name': f'教練 #{coach.pk}'}])

    def test_holds_use_a_constant_number_of_queries(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.calendar(last=self.day + timedelta(days=10))
            return len(ctx)

        coaches = [Coach.objects.create(client=self.tenant, name=f'教練{i}') for i in range(6)]
        for coach in coaches:
            coach.campuses.add(self.campus)
        for offset in range(2):
            self.take_hold(cart=self.designated_cart(self.day + timedelta(days=offset), coaches[offset]))
        few = count()
        self.assertGreater(few, 0)
        self.assertEqual(len(self.calendar(last=self.day + timedelta(days=10))['holds']), 2)
        for offset in range(2, 6):
            self.take_hold(cart=self.designated_cart(self.day + timedelta(days=offset), coaches[offset]))
        self.assertEqual(len(self.calendar(last=self.day + timedelta(days=10))['holds']), 6)
        self.assertEqual(count(), few)
