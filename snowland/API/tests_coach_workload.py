from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Client.models import Client
from API.admin_views import SCHEDULED_RESERVATION_STATUSES
from API.coach_workload import report_discipline, workload_lessons
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Resorts.models import Campus, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup, SchedulingRun, SharedCourseClass


class CoachWorkloadFixture(TestCase):
    url = '/api/admin/snowland/bookings/coach-workload/'

    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.today = timezone.localdate()
        self.day = self.today + timedelta(days=2)
        self.booking_1.date = self.day
        self.booking_1.save(update_fields=['date'])
        self.empty_coach = self.make_coach('QA 零堂教練')
        self.empty_coach.auto_assignment_enabled = False
        self.empty_coach.save(update_fields=['auto_assignment_enabled'])
        self.second_campus = Campus.objects.create(client=self.client_tenant, name='QA 西校區', code='west')
        self.second_resort = Resorts.objects.create(client=self.client_tenant, name='west', display_name='QA 西雪場')
        self.second_campus.resorts.add(self.second_resort)
        self.outside_coach = self.make_coach('QA 西校區教練', campus=self.second_campus)
        CoachResort.objects.create(coach=self.coach, resort=self.resort, resort_priority=2, assignment_score=4)
        CoachCourseLevel.objects.create(coach=self.coach, course_type=self.course_type,
                                       ability_levels=['entry', 'level3'], price_level='Lv2', course_order=3)
        self.hq = User.objects.create_superuser('qa-workload-hq', password='local-qa-only')
        self.api = APIClient()
        self.api.force_authenticate(self.hq)

    def make_coach(self, name, campus=None):
        coach = Coach.objects.create(client=self.client_tenant, name=name)
        coach.campuses.add(campus or self.campus)
        return coach

    def add_lesson(self, *, coach=None, campus=None, resort=None, day=None, starts=12, ends=13,
                   status='auto_assigned', specified=False, payment=None, shared=None,
                   name='QA 滑雪課程', is_scheduled=True, course_type=None, kind=''):
        group = ReservationGroup.objects.create(
            client=self.client_tenant, campus=campus or self.campus,
            booking_contact={'name': 'QA 假聯絡人', 'phone': '0900-000-001', 'email': 'qa-contact@example.test'},
        )
        reservation = Reservation.objects.create(
            group=group, resort=resort or self.resort, course_type=course_type or self.course_type,
            preferred_coach=coach or self.coach, status=status, is_preferred_coach=specified,
            shared_course_class=shared, number_of_people=1,
        )
        if payment:
            Payment.objects.create(reservation_group=group, status=payment)
        return Booking.objects.create(
            reservation=reservation, date=day or self.day, start_time=time(starts), end_time=time(ends),
            course_name=name, course_type=kind, is_scheduled=is_scheduled,
        )

    def make_staff(self, role, permissions):
        user = User.objects.create_user(f'qa-workload-{role}')
        profile = user.userprofile
        profile.is_manager = True
        profile.manager_client = self.client_tenant
        profile.role = role
        profile.admin_permissions = permissions
        profile.save()
        profile.campuses.add(self.campus)
        return user

    def get_report(self, start=None, end=None, resort=None, campus='all'):
        params = {'start': start or self.day.isoformat(), 'end': end or self.day.isoformat()}
        if resort is not None:
            params['resort_id'] = resort
        response = self.api.get(self.url, params, HTTP_X_CAMPUS_ID=str(campus))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']


class CoachWorkloadTests(CoachWorkloadFixture):
    def test_status_totals_zero_roster_and_current_settings(self):
        self.add_lesson(starts=12, ends=14, specified=True)
        self.add_lesson(starts=14, ends=15, status='pending_coach_confirmation', payment='unpaid')
        for status in ('created', 'cancelled', 'deleted', 'auto_assignment_failed'):
            self.add_lesson(status=status)
        for payment in ('expired', 'refunded'):
            self.add_lesson(payment=payment)
        self.add_lesson(is_scheduled=False)
        self.add_lesson(starts=14, ends=14)
        self.add_lesson(name='QA 雪地攝影')
        self.add_lesson(day=self.day + timedelta(days=1))
        report = self.get_report(campus=self.campus.pk)
        first, second = report['coaches']
        self.assertEqual(first['id'], self.coach.pk)
        self.assertEqual((first['lesson_count'], first['assigned_seconds'], first['completed_seconds'],
                          first['pending_seconds'], first['specified_seconds']), (3, 18000, 7200, 3600, 7200))
        self.assertEqual(first['settings']['resorts'][0]['weight'], 4)
        self.assertEqual(first['settings']['courses'][0]['ability_levels'], ['level1', 'level3'])
        self.assertEqual(second['id'], self.empty_coach.pk)
        self.assertEqual(second['assigned_seconds'], 0)
        self.assertFalse(second['settings']['auto_assignment_enabled'])

    def test_shared_class_counts_once_and_completed_takes_precedence(self):
        template = CourseTemplate.objects.create(course_type=self.course_type, name='QA 團體班', duration_hours=1, max_capacity=6)
        shared = SharedCourseClass.objects.create(
            client=self.client_tenant, campus=self.campus, resort=self.resort, template=template,
            date=self.day, start_time=time(12), end_time=time(13), status='ready', ability_level='no_exp',
        )
        self.add_lesson(shared=shared, status='pending_coach_confirmation')
        self.add_lesson(shared=shared, status='auto_assigned')
        self.add_lesson(shared=shared, status='completed')
        row = self.get_report()['coaches'][0]
        self.assertEqual((row['lesson_count'], row['assigned_seconds'], row['completed_seconds'],
                          row['pending_seconds']), (2, 10800, 10800, 0))

    def test_expired_payment_keeps_completed_teaching_history(self):
        self.add_lesson(starts=15, ends=16, status='completed', payment='expired')
        self.add_lesson(starts=16, ends=17, payment='expired')
        row = self.get_report()['coaches'][0]
        self.assertEqual((row['lesson_count'], row['assigned_seconds'], row['completed_seconds']),
                         (2, 10800, 10800))

    def test_scope_filter_retains_history_and_uses_latest_payment(self):
        self.add_lesson(coach=self.outside_coach, campus=self.second_campus, resort=self.second_resort)
        self.add_lesson(coach=self.outside_coach)
        paid_then_refunded = self.add_lesson(payment='paid')
        Payment.objects.create(reservation_group=paid_then_refunded.reservation.group, status='refunded')
        foreign = Client.objects.create(name='QA Foreign', internal_code='qa-foreign')
        foreign_coach = Coach.objects.create(client=foreign, name='Foreign name')
        foreign_coach.campuses.add(self.campus)
        self.add_lesson(coach=foreign_coach)
        result = self.get_report(campus=self.campus.pk)
        rows = {row['id']: row for row in result['coaches']}
        self.assertNotIn(foreign_coach.pk, rows)
        self.assertEqual(rows[self.coach.pk]['assigned_seconds'], 7200)
        self.assertEqual(rows[self.outside_coach.pk]['assigned_seconds'], 3600)
        self.assertIsNone(rows[self.outside_coach.pk]['settings'])
        self.assertIsNone(rows[self.outside_coach.pk]['leave_days'])
        self.assertEqual([resort['id'] for resort in result['resorts']], [self.resort.pk])
        west_report = self.get_report(resort=self.second_resort.pk)
        self.assertEqual([(row['id'], row['assigned_seconds']) for row in west_report['coaches']],
                         [(self.outside_coach.pk, 3600)])

    def test_workload_denies_other_staff_even_with_scheduling_permission(self):
        params = {'start': self.day, 'end': self.day}
        for role in ('assistant', 'staff'):
            with self.subTest(role=role):
                user = self.make_staff(role, ['scheduling', 'coach_directory'])
                self.api.force_authenticate(user)
                self.assertEqual(self.api.get('/api/admin/snowland/bookings/', params).status_code, 200)
                response = self.api.get(self.url, params)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.data['detail'], '只有總部與校區主管可以查看教練排課統計')

        for user in (self.coach_user, None):
            self.api.force_authenticate(user)
            self.assertEqual(self.api.get(self.url, params).status_code, 403)

    def test_scheduler_metrics_use_execution_date_and_never_mix_tenants(self):
        other = Client.objects.create(name='Other metrics tenant', internal_code='other-metrics')
        today = timezone.localdate()
        at = timezone.make_aware(timezone.datetime.combine(today, time(0, 5)))
        for client, when, elapsed_ms, source in (
            (self.client_tenant, at, 200, 'checkout'),
            (self.client_tenant, at, 400, 'checkout'),
            (self.client_tenant, at, 800, 'console'),
            (self.client_tenant, at - timedelta(days=1), 90000, 'checkout'),
            (other, at, 90000, 'checkout'),
        ):
            SchedulingRun.objects.create(client=client, started_at=when, elapsed_ms=elapsed_ms, source=source)
        report = self.get_report(start=today, end=today, campus=self.campus.pk)
        self.assertEqual(report['scheduling_metrics'], [
            {'source': 'checkout', 'run_count': 2, 'average_ms': 300.0},
            {'source': 'console', 'run_count': 1, 'average_ms': 800.0},
            {'source': 'rejection', 'run_count': 0, 'average_ms': None},
        ])

    def test_console_ai_action_records_one_run_and_write_failure_is_nonfatal(self):
        url = f'/api/admin/snowland/orders/{self.group.pk}/'
        with patch('booking.scheduler.assign_coachs', return_value=(True, {})) as assign:
            self.assertEqual(self.api.put(url, {'action': 'schedule'}, format='json').status_code, 200)
            assign.assert_not_called()
            self.assertFalse(SchedulingRun.objects.exists())
            self.reservation.status = 'created'
            self.reservation.preferred_coach = None
            self.reservation.save(update_fields=['status', 'preferred_coach'])
            response = self.api.put(url, {'action': 'schedule'}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            assign.assert_called_once()
            self.assertEqual(SchedulingRun.objects.get().source, 'console')
            with patch('booking.scheduling_metrics.SchedulingRun.objects.bulk_create', side_effect=DatabaseError):
                response = self.api.put(url, {'action': 'schedule'}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(SchedulingRun.objects.count(), 1)

    def test_leave_days_are_clipped_deduplicated_and_private(self):
        for offset in (-1, 0):
            CoachLeaveRequest.objects.create(coach=self.empty_coach, start_date=self.day + timedelta(days=offset),
                                             end_date=self.day + timedelta(days=1), status='approved',
                                             reason='PRIVATE QA REASON')
        CoachLeaveRequest.objects.create(coach=self.empty_coach, start_date=self.day + timedelta(days=2),
                                         end_date=self.day + timedelta(days=2), status='pending')
        report = self.get_report(end=self.day + timedelta(days=2))
        row = next(coach for coach in report['coaches'] if coach['id'] == self.empty_coach.pk)
        self.assertEqual(row['leave_days'], 2)
        self.assertNotIn('PRIVATE QA REASON', str(report))

    def test_invalid_or_excessive_range_and_resort_return_400(self):
        for params in ({}, {'start': 'bad', 'end': self.day},
                       {'start': self.day, 'end': self.day - timedelta(days=1)},
                       {'start': self.day, 'end': self.day + timedelta(days=366)},
                       {'start': self.day, 'end': self.day, 'resort_id': '9' * 25}):
            with self.subTest(params=params):
                self.assertEqual(self.api.get(self.url, params).status_code, 400)


def previous_totals(*, tenant, campus_ids, start, end, resort):
    """Copy of the pre-drill-down aggregation loop, used to prove totals did not change."""
    from collections import defaultdict
    slots_by_coach = defaultdict(dict)
    lessons = workload_lessons(tenant=tenant, campus_ids=campus_ids, start=start, end=end, resort=resort,
                               schedule_statuses=SCHEDULED_RESERVATION_STATUSES)
    for pk, coach_id, shared_id, day, starts, ends, status, specified in lessons.values_list(
        'pk', 'reservation__preferred_coach_id', 'reservation__shared_course_class_id',
        'date', 'start_time', 'end_time', 'reservation__status', 'reservation__is_preferred_coach',
    ):
        duration = (datetime.combine(day, ends) - datetime.combine(day, starts)).total_seconds()
        if duration <= 0:
            continue
        key = (shared_id, day, starts, ends) if shared_id else (pk,)
        slots = slots_by_coach[coach_id]
        rank = 2 if status == 'completed' else 0 if status == 'pending_coach_confirmation' else 1
        old_rank, _, old_specified = slots.get(key, (rank, duration, False))
        slots[key] = (max(rank, old_rank), int(duration), bool(specified or old_specified))
    return {coach_id: (
        len(slots), sum(s for _, s, _ in slots.values()), sum(s for r, s, _ in slots.values() if r == 2),
        sum(s for r, s, _ in slots.values() if r == 0), sum(s for _, s, sp in slots.values() if sp),
    ) for coach_id, slots in slots_by_coach.items()}


class CoachWorkloadDetailTests(CoachWorkloadFixture):
    """Drill-down, until-today and discipline split for the coach workload report."""

    def setUp(self):
        super().setUp()
        self.ski_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.client_tenant, name='雙板 Ski'), name='初階')
        self.school_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.client_tenant, name='Ski School'), name='Kids')
        self.plain_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.client_tenant, name='滑雪'), name='兒童課程')

    def lessons_url(self, coach):
        return f'{self.url}{coach.pk}/lessons/'

    def get_lessons(self, coach=None, campus='all', **params):
        params = {'start': self.day.isoformat(), 'end': self.day.isoformat(), **params}
        response = self.api.get(self.lessons_url(coach or self.coach), params, HTTP_X_CAMPUS_ID=str(campus))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def add_mixed_lessons(self):
        template = CourseTemplate.objects.create(course_type=self.course_type, name='QA 共用班', duration_hours=1,
                                                 max_capacity=6)
        shared = SharedCourseClass.objects.create(
            client=self.client_tenant, campus=self.campus, resort=self.resort, template=template,
            date=self.day, start_time=time(16), end_time=time(17), status='ready', ability_level='no_exp',
        )
        for status in ('pending_coach_confirmation', 'auto_assigned', 'completed'):
            self.add_lesson(shared=shared, status=status, starts=16, ends=17)
        self.add_lesson(starts=12, ends=14, specified=True, course_type=self.ski_type)
        self.add_lesson(starts=14, ends=15, status='pending_coach_confirmation', payment='unpaid',
                        course_type=self.plain_type, name='QA 兒童團')
        self.add_lesson(starts=8, ends=9, payment='expired')
        self.add_lesson(starts=8, ends=9, status='completed', payment='refunded', course_type=self.school_type)
        self.add_lesson(coach=self.outside_coach, campus=self.second_campus, resort=self.second_resort,
                        course_type=self.ski_type)
        self.add_lesson(coach=self.outside_coach)

    def test_totals_match_previous_aggregation_and_keep_existing_fields(self):
        self.add_mixed_lessons()
        for campus, campus_ids in (('all', None), (self.campus.pk, [self.campus.pk])):
            with self.subTest(campus=campus):
                report = self.get_report(campus=campus)
                expected = previous_totals(tenant=self.client_tenant, campus_ids=campus_ids, start=self.day,
                                           end=self.day, resort=None)
                self.assertTrue(expected)
                for row in report['coaches']:
                    self.assertEqual(
                        (row['lesson_count'], row['assigned_seconds'], row['completed_seconds'],
                         row['pending_seconds'], row['specified_seconds']),
                        expected.get(row['id'], (0, 0, 0, 0, 0)))
                    self.assertTrue({'leave_days', 'settings', 'discipline_seconds', 'discipline_lessons'} <= row.keys())
                    self.assertEqual(sum(row['discipline_seconds'].values()), row['assigned_seconds'])
                    self.assertEqual(sum(row['discipline_lessons'].values()), row['lesson_count'])

    def test_discipline_split_keeps_unknown_separate(self):
        self.add_mixed_lessons()
        row = next(item for item in self.get_report()['coaches'] if item['id'] == self.coach.pk)
        # fixture 09-11 completed (單板) + shared 16-17 (單板) | 12-14 雙板 + 08-09 Ski School | 14-15 滑雪/兒童
        self.assertEqual(row['discipline_seconds'], {'snowboard': 10800, 'ski': 10800, 'unknown': 3600})
        self.assertEqual(row['discipline_lessons'], {'snowboard': 2, 'ski': 2, 'unknown': 1})

    def test_report_discipline_names(self):
        for texts, expected in (
            (('Ski School', 'Kids'), 'ski'), (('單板 Snowboard',), 'snowboard'), (('雙板 Ski', '初階'), 'ski'),
            (('滑雪', '兒童課程', '', 'QA 兒童團'), 'unknown'), (('SNOWBOARD',), 'snowboard'),
            (('滑雪', '單板課程'), 'snowboard'), (('滑雪', '雙板課程'), 'ski'), (('family-ski-lesson',), 'ski'),
            (('Skiing',), 'unknown'), (('Skidoo',), 'unknown'), (('雙板', 'Snowboard'), 'snowboard'),
            (('',), 'unknown'), ((None,), 'unknown'),
        ):
            with self.subTest(texts=texts):
                self.assertEqual(report_discipline(*texts), expected)

    def test_until_today_clips_end_to_taipei_today(self):
        today = timezone.localdate(timezone=ZoneInfo('Asia/Taipei'))
        self.add_lesson(day=today - timedelta(days=1))
        self.add_lesson(day=today, starts=8, ends=10)
        self.add_lesson(day=today + timedelta(days=1), starts=8, ends=11)
        params = {'start': (today - timedelta(days=1)).isoformat(), 'end': (today + timedelta(days=1)).isoformat()}
        full = self.api.get(self.url, params).data['data']
        clipped = self.api.get(self.url, {**params, 'until_today': '1'}).data['data']
        row = lambda report: next(item for item in report['coaches'] if item['id'] == self.coach.pk)
        self.assertEqual((full['end'], full['until_today'], row(full)['assigned_seconds']),
                         (params['end'], False, 6 * 3600))
        self.assertEqual((clipped['end'], clipped['until_today'], row(clipped)['assigned_seconds']),
                         (today.isoformat(), True, 3 * 3600))
        lessons = self.api.get(self.lessons_url(self.coach), {**params, 'until_today': 'true'}).data['data']
        self.assertEqual(lessons['total_seconds'], 3 * 3600)
        future = self.api.get(self.url, {'start': (today + timedelta(days=1)).isoformat(),
                                         'end': params['end'], 'until_today': '1'}).data['data']
        self.assertFalse(future['has_visible_dates'])
        self.assertEqual(future['coaches'], [])

    def test_lesson_rows_add_up_to_report_and_hide_personal_data(self):
        self.add_mixed_lessons()
        for campus in ('all', self.campus.pk):
            report = {row['id']: row for row in self.get_report(campus=campus)['coaches']}
            for coach in (self.coach, self.outside_coach, self.empty_coach):
                with self.subTest(campus=campus, coach=coach.name):
                    detail = self.get_lessons(coach, campus=campus)
                    self.assertEqual(detail['total_seconds'], report[coach.pk]['assigned_seconds'])
                    self.assertEqual(sum(row['seconds'] for row in detail['lessons']), report[coach.pk]['assigned_seconds'])
                    self.assertEqual(len(detail['lessons']), report[coach.pk]['lesson_count'])
        detail = self.get_lessons()
        shared = [row for row in detail['lessons'] if row['shared_class']]
        self.assertEqual(len(shared), 1)
        self.assertEqual((shared[0]['merged_rows'], shared[0]['status'], shared[0]['seconds']), (3, 'completed', 3600))
        ski = next(row for row in detail['lessons'] if row['start_time'] == '12:00')
        group = Booking.objects.get(pk=ski['booking_id']).reservation.group
        self.assertEqual(ski['order_sn'], f'{group.created_at:%Y%m%d}-{group.pk:04d}')
        self.assertEqual((ski['end_time'], ski['seconds'], ski['discipline'], ski['specified'], ski['campus'],
                          ski['resort'], ski['payment_status']),
                         ('14:00', 7200, 'ski', True, self.campus.name, 'Tomamu', 'unpaid'))
        unknown = next(row for row in detail['lessons'] if row['start_time'] == '14:00')
        self.assertEqual((unknown['discipline'], unknown['status'], unknown['status_label'], unknown['payment_status_label']),
                         ('unknown', 'pending_coach_confirmation', '等待教練確認', '未付款'))
        self.assertEqual([row['date'] + row['start_time'] for row in detail['lessons']],
                         sorted(row['date'] + row['start_time'] for row in detail['lessons']))
        text = str(detail)
        for private in ('QA 假聯絡人', '0900-000-001', 'example.test', 'student', '測試訂單'):
            self.assertNotIn(private, text)

    def test_lessons_deny_other_staff_and_require_same_tenant_coach(self):
        params = {'start': self.day, 'end': self.day}
        for role in ('assistant', 'staff'):
            with self.subTest(role=role):
                self.api.force_authenticate(self.make_staff(role, ['scheduling', 'coach_directory']))
                response = self.api.get(self.lessons_url(self.coach), params)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.data['detail'], '只有總部與校區主管可以查看教練排課統計')
        for user in (self.coach_user, None):
            self.api.force_authenticate(user)
            self.assertEqual(self.api.get(self.lessons_url(self.coach), params).status_code, 403)
        self.api.force_authenticate(self.hq)
        foreign = Client.objects.create(name='QA Foreign', internal_code='qa-foreign')
        foreign_coach = Coach.objects.create(client=foreign, name='QA 外租戶教練')
        self.assertEqual(self.api.get(self.lessons_url(foreign_coach), params).status_code, 404)
        self.assertEqual(self.api.get(f'{self.url}999999999/lessons/', params).status_code, 404)
        for bad in ({}, {'start': self.day, 'end': self.day + timedelta(days=366)}, {**params, 'resort_id': 'x'}):
            with self.subTest(bad=bad):
                self.assertEqual(self.api.get(self.lessons_url(self.coach), bad).status_code, 400)

    def test_workload_roles_and_tenant_campus_isolation(self):
        params = {'start': self.day, 'end': self.day}
        west_lesson = self.add_lesson(coach=self.coach, campus=self.second_campus, resort=self.second_resort)
        assigned_here = self.add_lesson(coach=self.outside_coach)
        outside_only = self.make_coach('QA 僅西校區教練', campus=self.second_campus)
        self.add_lesson(coach=outside_only, campus=self.second_campus, resort=self.second_resort)

        def manager(code, client, role, campus=None, *, all_campuses=False):
            user = User.objects.create_user(code)
            membership = TenantStaffMembership.objects.create(
                client=client, user=user, role=role, is_manager=True,
                all_campuses=all_campuses, admin_permissions=['scheduling'],
            )
            if campus is not None:
                membership.campuses.add(campus)
            return user

        school_hq = manager('workload-school-hq', self.client_tenant, 'hq_admin', all_campuses=True)
        campus_manager = manager(
            'workload-campus-manager', self.client_tenant, 'campus_manager', self.campus, all_campuses=True,
        )
        campus_principal = manager(
            'workload-campus-principal', self.client_tenant, 'campus_principal', self.campus,
        )
        other_school = Client.objects.create(name='QA 第二學校', internal_code='workload-second-school')
        other_campus = Campus.objects.create(client=other_school, name='QA 第二學校校區', code='other')
        other_hq = manager('workload-other-hq', other_school, 'hq_admin', all_campuses=True)
        other_coach = Coach.objects.create(client=other_school, name='QA 第二學校教練')
        other_coach.campuses.add(other_campus)
        foreign_url = self.url.replace('/snowland/', '/workload-second-school/')
        own_detail = self.lessons_url(self.coach)
        foreign_detail = f'{foreign_url}{other_coach.pk}/lessons/'
        lesson_without_matching_roster = self.lessons_url(self.outside_coach)
        west_only_detail = self.lessons_url(outside_only)

        root_summary = self.get_report()
        root_details = self.get_lessons()
        self.assertIn(west_lesson.pk, [row['booking_id'] for row in root_details['lessons']])
        self.assertEqual(self.api.get(foreign_detail, params).status_code, 200)

        self.api.force_authenticate(school_hq)
        hq_summary = self.get_report()
        self.assertTrue(root_summary.pop('can_export_resort_daily'))
        self.assertFalse(hq_summary.pop('can_export_resort_daily'))
        self.assertEqual(hq_summary, root_summary)
        self.assertEqual(self.get_lessons(), root_details)
        self.assertEqual(self.api.get(foreign_url, params).status_code, 403)
        self.assertEqual(self.api.get(foreign_detail, params).status_code, 403)
        self.assertEqual(self.api.get(self.lessons_url(other_coach), params).status_code, 404)

        for actor in (campus_manager, campus_principal):
            with self.subTest(actor=actor.username):
                self.api.force_authenticate(actor)
                summary = self.get_report()
                details = self.get_lessons()
                self.assertEqual([row['id'] for row in summary['resorts']], [self.resort.pk])
                self.assertNotIn(outside_only.pk, [row['id'] for row in summary['coaches']])
                self.assertNotIn('scheduling_metrics', summary)
                self.assertNotIn('scheduling_season', summary)
                self.assertTrue(all(row['settings'] is None for row in summary['coaches']))
                self.assertFalse(summary['can_export_resort_daily'])
                self.assertNotIn(west_lesson.pk, [row['booking_id'] for row in details['lessons']])
                self.assertEqual(details['total_seconds'], next(
                    row['assigned_seconds'] for row in summary['coaches'] if row['id'] == self.coach.pk
                ))
                assigned_detail = self.api.get(lesson_without_matching_roster, params)
                self.assertEqual(assigned_detail.status_code, 200, assigned_detail.data)
                self.assertEqual([row['booking_id'] for row in assigned_detail.data['data']['lessons']],
                                 [assigned_here.pk])
                self.assertEqual(self.api.get(west_only_detail, params).status_code, 404)
                for url in (self.url, own_detail):
                    self.assertEqual(self.api.get(url, {**params, 'campus_id': self.second_campus.pk}).status_code, 403)
                    self.assertEqual(self.api.get(url, params, HTTP_X_CAMPUS_ID=str(self.second_campus.pk)).status_code, 403)
                    self.assertEqual(self.api.get(url, {**params, 'resort_id': self.second_resort.pk}).status_code, 400)

        self.api.force_authenticate(self.coach_user)
        for url in (self.url, own_detail):
            self.assertEqual(self.api.get(url, params).status_code, 403)

        self.api.force_authenticate(other_hq)
        for url in (self.url, own_detail):
            self.assertEqual(self.api.get(url, params).status_code, 403)
        own_school_report = self.api.get(foreign_url, params)
        self.assertEqual(own_school_report.status_code, 200, own_school_report.data)
        self.assertEqual([row['id'] for row in own_school_report.data['data']['coaches']], [other_coach.pk])
        self.assertEqual(self.api.get(foreign_detail, params).status_code, 200)
        self.assertEqual(self.api.get(foreign_url, params, HTTP_X_CAMPUS_ID=str(self.campus.pk)).status_code, 403)

    def test_lessons_follow_campus_and_resort_scope(self):
        self.add_mixed_lessons()
        self.assertEqual(len(self.get_lessons(self.outside_coach)['lessons']), 2)
        self.assertEqual(len(self.get_lessons(self.outside_coach, campus=self.campus.pk)['lessons']), 1)
        west = self.get_lessons(self.outside_coach, resort_id=self.second_resort.pk)['lessons']
        self.assertEqual([(row['resort'], row['campus']) for row in west], [('QA 西雪場', 'QA 西校區')])
