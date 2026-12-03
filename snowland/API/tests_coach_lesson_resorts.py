from datetime import datetime, time, timedelta, timezone
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from Client.models import Client
from Coach.vehicle_models import VehiclePolicy
from Control.models import TenantStaffMembership
from Resorts.models import Campus, Resorts
from booking.models import Booking, Reservation, ReservationGroup

from .tests_vehicles import vehicle_fixture


class CoachLessonResortsTests(TestCase):
    # The next calendar day has started at the resort, but not in Taiwan.
    now = datetime(2026, 12, 1, 15, 30, tzinfo=timezone.utc)
    today = now.date() + timedelta(days=1)

    @classmethod
    def setUpTestData(cls):
        cls.tenant, cls.campus, cls.west, cls.resort, cls.exempt, coaches, cls.manager, cls.admin = vehicle_fixture()
        cls.coach, cls.peer, cls.west_coach = coaches
        cls.student = User.objects.create_user('qa-student', email='private@example.test')

    def setUp(self):
        self.url = reverse('coach-vehicle-lesson-resorts', args=[self.tenant.internal_code])
        self.api = APIClient()
        self.api.force_authenticate(self.coach.user)

    def book(self, offset, *, coach=None, campus=None, resort=None, tenant=None, scheduled=True, status='manually_assigned'):
        group = ReservationGroup.objects.create(
            client=tenant or self.tenant, campus=campus or self.campus, user=self.student,
            booking_contact={'email': self.student.email, 'phone': '0900000000'},
        )
        reservation = Reservation.objects.create(
            group=group, resort=resort or self.resort, preferred_coach=coach, status=status, course_fee=12345,
        )
        return Booking.objects.create(
            reservation=reservation, date=self.today + timedelta(days=offset),
            start_time=time(9), end_time=time(11), is_scheduled=scheduled,
        )

    def get(self, **params):
        with patch('API.vehicle_views.timezone.now', return_value=self.now):
            response = self.api.get(self.url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        return response.json()['data']

    def test_groups_only_dates_resorts_and_coach_names_for_ten_japan_dates(self):
        other_resort = Resorts.objects.create(client=self.tenant, name='Asari', display_name='QA 朝里')
        self.book(-1, coach=self.west_coach)
        self.book(0, coach=self.coach)
        self.book(0, coach=self.coach)
        self.book(0, coach=self.peer)
        self.book(0, coach=self.peer, resort=other_resort)
        self.book(9, coach=self.peer)
        self.book(10, coach=self.west_coach)

        days = self.get(**{'from': '2026-12-01', 'to': '2027-12-31'})
        expected = [{'date': (self.today + timedelta(days=i)).isoformat(), 'resorts': []} for i in range(10)]
        expected[0]['resorts'] = [
            {'resort': self.resort.display_name, 'coaches': sorted([self.coach.name, self.peer.name])},
            {'resort': other_resort.display_name, 'coaches': [self.peer.name]},
        ]
        expected[9]['resorts'] = [{'resort': self.resort.display_name, 'coaches': [self.peer.name]}]
        self.assertEqual(set(days[0]), {'date', 'resorts'})
        self.assertEqual([day['date'] for day in days], [day['date'] for day in expected])
        self.assertCountEqual(days[0]['resorts'], expected[0]['resorts'])
        self.assertEqual(days[1:], expected[1:])

    def test_keeps_only_live_scheduled_vehicle_demand_with_assigned_coaches(self):
        live = self.book(0, coach=self.peer)
        self.book(1, coach=self.peer, scheduled=False)
        self.book(2, coach=self.peer, status='cancelled')
        self.book(3, coach=self.peer).reservation.group.delete()
        self.book(4, coach=self.peer).delete()
        self.book(5)
        self.book(6, coach=self.peer, resort=self.exempt)

        days = self.get()
        self.assertEqual([day['date'] for day in days if day['resorts']], [live.date.isoformat()])
        self.api.force_authenticate(self.manager)
        response = self.api.get(reverse('admin-vehicles', args=[self.tenant.internal_code]), {
            'from': self.today.isoformat(), 'to': (self.today + timedelta(days=9)).isoformat(),
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['date'] for row in response.json()['data']['demands']], [
            live.date.isoformat(), (self.today + timedelta(days=5)).isoformat(),
        ])

    def test_coach_roster_respects_the_assignment_publication_deadline(self):
        booking = self.book(8, coach=self.peer, status='auto_assigned')
        reservation = booking.reservation
        reservation.assignment_unpublished_until = self.now + timedelta(seconds=1)
        reservation.save(update_fields=['assignment_unpublished_until'])
        self.assertEqual(self.get()[8]['resorts'], [])

        reservation.assignment_unpublished_until = self.now
        reservation.save(update_fields=['assignment_unpublished_until'])
        self.assertEqual(self.get()[8]['resorts'], [
            {'resort': self.resort.display_name, 'coaches': [self.peer.name]},
        ])

    def test_uses_configured_vehicle_policy(self):
        policy = VehiclePolicy.objects.create(client=self.tenant)
        policy.exempt_resorts.add(self.resort)
        self.book(0, coach=self.peer)
        self.book(0, coach=self.peer, resort=self.exempt)
        self.assertEqual(self.get()[0]['resorts'], [{'resort': self.exempt.display_name, 'coaches': [self.peer.name]}])

    def test_scope_is_limited_to_active_coach_campuses_and_tenant(self):
        other = Client.objects.create(name='QA 外租戶', internal_code='qa-other-rinks')
        other_resort = Resorts.objects.create(client=other, name='Other', display_name='QA 外租戶雪場')
        inactive = Campus.objects.create(client=self.tenant, name='QA 停用校區', code='inactive', is_active=False)
        self.coach.campuses.add(inactive)
        self.book(0, coach=self.west_coach, campus=self.west)
        self.book(0, coach=self.peer, campus=inactive)
        self.book(0, coach=self.peer, tenant=other)
        self.book(0, coach=self.peer, resort=other_resort)

        with patch('API.vehicle_views.timezone.now', return_value=self.now):
            response = self.api.get(self.url, HTTP_X_CAMPUS_ID=str(self.west.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(all(not day['resorts'] for day in response.json()['data']))
        self.assertEqual(self.api.get(reverse('coach-vehicle-lesson-resorts', args=[other.internal_code])).status_code, 403)

    def test_requires_coach_membership_and_rejects_writes(self):
        self.assertEqual(self.api.post(self.url, {}, format='json').status_code, 405)
        for user in (None, self.student, self.manager, self.admin):
            with self.subTest(user=user):
                self.api.force_authenticate(user)
                self.assertEqual(self.api.get(self.url).status_code, 403)

        self.api.force_authenticate(self.coach.user)
        TenantStaffMembership.objects.filter(client=self.tenant, user=self.coach.user).update(is_coach=False)
        self.assertEqual(self.api.get(self.url).status_code, 403)
