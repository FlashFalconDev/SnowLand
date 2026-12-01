from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach
from Control.models import TenantStaffMembership
from Resorts.models import Campus
from booking.models import Booking, Reservation, ReservationGroup


class OrderListFilterTests(TestCase):
    url = '/api/admin/snowland/orders/'
    first = date(2026, 12, 1)
    last = date(2026, 12, 3)

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='測試租戶', internal_code='snowland')
        cls.campus = Campus.objects.create(client=cls.tenant, name='測試校區', code='east')
        cls.coach = Coach.objects.create(client=cls.tenant, name='測試教練')
        cls.hq = User.objects.create_superuser('filter-hq', password='test-password')

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.hq)

    def order(self, *, created=None, campus=None):
        group = ReservationGroup.objects.create(client=self.tenant, campus=campus or self.campus)
        if created:
            local_time = datetime.combine(created, time(0, 30), tzinfo=ZoneInfo('Asia/Taipei'))
            ReservationGroup.objects.filter(pk=group.pk).update(created_at=local_time)
        return group

    def reservation(self, order, *days, coach=None, status='created'):
        reservation = Reservation.objects.create(group=order, preferred_coach=coach, status=status)
        Booking.objects.bulk_create([
            Booking(reservation=reservation, date=day, start_time=time(9), end_time=time(11), is_scheduled=bool(coach))
            for day in days
        ])
        return reservation

    def orders(self, **filters):
        response = self.api.get(self.url, filters)
        self.assertEqual(response.status_code, 200, response.data)
        return [row['id'] for row in response.data['data']['list']]

    def test_created_dates_include_both_boundaries_in_local_time(self):
        first = self.order(created=self.first)
        last = self.order(created=self.last)
        self.order(created=self.first - timedelta(days=1))
        self.order(created=self.last + timedelta(days=1))
        self.assertEqual(self.orders(date_basis='created', start=self.first, end=self.last), [last.pk, first.pk])

        self.reservation(first, self.last + timedelta(days=1))
        self.reservation(last, self.last, coach=self.coach)
        self.assertEqual(self.orders(date_basis='created', start=self.first, end=self.last, unassigned_coach='1'), [first.pk])

    def test_lesson_dates_include_both_boundaries_and_deduplicate_orders(self):
        multi = self.order()
        self.reservation(multi, self.first, self.last)
        first = self.order()
        self.reservation(first, self.first)
        last = self.order()
        self.reservation(last, self.last, coach=self.coach)
        cancelled = self.order()
        self.reservation(cancelled, self.first, status='cancelled')
        deleted = self.order()
        self.reservation(deleted, self.first).bookings.update(is_deleted=True)
        outside = self.order()
        self.reservation(outside, self.first - timedelta(days=1))
        self.assertCountEqual(self.orders(date_basis='lesson', start=self.first, end=self.last),
                              [multi.pk, first.pk, last.pk])

    def test_unassigned_requires_same_lesson_when_filtering_by_lesson_date(self):
        mixed = self.order()
        self.reservation(mixed, self.first, coach=self.coach)
        self.reservation(mixed, self.last + timedelta(days=1))
        matching = self.order()
        self.reservation(matching, self.last)
        self.reservation(matching, self.first, coach=self.coach)
        assigned = self.order()
        self.reservation(assigned, self.last, coach=self.coach)
        self.reservation(assigned, self.first, status='cancelled')
        self.assertEqual(self.orders(date_basis='lesson', start=self.first, end=self.last, unassigned_coach='1'),
                         [matching.pk])
        self.assertCountEqual(self.orders(unassigned_coach='1'), [mixed.pk, matching.pk])

    def test_invalid_parameters_return_actionable_messages(self):
        for params, message in (
            ({'date_basis': 'payment'}, '日期依據'),
            ({'start': self.first}, '同時填寫'),
            ({'end': self.first}, '同時填寫'),
            ({'start': '20261201', 'end': self.last}, 'YYYY-MM-DD'),
            ({'start': self.last, 'end': self.first}, '366 天'),
            ({'start': self.first, 'end': self.first + timedelta(days=366)}, '366 天'),
            ({'unassigned_coach': 'yes'}, '0 或 1'),
        ):
            with self.subTest(params=params):
                response = self.api.get(self.url, params)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(message, response.data['msg'])
        self.assertEqual(self.orders(start=self.first, end=self.first + timedelta(days=365)), [])

    def test_campus_manager_only_matches_visible_lessons_in_their_campus(self):
        manager = User.objects.create_user('filter-manager')
        profile = TenantStaffMembership.objects.create(
            client=self.tenant, user=manager, is_manager=True, role='campus_manager',
            admin_permissions=['order_view'],
        )
        profile.campuses.add(self.campus)
        self.api.force_authenticate(manager)
        today = timezone.localdate()
        outside = today + timedelta(days=11)
        visible = self.order()
        self.reservation(visible, today + timedelta(days=10))
        mixed = self.order()
        self.reservation(mixed, today, coach=self.coach)
        self.reservation(mixed, outside)
        other = Campus.objects.create(client=self.tenant, name='另一校區', code='west')
        self.reservation(self.order(campus=other), today)
        self.assertCountEqual(self.orders(), [visible.pk, mixed.pk])
        self.assertEqual(self.orders(unassigned_coach='1'), [visible.pk])
        self.assertEqual(self.orders(date_basis='lesson', start=outside, end=outside), [])
