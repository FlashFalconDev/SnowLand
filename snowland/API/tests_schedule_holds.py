from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from Coach.models import Coach
from Control.models import TenantStaffMembership
from booking.models import StaffBookingLink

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

    def test_holds_use_a_constant_number_of_queries(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.calendar(last=self.day + timedelta(days=10))
            return len(ctx)

        for offset in range(2):
            self.take_hold(cart=self.cart_for(self.day + timedelta(days=offset)))
        few = count()
        for offset in range(2, 6):
            self.take_hold(cart=self.cart_for(self.day + timedelta(days=offset)))
        self.assertEqual(count(), few)
