from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Client.models import Client
from Coach.models import Coach, CoachLeaveRequest
from Coursekit.models import CourseTemplate
from Resorts.models import Campus
from booking.models import Payment, Reservation, ReservationGroup, SharedCourseClass


class ScheduleRosterTests(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.day = timezone.localdate() + timedelta(days=2)
        self.booking_1.date = self.day
        self.booking_1.save(update_fields=['date'])
        self.reservation.is_preferred_coach = True
        self.reservation.max_ability_level = 'level3'
        self.reservation.save()
        Payment.objects.create(reservation_group=self.group, status='paid')
        self.empty = Coach.objects.create(client=self.client_tenant, name='同名教練')
        self.empty.campuses.add(self.campus)
        self.coach.name = '同名教練'
        self.coach.save()
        self.other_campus = Campus.objects.create(client=self.client_tenant, name='B', code='b')
        self.outside = Coach.objects.create(client=self.client_tenant, name='B教練')
        self.outside.campuses.add(self.other_campus)
        foreign = Client.objects.create(name='Other', internal_code='other')
        self.foreign = Coach.objects.create(client=foreign, name='外公司教練')
        self.foreign.campuses.add(self.campus)
        self.leave = CoachLeaveRequest.objects.create(coach=self.empty,
            start_date=self.day - timedelta(days=1), end_date=self.day + timedelta(days=1),
            reason='PRIVATE-MEDICAL-REASON', status='approved')
        self.api = APIClient()
        self.api.force_authenticate(User.objects.create_superuser('roster-hq', password='qa'))
        self.params = {'start': self.day.isoformat(), 'end': self.day.isoformat()}

    def get(self, **headers):
        result = self.api.get('/api/admin/snowland/bookings/', self.params, **headers)
        self.assertEqual(result.status_code, 200, result.data)
        return result.data['data']

    def test_roster_includes_empty_coach_and_keeps_duplicate_names_distinct(self):
        data = self.get(HTTP_X_CAMPUS_ID=str(self.campus.pk))
        self.assertCountEqual([row['id'] for row in data['coaches']], [self.coach.pk, self.empty.pk])
        event = next(row for row in data['list'] if row['id'] == self.booking_1.pk)
        self.assertEqual(event['coach_id'], self.coach.pk)
        self.assertEqual(event['ability_level'], 'level3')
        self.assertTrue(event['is_preferred_coach'])

    def test_leave_names_and_clipped_dates_without_private_reasons(self):
        data = self.get(HTTP_X_CAMPUS_ID=str(self.campus.pk))
        self.assertEqual(data['leaves'], [{'coach_id': self.empty.pk, 'coach_name': '同名教練',
            'start_date': self.day.isoformat(), 'end_date': self.day.isoformat()}])
        self.assertNotIn('PRIVATE-MEDICAL-REASON', str(data))
        for status in ('pending', 'rejected', 'cancelled'):
            self.leave.status = status
            self.leave.save()
            self.assertEqual(self.get()['leaves'], [])

    def test_manager_roster_and_leave_range_do_not_leak_other_campus_or_future(self):
        manager = User.objects.create_user('roster-manager')
        profile = manager.userprofile
        profile.is_manager = True
        profile.manager_client = self.client_tenant
        profile.role = 'campus_manager'
        profile.admin_permissions = ['scheduling']
        profile.save()
        profile.campuses.add(self.campus)
        self.api.force_authenticate(manager)
        data = self.get()
        self.assertCountEqual([row['id'] for row in data['coaches']], [self.coach.pk, self.empty.pk])
        self.params = {'start': (self.day + timedelta(days=11)).isoformat(),
                       'end': (self.day + timedelta(days=20)).isoformat()}
        data = self.get()
        self.assertEqual(data['coaches'], [])
        self.assertEqual(data['leaves'], [])

    def test_no_date_range_does_not_expand_all_leave_history(self):
        self.params = {}
        self.assertEqual(self.get()['leaves'], [])

    def test_headquarters_all_campuses_still_excludes_foreign_company(self):
        data = self.get()
        self.assertCountEqual([row['id'] for row in data['coaches']],
            [self.coach.pk, self.empty.pk, self.outside.pk])

    def test_roster_uses_inclusive_employment_overlap_without_omitting_already_assigned_lessons(self):
        self.empty.employment_start = self.day + timedelta(days=1)
        self.empty.save(update_fields=['employment_start'])
        self.coach.employment_end = self.day - timedelta(days=1)
        self.coach.save(update_fields=['employment_end'])
        campus = {'HTTP_X_CAMPUS_ID': str(self.campus.pk)}

        data = self.get(**campus)
        self.assertEqual(data['coaches'], [])
        self.assertEqual(next(row for row in data['list'] if row['id'] == self.booking_1.pk)['coach_id'], self.coach.pk)
        self.assertEqual(data['daily_summary'], [{
            'date': self.day.isoformat(), 'total_coaches': 0, 'booked_coaches': 0,
            'leave_coaches': 0, 'free_coaches': 0,
        }])

        self.params = {'start': self.coach.employment_end.isoformat(), 'end': self.empty.employment_start.isoformat()}
        data = self.get(**campus)
        self.assertCountEqual([row['id'] for row in data['coaches']], [self.coach.pk, self.empty.pk])
        self.assertEqual([row['total_coaches'] for row in data['daily_summary']], [1, 0, 1])

    def test_departure_preview_lists_future_assigned_lessons_after_last_day_and_does_not_save(self):
        self.reservation.status = 'manually_assigned'
        self.reservation.save(update_fields=['status'])
        self.booking_2.date = self.day - timedelta(days=1)
        self.booking_2.save(update_fields=['date'])
        later = self.reservation.bookings.create(
            date=self.day + timedelta(days=1), start_time=self.booking_1.start_time,
            end_time=self.booking_1.end_time, course_name='QA 下週課程', is_scheduled=True,
        )
        url = f'/api/admin/snowland/coaches/{self.coach.pk}/employment-end-preview/'
        result = self.api.post(url, {'employment_end': str(self.day)}, format='json')
        self.assertEqual(result.status_code, 200, getattr(result, 'data', None))
        data = result.data['data']
        self.assertEqual(data['lesson_count'], 1)
        self.assertEqual([lesson['date'] for lesson in data['lessons']], [later.date.isoformat()])
        self.assertEqual(data['lessons'][0]['course_name'], later.course_name)
        self.assertEqual(data['lessons'][0]['order_numbers'], [self.group.order_number])
        self.coach.refresh_from_db()
        later.refresh_from_db()
        self.assertIsNone(self.coach.employment_end)
        self.assertTrue(later.is_scheduled)

    def test_departure_preview_does_not_expose_another_company(self):
        url = f'/api/admin/snowland/coaches/{self.foreign.pk}/employment-end-preview/'
        result = self.api.post(url, {'employment_end': str(self.day)}, format='json')
        self.assertEqual(result.status_code, 404)

    def test_departure_preview_separates_pending_designations_and_respects_campus_scope(self):
        self.reservation.status = 'manually_assigned'
        self.reservation.save(update_fields=['status'])
        self.booking_2.date = self.day - timedelta(days=1)
        self.booking_2.save(update_fields=['date'])
        for campus, title in [(self.campus, 'QA 本校區待排'), (self.other_campus, 'QA 其他校區待排')]:
            order = ReservationGroup.objects.create(client=self.client_tenant, campus=campus)
            reservation = Reservation.objects.create(
                group=order, resort=self.resort, course_type=self.course_type, preferred_coach=self.coach,
                is_preferred_coach=True, status='created',
            )
            reservation.bookings.create(date=self.day, start_time=self.booking_1.start_time,
                                        end_time=self.booking_1.end_time, course_name=title)
        url = f'/api/admin/snowland/coaches/{self.coach.pk}/employment-end-preview/'
        payload = {'employment_end': str(self.day - timedelta(days=1))}
        response = self.api.post(url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        unscoped = response.data['data']
        self.assertFalse(unscoped['campus_limited'])
        self.assertEqual((unscoped['lesson_count'], unscoped['pending_designated_count']), (1, 2))

        manager = User.objects.create_user('departure-manager')
        profile = manager.userprofile
        profile.is_manager = True
        profile.manager_client = self.client_tenant
        profile.role = 'campus_manager'
        profile.admin_permissions = ['coach_directory']
        profile.save()
        profile.campuses.add(self.campus)
        self.api.force_authenticate(manager)
        response = self.api.post(url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        scoped = response.data['data']
        self.assertTrue(scoped['campus_limited'])
        self.assertEqual((scoped['lesson_count'], scoped['pending_designated_count']), (1, 1))
        self.assertEqual([lesson['course_name'] for lesson in scoped['pending_designated_lessons']], ['QA 本校區待排'])
        self.assertNotIn('QA 其他校區待排', str(scoped))

    def test_departure_preview_counts_a_shared_class_once_across_orders(self):
        template = CourseTemplate.objects.create(course_type=self.course_type, name='QA 團體班', duration_hours=2)
        session = SharedCourseClass.objects.create(
            client=self.client_tenant, campus=self.campus, resort=self.resort, template=template,
            date=self.day, start_time=self.booking_1.start_time, end_time=self.booking_1.end_time, status='ready',
        )
        orders = [ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus) for _ in range(2)]
        for order in orders:
            reservation = Reservation.objects.create(
                group=order, resort=self.resort, course_type=self.course_type, course_template=template,
                shared_course_class=session, preferred_coach=self.coach, status='manually_assigned',
            )
            reservation.bookings.create(date=self.day, start_time=session.start_time, end_time=session.end_time,
                                        is_scheduled=True)
        response = self.api.post(f'/api/admin/snowland/coaches/{self.coach.pk}/employment-end-preview/',
                                 {'employment_end': str(self.day - timedelta(days=1))}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['lesson_count'], 1)
        self.assertEqual(response.data['data']['lessons'][0]['order_numbers'], [order.order_number for order in orders])
