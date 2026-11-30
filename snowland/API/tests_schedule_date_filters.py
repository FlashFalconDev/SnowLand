from datetime import date, datetime, time, timezone
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Resorts.models import EquipmentAssistanceTimeSlot
from booking.models import Booking, Payment


class ScheduleDateFilterTests(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        profile=self.coach_user.userprofile;profile.is_coach=True;profile.save()
        self.api=APIClient();self.api.force_authenticate(self.coach_user)
        self.hq=User.objects.create_superuser('date-filter-hq',password='test-password')

    def test_two_week_window_uses_taipei_midnight_and_equipment_event_date(self):
        slot = EquipmentAssistanceTimeSlot.objects.create(
            resort=self.resort, label='裝備協助', day_type='previous_day', start_time=time(8), end_time=time(8, 30),
        )
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.equipment_assistance_time_slot = slot
        self.reservation.save(update_fields=['equipment', 'equipment_assistance_time_slot'])
        Payment.objects.create(reservation_group=self.group, user=self.user, status='paid')
        Booking.objects.filter(reservation=self.reservation).update(date=date(2027, 1, 1))
        for day in (12, 13, 14, 15, 16):
            Booking.objects.create(
                reservation=self.reservation, date=date(2026, 12, day), start_time=time(9),
                end_time=time(11), is_scheduled=True,
            )

        start, end = '2026-12-01', '2026-12-31'
        before_midnight = datetime(2026, 11, 29, 15, 59, tzinfo=timezone.utc)
        midnight = datetime(2026, 11, 29, 16, tzinfo=timezone.utc)
        for now, last_visible_day in ((before_midnight, 13), (midnight, 14)):
            with self.subTest(now=now), patch('django.utils.timezone.now', return_value=now):
                courses = self.api.get('/api/admin/snowland/coach/my-courses/', {'date_from': start, 'date_to': end})
                self.assertEqual(courses.status_code, 200, courses.data)
                self.assertEqual(
                    {item['date'] for item in courses.data['data']['list'][0]['bookings']},
                    {f'2026-12-{day}' for day in range(12, last_visible_day + 1)},
                )
                calendar = self.api.get('/api/admin/snowland/coach/my-calendar/', {'start': start, 'end': end})
                self.assertEqual(calendar.status_code, 200, calendar.data)
                self.assertEqual(
                    [(item['date'], item['linked_course_date']) for item in calendar.data['data']['list']
                     if item['event_type'] == 'equipment_assistance'],
                    [(f'2026-12-{day}', f'2026-12-{day + 1}') for day in range(11, last_visible_day + 1)],
                )
                self.assertEqual(
                    [item['date'] for item in calendar.data['data']['list'] if item['event_type'] == 'course'],
                    [f'2026-12-{day}' for day in range(12, last_visible_day + 1)],
                )

    def test_invalid_coach_calendar_dates_return_400_not_server_error(self):
        for params in ({'start':'oops'},{'end':'2026-02-30'}):
            with self.subTest(params=params):
                response=self.api.get('/api/admin/snowland/coach/my-calendar/',params)
                self.assertEqual(response.status_code,400)

    def test_invalid_course_dates_never_silently_remove_filter(self):
        for params in ({'date_from':'oops'},{'date_to':'2026-02-30'}):
            with self.subTest(params=params):
                self.assertEqual(self.api.get('/api/admin/snowland/coach/my-courses/',params).status_code,400)

    def test_invalid_headquarters_dates_never_silently_return_all(self):
        self.api.force_authenticate(self.hq)
        for params in ({'start':'oops'},{'end':'2026-02-30'}):
            with self.subTest(params=params):
                self.assertEqual(self.api.get('/api/admin/snowland/bookings/',params).status_code,400)

    def test_reversed_explicit_range_is_rejected_on_all_three_surfaces(self):
        for path,params in (
            ('coach/my-calendar/',{'start':'2026-12-02','end':'2026-12-01'}),
            ('coach/my-courses/',{'date_from':'2026-12-02','date_to':'2026-12-01'}),
            ('bookings/',{'start':'2026-12-02','end':'2026-12-01'}),
        ):
            with self.subTest(path=path):
                self.api.force_authenticate(self.hq if path=='bookings/' else self.coach_user)
                self.assertEqual(self.api.get('/api/admin/snowland/'+path,params).status_code,400)

    def test_omitted_and_empty_dates_keep_existing_default_behavior(self):
        for path,params in (
            ('coach/my-calendar/',{'start':'','end':''}),
            ('coach/my-courses/',{'date_from':'','date_to':''}),
            ('bookings/',{'start':'','end':''}),
        ):
            self.api.force_authenticate(self.hq if path=='bookings/' else self.coach_user)
            self.assertEqual(self.api.get('/api/admin/snowland/'+path,params).status_code,200)
