from datetime import date, time
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from API.admin_serializers import BookingScheduleAdminSerializer
from API.admin_views import _add_schedule_order_days
from Client.models import Client
from Coach.models import Coach
from Coursekit.models import CourseCategory, CourseType
from Resorts.models import Campus, EquipmentAssistanceTimeSlot, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup


class ScheduleOrderDaysTests(TestCase):
    url = '/api/admin/snowland/bookings/'

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='測試租戶甲', internal_code='snowland')
        cls.campus = Campus.objects.create(client=cls.tenant, name='測試校區甲', code='qa-a')
        cls.resort = Resorts.objects.create(client=cls.tenant, name='resort-a', display_name='測試雪場甲')
        cls.other_resort = Resorts.objects.create(client=cls.tenant, name='resort-b', display_name='測試雪場乙')
        cls.coach = Coach.objects.create(client=cls.tenant, name='測試教練A')
        cls.coach.campuses.add(cls.campus)
        cls.group = cls.create_order(cls.tenant, cls.campus)
        cls.reservation = Reservation.objects.create(
            group=cls.group, resort=cls.resort, preferred_coach=cls.coach, status='manually_assigned',
        )
        cls.hq = User.objects.create_superuser('schedule-test-hq', password='test-password')

    @staticmethod
    def create_order(tenant, campus):
        group = ReservationGroup.objects.create(
            client=tenant, campus=campus, name='測試學員A', order_number='SCHEDULE-TEST',
        )
        Payment.objects.create(reservation_group=group, status='paid')
        return group

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.hq)

    def add_reservation(self, **changes):
        fields = {
            'group': self.group, 'resort': self.resort, 'preferred_coach': self.coach,
            'status': 'manually_assigned',
        }
        return Reservation.objects.create(**(fields | changes))

    def add_booking(self, day, reservation=None, hour=9, **changes):
        fields = {
            'reservation': reservation or self.reservation, 'date': date(2026, 12, day),
            'start_time': time(hour), 'end_time': time(hour + 2), 'course_name': '測試滑雪課程',
            'is_scheduled': True,
        }
        return Booking.objects.create(**(fields | changes))

    def get_items(self, first=1, last=31):
        response = self.api.get(self.url, {'start': f'2026-12-{first:02d}', 'end': f'2026-12-{last:02d}'})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['list']

    def assert_order_days(self, rows, days, *, consecutive=True, same_resort=True):
        dates = [f'2026-12-{day:02d}' for day in days]
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(date=row['date'], event_type=row['event_type']):
                self.assertEqual(row['order_dates'], dates)
                self.assertEqual(row['order_day_count'], len(days))
                self.assertIs(row['order_dates_consecutive'], consecutive)
                self.assertIs(row['order_same_resort'], same_resort)
                index = dates.index(row['date']) + 1 if row['event_type'] == 'course' else None
                self.assertEqual(row['order_day_index'], index)

    def test_five_consecutive_days_at_one_resort(self):
        for day in (18, 14, 17, 15, 16):
            self.add_booking(day)
        rows = self.get_items()
        self.assertEqual(len(rows), 5)
        self.assertEqual([row['order_day_index'] for row in rows], [1, 2, 3, 4, 5])
        self.assert_order_days(rows, range(14, 19))
        self.assertEqual({row['order_resort_name'] for row in rows}, {'測試雪場甲'})

    def test_gaps_and_empty_resort(self):
        self.add_booking(14)
        self.add_booking(16, self.add_reservation(resort=None))
        self.add_booking(18)
        self.assert_order_days(self.get_items(), [14, 16, 18], consecutive=False)

    def test_resort_change_across_reservations(self):
        self.add_booking(14)
        self.add_booking(15, self.add_reservation(resort=self.other_resort))
        rows = self.get_items()
        self.assert_order_days(rows, [14, 15], same_resort=False)
        self.assertEqual({row['order_resort_name'] for row in rows}, {''})

    def test_two_sessions_on_same_date_count_as_one_day(self):
        self.add_booking(14)
        self.add_booking(14, self.add_reservation(), hour=13)
        rows = self.get_items()
        self.assertEqual(len(rows), 2)
        self.assert_order_days(rows, [14])

    def test_schedule_orderer_matches_order_list_name_priority(self):
        self.add_booking(14)
        self.group.user = User.objects.create_user('qa-orderer', first_name='測試會員')
        self.group.booking_contact = {'name': ' 測試聯絡人 '}
        payment = self.group.latest_live_payment()
        payment.DataJSON = {'contact': {'name': ' 舊單聯絡人 '}}
        payment.save(update_fields=['DataJSON'])

        for contact, name, expected in (
            ({'name': ' 測試聯絡人 '}, '測試訂單', '測試聯絡人'),
            ({}, '測試訂單', '舊單聯絡人'),
            ({'name': ' '}, ' 測試訂單 ', '測試訂單'),
            ({'name': ' '}, '', '測試會員'),
        ):
            with self.subTest(expected=expected):
                self.group.booking_contact = contact
                self.group.name = name
                self.group.save(update_fields=['user', 'name', 'booking_contact'])
                row, = self.get_items()
                self.assertEqual(row['orderer_name'], expected)
                self.assertEqual(row['user_name'], '測試會員')
                self.assertEqual(row['order_number'], self.group.order_number)

    def test_small_window_keeps_order_indexes_including_unscheduled_siblings(self):
        self.add_booking(14, self.add_reservation(status='created', preferred_coach=None), is_scheduled=False)
        for day in (15, 16, 17, 18):
            self.add_booking(day)
        rows = self.get_items(16, 17)
        self.assertEqual([row['date'] for row in rows], ['2026-12-16', '2026-12-17'])
        self.assertEqual([row['order_day_index'] for row in rows], [3, 4])
        self.assert_order_days(rows, range(14, 19))

    def test_photo_and_equipment_events_get_summary_without_counting_as_ski_days(self):
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.equipment_assistance_time_slot = EquipmentAssistanceTimeSlot.objects.create(
            resort=self.resort, label='測試裝備協助', day_type='previous_day', start_time=time(8), end_time=time(8, 30),
        )
        self.reservation.save(update_fields=['equipment', 'equipment_assistance_time_slot'])
        for day in (14, 15):
            self.add_booking(day)
        category = CourseCategory.objects.create(client=self.tenant, name='測試服務', service_type='photo')
        photo_type = CourseType.objects.create(category=category, name='測試類別')
        photo = self.add_booking(16, self.add_reservation(course_type=photo_type, resort=self.other_resort))
        legacy_photo = self.add_booking(17, self.add_reservation(), course_name='測試旅拍')
        rows = self.get_items()
        self.assertEqual({row['id'] for row in rows if row['event_type'] == 'photo'}, {photo.pk, legacy_photo.pk})
        self.assertEqual([row['date'] for row in rows if row['event_type'] == 'equipment_assistance'],
                         ['2026-12-13', '2026-12-14'])
        self.assert_order_days(rows, [14, 15])
        self.assert_order_days(self.get_items(13, 13), [14, 15])

    def test_cancelled_deleted_and_soft_deleted_siblings_are_excluded(self):
        visible = self.add_booking(14)
        self.add_booking(15, self.add_reservation(status='cancelled', resort=self.other_resort))
        self.add_booking(16, self.add_reservation(status='deleted', resort=self.other_resort))
        self.add_booking(17, self.add_reservation(is_deleted=True, resort=self.other_resort))
        self.add_booking(18, is_deleted=True)
        rows = self.get_items()
        self.assertEqual([row['id'] for row in rows], [visible.pk])
        self.assert_order_days(rows, [14])

    def test_equipment_display_metadata_keeps_the_calendar_coach_summary(self):
        slot = EquipmentAssistanceTimeSlot.objects.create(
            resort=self.resort, label='測試裝備協助', day_type='previous_day', start_time=time(8), end_time=time(8, 30),
        )
        addon = self.add_reservation(equipment='purchaseAssistanceTime', equipment_assistance_time_slot=slot)
        in_course = self.add_reservation(equipment='assistDuringCourse')
        lesson = self.add_booking(14, addon)
        other_lesson = self.add_booking(14, in_course, hour=13)

        response = self.api.get(self.url, {'start': '2026-12-13', 'end': '2026-12-14'})
        self.assertEqual(response.status_code, 200)
        assistance, course, other_course = response.data['data']['list']
        self.assertLess(assistance['id'], 0)
        self.assertEqual(assistance['event_type'], 'equipment_assistance')
        self.assertEqual(assistance['equipment_assistance_day_type'], 'previous_day')
        self.assertEqual(assistance['linked_course_date'], '2026-12-14')
        self.assertEqual(assistance['linked_course'], {
            'booking_id': lesson.pk, 'course_name': lesson.course_name,
            'start_time': '09:00:00', 'end_time': '11:00:00',
        })
        self.assertEqual((course['id'], other_course['id']), (lesson.pk, other_lesson.pk))
        self.assertEqual(other_course['equipment'], 'assistDuringCourse')
        for event in (assistance, course, other_course):
            self.assertEqual(event['coach_id'], self.coach.pk)
            self.assertTrue(event['is_scheduled'])
        self.assertEqual([day['booked_coaches'] for day in response.data['data']['daily_summary']], [1, 1])
        self.assertEqual(Booking.objects.filter(reservation__in=(addon, in_course)).count(), 2)

    def test_campus_manager_only_gets_in_window_cards_and_own_order_summary(self):
        other_campus = Campus.objects.create(client=self.tenant, name='測試校區乙', code='qa-b')
        foreign = Client.objects.create(name='測試租戶乙', internal_code='other')
        foreign_campus = Campus.objects.create(client=foreign, name='測試校區丙', code='qa-c')
        # The same order number is used on all three orders.
        for tenant, campus in ((self.tenant, other_campus), (foreign, foreign_campus)):
            unrelated = self.add_reservation(group=self.create_order(tenant, campus))
            self.add_booking(19, unrelated)
        for day in (14, 15, 16, 17, 18):
            self.add_booking(day)
        self.group.user = User.objects.create_user('qa-campus-orderer', first_name='測試會員', last_name='測試姓氏')
        self.group.booking_contact = {'name': '訂單私人聯絡人'}
        self.group.save(update_fields=['user', 'booking_contact'])

        manager = User.objects.create_user('schedule-test-manager')
        profile = manager.userprofile
        profile.manager_client = self.tenant
        profile.role = 'campus_manager'
        profile.is_manager = True
        profile.admin_permissions = ['scheduling']
        profile.save()
        profile.campuses.add(self.campus)
        self.api.force_authenticate(manager)
        with patch('API.admin_views.timezone.localdate', return_value=date(2026, 12, 16)):
            rows = self.get_items()
        self.assertEqual({row['group_id'] for row in rows}, {self.group.pk})
        self.assertEqual([row['order_day_index'] for row in rows], [3, 4, 5])
        self.assert_order_days(rows, range(14, 19))
        self.assertEqual({row['orderer_name'] for row in rows}, {'測試會員'})

        profile.role = 'campus_principal'
        profile.save(update_fields=['role'])
        self.assertEqual({row['orderer_name'] for row in self.get_items()}, {'測試會員'})

    def test_summary_uses_one_query_for_multiple_groups(self):
        other_group = self.create_order(self.tenant, self.campus)
        other_reservation = self.add_reservation(group=other_group, resort=self.other_resort)
        items = []
        for group, reservation in ((self.group, self.reservation), (other_group, other_reservation)):
            for day in (14, 15):
                self.add_booking(day, reservation)
            items.append({'group_id': group.pk, 'date': '2026-12-15', 'event_type': 'course'})
        with self.assertNumQueries(1):
            _add_schedule_order_days(items, self.tenant, BookingScheduleAdminSerializer())
        self.assert_order_days(items, [14, 15])
