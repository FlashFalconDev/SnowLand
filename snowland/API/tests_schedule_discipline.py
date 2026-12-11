from datetime import date, time

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Resorts.models import Campus, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup


class ScheduleDisciplineTests(TestCase):
    url = '/api/admin/snowland/bookings/'

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='測試租戶甲', internal_code='snowland')
        cls.campus = Campus.objects.create(client=cls.tenant, name='測試校區甲', code='qa-a')
        cls.resort = Resorts.objects.create(client=cls.tenant, name='resort-a', display_name='測試雪場甲')
        cls.coach = Coach.objects.create(client=cls.tenant, name='測試教練A')
        cls.coach.campuses.add(cls.campus)
        board = CourseCategory.objects.create(client=cls.tenant, name='單板 Snowboard')
        ski = CourseCategory.objects.create(client=cls.tenant, name='雙板 Ski')
        plain = CourseCategory.objects.create(client=cls.tenant, name='一般課程')
        cls.board_type = CourseType.objects.create(category=board, name='私人課')
        cls.ski_type = CourseType.objects.create(category=ski, name='私人課')
        cls.plain_type = CourseType.objects.create(category=plain, name='體驗課')
        cls.board_template = CourseTemplate.objects.create(course_type=cls.board_type, name='半天', duration_hours=3)
        cls.hq = User.objects.create_superuser('schedule-discipline-hq', password='test-password')

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.hq)

    def add_booking(self, day, *, course_type, template=None, course_name='測試課程'):
        group = ReservationGroup.objects.create(
            client=self.tenant, campus=self.campus, name='測試學員', order_number=f'DISC-{day}',
        )
        Payment.objects.create(reservation_group=group, status='paid')
        reservation = Reservation.objects.create(
            group=group, resort=self.resort, preferred_coach=self.coach, status='manually_assigned',
            course_type=course_type,
        )
        return Booking.objects.create(
            reservation=reservation, course_template=template, date=date(2026, 12, day),
            start_time=time(9), end_time=time(12), course_name=course_name, is_scheduled=True,
        )

    def disciplines(self):
        response = self.api.get(self.url, {'start': '2026-12-01', 'end': '2026-12-31'})
        self.assertEqual(response.status_code, 200, response.data)
        return {
            row['id']: row['discipline'] for row in response.data['data']['list']
            if row.get('event_type') == 'course' and 'id' in row
        }

    def test_template_category_first_then_reservation_and_unknown(self):
        # Template says 單板 even though the reservation's course type is 雙板.
        templated = self.add_booking(10, course_type=self.ski_type, template=self.board_template)
        reservation_only = self.add_booking(11, course_type=self.ski_type)
        unknown = self.add_booking(12, course_type=self.plain_type)
        missing = self.add_booking(13, course_type=None)
        self.assertEqual(self.disciplines(), {
            templated.pk: 'snowboard',
            reservation_only.pk: 'ski',
            unknown.pk: 'unknown',
            missing.pk: 'unknown',
        })

    def test_discipline_adds_no_query_per_row(self):
        self.add_booking(10, course_type=self.ski_type, template=self.board_template)
        with CaptureQueriesContext(connection) as one_row:
            self.disciplines()
        for day in (11, 12, 13):
            self.add_booking(day, course_type=self.plain_type, template=self.board_template)
        with CaptureQueriesContext(connection) as four_rows:
            self.assertEqual(set(self.disciplines().values()), {'snowboard'})
        self.assertEqual(len(four_rows), len(one_row))
