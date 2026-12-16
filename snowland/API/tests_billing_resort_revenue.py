from datetime import time, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coursekit.models import CourseCategory, CourseType
from Resorts.models import Campus, OperatingPolicy, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup


class BillingResortRevenueTests(TestCase):
    """The revenue report reads Reservation.billing_resort; an empty, unfixed field keeps the old resort logic."""

    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.resort_a = Resorts.objects.create(client=self.tenant, name='a', display_name='A 雪場')
        self.resort_b = Resorts.objects.create(client=self.tenant, name='b', display_name='B 雪場')
        campus = Campus.objects.create(client=self.tenant, name='A 校區', code='a')
        campus.resorts.add(self.resort_a, self.resort_b)
        OperatingPolicy.objects.create(client=self.tenant)
        self.root = User.objects.create_superuser('root', 'root@example.com', 'test-password')
        student = User.objects.create_user('student', 'student@example.test')
        course_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.tenant, name='單板'), name='初階')
        group = ReservationGroup.objects.create(client=self.tenant, campus=campus, user=student, name='假資料訂單')
        self.reservation = Reservation.objects.create(
            group=group, resort=self.resort_b, course_type=course_type, status='completed', number_of_people=2,
            course_fee=10000)
        Booking.objects.create(
            reservation=self.reservation, course_type='單板', course_name='初階',
            date=timezone.localdate() - timedelta(days=2), start_time=time(9), end_time=time(11), is_scheduled=True)
        Payment.objects.create(reservation_group=group, user=student, status='paid', payment_method='bank_transfer')

    def revenue(self, resort):
        params = {'period': 'custom', 'start_date': (timezone.localdate() - timedelta(days=30)).isoformat(),
                  'end_date': (timezone.localdate() + timedelta(days=10)).isoformat(), 'date_basis': 'completed',
                  'resort_id': resort.pk}
        api = APIClient()
        api.force_authenticate(self.root)
        response = api.get('/api/admin/snowland/dashboard/', params, HTTP_X_CAMPUS_ID='all')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['stats']['revenue']

    def test_empty_field_keeps_the_resort_logic(self):
        self.assertEqual((self.revenue(self.resort_b), self.revenue(self.resort_a)), (10000, 0))

    def test_fixed_billing_resort_wins_over_the_current_resort(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(billing_resort=self.resort_a, billing_resort_fixed=True)
        self.assertEqual((self.revenue(self.resort_a), self.revenue(self.resort_b)), (10000, 0))
