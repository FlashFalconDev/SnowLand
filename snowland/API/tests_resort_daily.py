import io
import zipfile
from datetime import time, timedelta

from django.contrib.auth.models import User
from openpyxl import load_workbook

from API.tests_coach_workload import CoachWorkloadFixture
from Client.models import Client, ModuleInfo, ModuleSetting
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from booking.models import Booking, Payment, Reservation, ReservationGroup, SharedCourseClass


class ResortDailyReportTests(CoachWorkloadFixture):
    daily_url = '/api/admin/snowland/bookings/resort-daily/'

    def setUp(self):
        super().setUp()
        # Fixture order from OperationsTests is not part of these scenarios.
        Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
        self.ski_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.client_tenant, name='雙板'), name='初階',
        )
        self.plain_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.client_tenant, name='一般課程'), name='體驗',
        )

    def lesson(self, people=1, **kwargs):
        booking = self.add_lesson(**kwargs)
        Reservation.objects.filter(pk=booking.reservation_id).update(number_of_people=people)
        return booking

    def daily(self, campus='all', **params):
        query = {'start': self.day.isoformat(), 'end': self.day.isoformat(), **params}
        return self.api.get(self.daily_url, query, HTTP_X_CAMPUS_ID=str(campus))

    def rows(self, **params):
        response = self.daily(**params)
        self.assertEqual(response.status_code, 200, response.data)
        return {row['resort']: row for row in response.data['data']['rows']}

    def build_day(self):
        paid = self.lesson(people=2, payment='paid')  # 單板 (fixture category)
        # Same reservation, afternoon: another visit, not another distinct student.
        Booking.objects.create(
            reservation=paid.reservation, date=self.day, start_time=time(15), end_time=time(16),
            course_name='QA 滑雪課程', is_scheduled=True,
        )
        self.lesson(people=3, payment='unpaid', course_type=self.ski_type, starts=9, ends=10)
        self.lesson(people=4, payment='expired', starts=10, ends=11)
        self.lesson(people=5, payment='paid', status='cancelled')
        template = CourseTemplate.objects.create(course_type=self.course_type, name='QA 團體班', duration_hours=1)
        shared = SharedCourseClass.objects.create(
            client=self.client_tenant, campus=self.campus, resort=self.resort, template=template,
            date=self.day, start_time=time(13), end_time=time(14), status='ready', ability_level='no_exp',
        )
        self.lesson(people=1, payment='paid', shared=shared, starts=13, ends=14)
        self.lesson(people=1, payment='paid', shared=shared, starts=13, ends=14)
        self.lesson(people=2, payment='paid', resort=self.second_resort, course_type=self.plain_type)
        no_resort = self.lesson(people=1, payment='paid', starts=16, ends=17)
        Reservation.objects.filter(pk=no_resort.reservation_id).update(resort=None)
        self.lesson(people=9, payment='paid', day=self.day + timedelta(days=1))

    def test_paid_only_by_default_and_counts(self):
        self.build_day()
        rows = self.rows()
        self.assertEqual(set(rows), {'Tomamu', 'QA 西雪場', '未填雪場'})
        main = rows['Tomamu']
        self.assertEqual(main['date'], self.day.isoformat())
        # paid private x2 lessons + shared class once
        self.assertEqual((main['lessons'], main['student_visits'], main['distinct_students']), (3, 6, 4))
        self.assertEqual(main['lessons_by_discipline'], {'snowboard': 3, 'ski': 0, 'unknown': 0})
        self.assertEqual(rows['QA 西雪場']['lessons_by_discipline'], {'snowboard': 0, 'ski': 0, 'unknown': 1})
        self.assertEqual(rows['QA 西雪場']['student_visits'], 2)
        self.assertIsNone(rows['未填雪場']['resort_id'])

    def test_include_unpaid_adds_unpaid_scheduled_but_not_expired_or_cancelled(self):
        self.build_day()
        main = self.rows(include_unpaid='1')['Tomamu']
        self.assertEqual((main['lessons'], main['student_visits'], main['distinct_students']), (4, 9, 7))
        self.assertEqual(main['lessons_by_discipline'], {'snowboard': 3, 'ski': 1, 'unknown': 0})
        self.assertEqual(main['student_visits_by_discipline'], {'snowboard': 6, 'ski': 3, 'unknown': 0})

    def test_lessons_on_other_dates_are_excluded(self):
        self.lesson(people=9, payment='paid', day=self.day + timedelta(days=1))
        self.assertEqual(self.rows(), {})

    def test_requires_analytics_permission(self):
        for permissions, expected in ((['scheduling', 'coach_directory'], 403), (['analytics'], 200)):
            with self.subTest(permissions=permissions):
                user = self.make_staff('hq_admin', permissions)
                self.api.force_authenticate(user)
                self.assertEqual(self.daily().status_code, expected)
                user.delete()
        for user in (self.coach_user, None):
            self.api.force_authenticate(user)
            self.assertIn(self.daily().status_code, (401, 403))

    def test_campus_scope_limits_rows_and_resorts(self):
        self.lesson(people=2, payment='paid')
        self.lesson(people=3, payment='paid', coach=self.outside_coach, campus=self.second_campus,
                    resort=self.second_resort)
        self.api.force_authenticate(self.make_staff('campus_manager', ['analytics']))
        response = self.daily(campus=self.campus.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['resort'] for row in response.data['data']['rows']], ['Tomamu'])
        other = self.daily(campus=self.campus.pk, resort_id=self.second_resort.pk)
        self.assertEqual(other.status_code, 400, other.data)

    def test_resort_filter(self):
        self.lesson(people=2, payment='paid')
        self.lesson(people=2, payment='paid', resort=self.second_resort)
        self.assertEqual(set(self.rows(resort_id=self.resort.pk)), {'Tomamu'})

    def test_csv_export_has_bom_headers_and_formula_guard(self):
        self.resort.display_name = '=HYPERLINK("x")'
        self.resort.save(update_fields=['display_name'])
        self.lesson(people=2, payment='paid')
        response = self.daily(export='csv')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('text/csv'))
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertIn('-paid.csv', response['Content-Disposition'])
        body = response.content
        self.assertTrue(body.startswith(b'\xef\xbb\xbf'))
        lines = body.decode('utf-8-sig').splitlines()
        self.assertTrue(lines[0].startswith('日期,雪場,堂數,學員人次（每堂）,不重複學員'))
        self.assertIn('單板堂數', lines[0])
        self.assertIn('未分類人次', lines[0])
        self.assertTrue(lines[1].startswith(f'{self.day.isoformat()},"\'=HYPERLINK(""x"")",1,2,2,1,0,0'))

    def test_xlsx_export(self):
        self.lesson(people=2, payment='unpaid')
        response = self.daily(export='xlsx', include_unpaid='1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'],
                         'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertIn('-with-unpaid.xlsx', response['Content-Disposition'])
        sheet = load_workbook(io.BytesIO(response.content)).active
        self.assertEqual(sheet['A1'].value, '日期')
        self.assertEqual([cell.value for cell in sheet[2]][:5], [self.day.isoformat(), 'Tomamu', 1, 2, 2])

    def test_xlsx_formula_guard_stores_text_not_formula(self):
        self.resort.display_name = '=HYPERLINK("http://x","y")'
        self.resort.save(update_fields=['display_name'])
        self.lesson(people=1, payment='paid')
        response = self.daily(export='xlsx')
        self.assertEqual(response.status_code, 200)
        sheet_xml = zipfile.ZipFile(io.BytesIO(response.content)).read('xl/worksheets/sheet1.xml').decode()
        self.assertNotIn('<f>', sheet_xml)
        cell = load_workbook(io.BytesIO(response.content)).active['B2']
        self.assertEqual(cell.data_type, 's')
        self.assertEqual(cell.value, '=HYPERLINK("http://x","y")')

    def add_two_campus_lessons(self):
        self.lesson(people=1, payment='paid')
        self.lesson(people=1, payment='paid', coach=self.outside_coach, campus=self.second_campus,
                    resort=self.second_resort)

    def test_campus_manager_with_all_header_sees_only_own_campus(self):
        self.add_two_campus_lessons()
        self.api.force_authenticate(self.make_staff('campus_manager', ['analytics']))
        response = self.daily(campus='all')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['resort'] for row in response.data['data']['rows']], ['Tomamu'])
        csv_body = self.daily(campus='all', export='csv').content.decode('utf-8-sig')
        self.assertIn('Tomamu', csv_body)
        self.assertNotIn('QA 西雪場', csv_body)

    def test_campus_manager_out_of_scope_campus_forbidden(self):
        self.add_two_campus_lessons()
        self.api.force_authenticate(self.make_staff('campus_manager', ['analytics']))
        self.assertEqual(self.daily(campus=self.second_campus.pk).status_code, 403)
        self.assertEqual(self.daily(campus=self.second_campus.pk, export='xlsx').status_code, 403)

    def test_other_tenant_manager_forbidden(self):
        self.add_two_campus_lessons()
        other = Client.objects.create(internal_code='otherqa', name='QA other tenant')
        user = User.objects.create_user('qa-other-tenant')
        profile = user.userprofile
        profile.is_manager = True
        profile.manager_client = other
        profile.role = 'hq_admin'
        profile.admin_permissions = ['analytics']
        profile.save()
        self.api.force_authenticate(user)
        self.assertEqual(self.daily().status_code, 403)
        self.assertEqual(self.daily(export='csv').status_code, 403)

    def test_analytics_module_switched_off_forbidden(self):
        module = ModuleInfo.objects.create(module_sid='analytics', module_name='analytics')
        ModuleSetting.objects.create(client=self.client_tenant, module=module, is_active=False)
        self.api.force_authenticate(self.make_staff('hq_admin', ['analytics']))
        self.assertEqual(self.daily().status_code, 403)

    def test_analytics_without_scheduling_only_allows_resort_daily(self):
        self.api.force_authenticate(self.make_staff('hq_admin', ['analytics']))
        self.assertEqual(self.daily().status_code, 200)
        query = {'start': self.day.isoformat(), 'end': self.day.isoformat()}
        for url in ('/api/admin/snowland/bookings/coach-workload/',
                    f'/api/admin/snowland/bookings/coach-workload/{self.coach.pk}/lessons/'):
            with self.subTest(url=url):
                self.assertEqual(self.api.get(url, query, HTTP_X_CAMPUS_ID='all').status_code, 403)

    def test_parameter_validation(self):
        for params in (
            {'start': '', 'end': ''},
            {'end': (self.day + timedelta(days=366)).isoformat()},
            {'start': 'not-a-date'},
            {'resort_id': 'abc'},
            {'resort_id': '999999'},
            {'export': 'pdf'},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.daily(**params).status_code, 400)
        self.assertEqual(self.daily(end=(self.day + timedelta(days=365)).isoformat()).status_code, 200)
