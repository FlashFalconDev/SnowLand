"""Admin console lists page on the server and keep a row-independent query count.

Regression for the 2026-12-10 incident: the insurance list loaded every record
and looked permissions up per row, blocking the single gunicorn worker.
"""
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_campus_scope as fixtures
from Client.models import ClientMemberProfile
from Control.models import TenantStaffMembership
from booking.models import Booking, LearnerProfile, LessonMemberOrigin, MemberDetail, OrderRevision, Reservation, ReservationGroup


INSURANCE_URL = '/api/admin/snowland/insurance-records/'
CUSTOMERS_URL = '/api/admin/snowland/customers/'


class InsuranceListPagingTests(TestCase):
    def setUp(self):
        fixtures.CampusScopeApiTests.setUp(self)
        self.group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        self.api = APIClient()
        self.api.force_authenticate(self.superuser)

    def add_members(self, count, *, prefix='QA 學員', day=date(2026, 12, 20), **fields):
        created = []
        for index in range(count):
            reservation = Reservation.objects.create(group=self.group)
            Booking.objects.create(reservation=reservation, date=day, start_time='09:00', end_time='13:00')
            created.append(MemberDetail.objects.create(
                reservation=reservation, insurance_data={'full_name': f'{prefix} {index:02d}'}, **fields,
            ))
        return created

    def sign_in_insurance_staff(self):
        # A non-superuser exercises the permission, module and staff-profile lookups.
        self.profile.role = 'insurance'
        self.profile.admin_permissions = None
        self.profile.save(update_fields=['role', 'admin_permissions'])
        self.api.force_authenticate(User.objects.get(pk=self.manager.pk))

    def get(self, **params):
        response = self.api.get(INSURANCE_URL, {'status': 'all', 'page_size': 20, **params})
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        return response.data['data']

    def add_member(self, name, days, *, deleted_days=(), reservation_status='created', **fields):
        reservation = Reservation.objects.create(group=self.group, status=reservation_status)
        for day in days:
            Booking.objects.create(reservation=reservation, date=day, start_time='09:00', end_time='13:00')
        for day in deleted_days:
            Booking.objects.create(reservation=reservation, date=day, start_time='09:00', end_time='13:00', is_deleted=True)
        return MemberDetail.objects.create(reservation=reservation, insurance_data={'full_name': name}, **fields)

    def test_list_returns_one_page_with_meta(self):
        members = self.add_members(25)
        data = self.get(page=2, page_size=10)
        self.assertEqual(len(data['list']), 10)
        self.assertEqual((data['total'], data['page'], data['page_size'], data['total_pages']), (25, 2, 10, 3))
        self.assertEqual([row['id'] for row in data['list']], [member.pk for member in members[10:20]])
        self.assertEqual(data['base_total'], 25)
        self.assertIn('insurance_eligibility_enabled', data)

        default = self.get()
        self.assertEqual((len(default['list']), default['page_size'], default['total_pages']), (20, 20, 2))
        last = self.get(page=99, page_size=10)
        self.assertEqual((last['page'], len(last['list'])), (3, 5))
        capped = self.get(page_size=1000)
        self.assertEqual((capped['page_size'], len(capped['list'])), (100, 25))

    def test_search_processing_status_and_course_date_filter_on_the_server(self):
        self.add_members(3, prefix='QA 雪友')
        insured = self.add_members(2, prefix='QA 已保', day=date(2026, 12, 21), insurance_processing_status='insured')

        searched = self.get(search='雪友')
        self.assertEqual((searched['total'], searched['base_total']), (3, 5))
        self.assertTrue(all('雪友' in row['member_name'] for row in searched['list']))
        self.assertEqual(self.get(search='qa 已保')['total'], 2)  # case-insensitive

        processing = self.get(processing_status='insured')
        self.assertEqual({row['id'] for row in processing['list']}, {member.pk for member in insured})
        self.assertEqual(processing['base_total'], 5)

        dated = self.get(course_date='2026-12-21')
        self.assertEqual({row['id'] for row in dated['list']}, {member.pk for member in insured})
        self.assertEqual(self.get(course_date='2026-12-22')['total'], 0)

    def test_date_order_uses_both_legacy_and_linked_course_days(self):
        today = timezone.localdate()
        first = self.add_member('QA both sources first', [today + timedelta(days=1)])
        second = self.add_member('QA both sources second', [today + timedelta(days=2)])
        moved_day = today + timedelta(days=3)
        target = Reservation.objects.create(group=self.group)
        moved = Booking.objects.create(reservation=target, date=moved_day, start_time='09:00', end_time='13:00')
        logical = MemberDetail.objects.create(reservation=target)
        revision = OrderRevision.objects.create(group=self.group, version=1)
        LessonMemberOrigin.objects.create(
            revision=revision, booking=moved, original_member=first, original_reservation=first.reservation,
            logical_member=logical, evidence_kind='insurance_document',
        )

        data = self.get(search='QA both sources')
        self.assertEqual([item['id'] for item in data['list']], [first.pk, second.pk])
        self.assertEqual(data['list'][0]['course_dates'], [moved_day])
        for day in (today + timedelta(days=1), moved_day):
            with self.subTest(day=day):
                data = self.get(search='QA both sources', course_date=day.isoformat())
                self.assertEqual([item['id'] for item in data['list']], [first.pk])

    def test_list_orders_by_nearest_course_date_then_id(self):
        today = timezone.localdate()
        day = lambda offset: today + timedelta(days=offset)
        old_past = self.add_member('QA 上週', [day(-5)])
        far = self.add_member('QA 下月', [day(10)])
        soon = self.add_member('QA 後天', [day(2)])
        today_member = self.add_member('QA 今天', [day(0)])
        # Multi-day: a past day does not hide the upcoming one.
        mixed = self.add_member('QA 跨期', [day(-3), day(20)])
        no_days = self.add_member('QA 已刪堂次', [], deleted_days=[day(1)])
        cancelled = self.add_member('QA 已取消', [day(1)], reservation_status='cancelled')
        soon_later_id = self.add_member('QA 後天二', [day(2)])
        recent_past = self.add_member('QA 昨天', [day(-1)])
        # A deleted booking nearer than the live one is ignored.
        shifted = self.add_member('QA 改期', [day(5)], deleted_days=[day(1)])

        expected = [today_member, soon, soon_later_id, shifted, far, mixed, recent_past, old_past, no_days, cancelled]
        data = self.get(page_size=100)
        self.assertEqual([row['id'] for row in data['list']], [member.pk for member in expected])
        # Paging follows the same order, so page 1 shows the nearest course days.
        first = self.get(page_size=4)
        second = self.get(page_size=4, page=2)
        self.assertEqual([row['id'] for row in first['list'] + second['list']], [member.pk for member in expected[:8]])
        # The same order reaches the CSV export.
        csv = self.api.get(INSURANCE_URL, {'status': 'all', 'export': 'csv'}).content.decode('utf-8-sig')
        positions = [csv.index(member.insurance_data['full_name'] + ',') for member in expected]
        self.assertEqual(positions, sorted(positions))

    def test_sql_course_date_filter_matches_the_python_course_dates(self):
        from booking.insurance_cutoff import insurance_course_dates

        today = timezone.localdate()
        day = lambda offset: today + timedelta(days=offset)
        self.add_member('QA 單日', [day(1)])
        self.add_member('QA 多日', [day(1), day(2), day(3)])
        self.add_member('QA 同日兩堂', [day(2), day(2)])
        self.add_member('QA 刪一堂', [day(3)], deleted_days=[day(1)])
        self.add_member('QA 全刪', [], deleted_days=[day(2)])
        self.add_member('QA 取消', [day(1), day(2)], reservation_status='cancelled')
        self.add_member('QA 刪除預約', [day(2)], reservation_status='deleted')
        self.add_member('QA 完成', [day(-1), day(1)], reservation_status='completed')
        self.add_member('QA 不符', [day(1)], insurance_processing_status='ineligible')
        self.add_member('QA 已保', [day(2)], insurance_processing_status='insured')
        self.add_member('QA 過去', [day(-2)])

        candidates = [str(day(offset)) for offset in range(-3, 5)]
        invalid = ['2026-12-1', '20261212', 'not-a-day', '2026-02-30', ' ']
        scopes = [{}, {'include_ineligible': '1'}, {'status': 'missing'}, {'processing_status': 'insured'}, {'search': 'QA 多'}]
        for scope in scopes:
            base = self.get(page_size=100, **scope)
            self.assertEqual(base['total'], len(base['list']))
            members = MemberDetail.objects.select_related('reservation').in_bulk([row['id'] for row in base['list']])
            for value in candidates + invalid:
                # The previous Python filter: a blank value is no filter, otherwise
                # str(day) must be one of the row's course dates.
                expected = [row['id'] for row in base['list']
                            if not value.strip() or value.strip() in [str(d) for d in insurance_course_dates(members[row['id']].reservation)]]
                dated = self.get(page_size=100, course_date=value, **scope)
                with self.subTest(scope=scope, course_date=value):
                    self.assertEqual([row['id'] for row in dated['list']], expected)
                    self.assertEqual(dated['total'], len(expected))
                    # The calendar still counts every day in scope, not only the selected one.
                    self.assertEqual(dated['calendar'], base['calendar'])
                    if value in base['calendar']:
                        self.assertEqual(dated['total'], base['calendar'][value]['total'])

    def test_course_date_query_count_does_not_grow_with_rows(self):
        self.sign_in_insurance_staff()
        target = date(2026, 12, 21)
        self.add_members(3, day=target)
        self.add_members(3)
        self.get(course_date=str(target))  # warm process-level caches
        small, small_data = self.query_count(page_size=100, course_date=str(target))
        self.assertEqual(small_data['total'], 3)
        self.add_members(20, day=target)
        self.add_members(20)
        large, large_data = self.query_count(page_size=100, course_date=str(target))
        self.assertEqual(large_data['total'], 23)
        self.assertEqual(large_data['calendar']['2026-12-20']['total'], 23)
        self.assertEqual(small, large)

    def test_list_without_page_size_asks_to_reload(self):
        self.add_members(25)
        # Release 62 tabs call ?status=all with no paging parameters at all.
        for params in ({'status': 'all'}, {}, {'status': 'missing', 'include_ineligible': '1'},
                       {'status': 'all', 'page': 1}, {'status': 'all', 'page_size': ''}):
            with self.subTest(params=params), CaptureQueriesContext(connection) as queries:
                response = self.api.get(INSURANCE_URL, params)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data['msg'], '系統已更新，請重新整理頁面')
            self.assertEqual(response.data['error'], 'paging_required')
            self.assertNotIn('data', response.data)
            # Rejected before the member rows are read.
            self.assertFalse(any('booking_memberdetail' in q['sql'].lower() for q in queries.captured_queries))

    def test_list_without_page_size_still_requires_permission(self):
        self.api.force_authenticate(None)
        self.assertIn(self.api.get(INSURANCE_URL, {'status': 'all'}).status_code, (401, 403))

    def test_csv_export_without_page_size_still_returns_every_row(self):
        self.add_members(25)
        response = self.api.get(INSURANCE_URL, {'status': 'all', 'export': 'csv'})
        self.assertEqual(response.status_code, 200)
        csv = response.content.decode('utf-8-sig')
        self.assertEqual(sum(f'QA 學員 {index:02d},' in csv for index in range(25)), 25)
        dated = self.api.get(INSURANCE_URL, {'status': 'all', 'export': 'csv', 'course_date': '2026-12-21'})
        self.assertEqual(dated.status_code, 200)
        self.assertNotIn('QA 學員', dated.content.decode('utf-8-sig'))

    def test_calendar_counts_cover_every_filtered_row_not_just_the_page(self):
        self.add_members(25)
        self.add_members(2, day=date(2026, 12, 21), insurance_processing_status='insured')
        data = self.get(page_size=5)
        self.assertEqual(len(data['list']), 5)
        self.assertEqual(data['calendar']['2026-12-20']['total'], 25)
        self.assertEqual(data['calendar']['2026-12-21']['total'], 2)
        self.assertEqual(data['calendar']['2026-12-21']['insured'], 2)
        self.assertEqual(data['calendar']['2026-12-20']['outstanding'], 25)
        # The calendar ignores the selected day so other days stay visible.
        dated = self.get(page_size=5, course_date='2026-12-21')
        self.assertEqual(dated['total'], 2)
        self.assertEqual(dated['calendar']['2026-12-20']['total'], 25)

    def test_status_filter_still_applies_before_paging(self):
        self.add_members(4)
        missing = self.get(status='missing', page_size=2)
        self.assertEqual((missing['total'], len(missing['list'])), (4, 2))
        self.assertEqual(self.get(status='completed')['total'], 0)

    def test_export_contains_every_filtered_row(self):
        self.add_members(25)
        response = self.api.get(INSURANCE_URL, {'status': 'all', 'export': 'csv', 'page_size': 5})
        self.assertEqual(response.status_code, 200)
        csv = response.content.decode('utf-8-sig')
        self.assertIn('QA 學員 00', csv)
        self.assertIn('QA 學員 24', csv)

    def test_member_with_several_course_days_appears_once_without_distinct(self):
        learner = LearnerProfile.objects.create(client=self.tenant, owner=self.superuser, name='QA 多堂學員')
        reservation = Reservation.objects.create(group=self.group)
        for day in (date(2026, 12, 20), date(2026, 12, 21), date(2026, 12, 22)):
            Booking.objects.create(reservation=reservation, date=day, start_time='09:00', end_time='13:00')
        member = MemberDetail.objects.create(
            reservation=reservation, learner=learner, insurance_data={'full_name': 'QA 多堂學員'},
            waiver_document_snapshot='聲明書全文' * 50,
        )
        self.add_members(2)

        with CaptureQueriesContext(connection) as queries:
            data = self.get(page_size=100)
        self.assertEqual(data['total'], 3)
        self.assertEqual([row['id'] for row in data['list']].count(member.pk), 1)
        self.assertEqual(data['calendar']['2026-12-22']['total'], 1)
        plain = [q['sql'].lower().replace('"', '').replace('`', '') for q in queries.captured_queries]
        member_selects = [sql for sql in plain if sql.startswith('select') and 'from booking_memberdetail ' in sql]
        self.assertTrue(member_selects)
        for sql in member_selects:
            self.assertNotIn('distinct', sql)
            self.assertNotIn('waiver_document_snapshot', sql)

    def query_count(self, **params):
        with CaptureQueriesContext(connection) as queries:
            data = self.get(**params)
        return len(queries.captured_queries), data

    def test_query_count_does_not_grow_with_bound_learner_rows(self):
        self.sign_in_insurance_staff()
        learner = LearnerProfile.objects.create(client=self.tenant, owner=self.superuser, name='QA Learner')
        day = timezone.localdate() + timedelta(days=30)
        self.add_members(3, day=day, learner=learner, user=self.superuser)
        self.get()  # warm process-level caches
        small, small_data = self.query_count(page_size=100)
        self.assertEqual(len(small_data['list']), 3)

        self.add_members(20, day=day, learner=learner, user=self.superuser)
        large, large_data = self.query_count(page_size=100)
        self.assertEqual(len(large_data['list']), 23)
        # Multiple groups with the same bound learner count as one person.
        self.assertEqual(large_data['order_summaries'][0]['order_pending_count'], 1)
        self.assertEqual(small, large)

    def test_query_count_does_not_grow_with_rows(self):
        self.sign_in_insurance_staff()
        self.add_members(5)
        self.get()  # warm process-level caches (content types, waiver defaults)
        small, small_data = self.query_count(page_size=100)
        self.assertEqual(len(small_data['list']), 5)
        self.assertTrue(small_data['list'][0]['can_process_insurance'])
        self.add_members(20)
        large, large_data = self.query_count(page_size=100)
        self.assertEqual(len(large_data['list']), 25)
        self.assertEqual(small, large)

    def test_permissions_are_resolved_once_per_request(self):
        self.sign_in_insurance_staff()
        self.add_members(10)
        with CaptureQueriesContext(connection) as queries:
            data = self.get(page_size=100)
        self.assertEqual(len(data['list']), 10)
        membership_reads = [q['sql'] for q in queries.captured_queries
                            if 'tenantstaffmembership' in q['sql'].lower() and 'select' in q['sql'].lower()]
        self.assertLess(len(membership_reads), 10)


class CustomerListPagingTests(TestCase):
    def setUp(self):
        fixtures.CampusScopeApiTests.setUp(self)
        self.staff = User.objects.create_user('directory-staff', password='test-password')
        membership = TenantStaffMembership.objects.create(
            user=self.staff, client=self.tenant, is_manager=True, role='hq_admin', all_campuses=True,
            admin_permissions=['member_directory', 'member_merge'],
        )
        membership.campuses.add(self.campus_a)
        self.api = APIClient()
        self.api.force_authenticate(self.staff)

    def add_customers(self, count, *, prefix='qa-member'):
        users = []
        start = User.objects.filter(username__startswith=prefix).count()
        for index in range(start, start + count):
            user = User.objects.create_user(f'{prefix}-{index:02d}', email=f'{prefix}-{index:02d}@example.test')
            ClientMemberProfile.objects.create(client=self.tenant, user=user, referral_code=f'{prefix}{index}'.upper(),
                                               display_name=f'QA 會員 {prefix} {index:02d}')
            for _ in range(2):
                group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a, user=user)
                reservation = Reservation.objects.create(group=group, course_fee=1000)
                MemberDetail.objects.create(reservation=reservation, user=user, age_range='adult')
            users.append(user)
        return users

    def get(self, **params):
        response = self.api.get(CUSTOMERS_URL, params)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        return response.data['data']

    def test_list_returns_one_page_with_meta_and_totals(self):
        users = self.add_customers(25)
        data = self.get(page=2, page_size=10)
        self.assertEqual((data['total'], data['page'], data['page_size'], data['total_pages']), (25, 2, 10, 3))
        self.assertEqual([row['id'] for row in data['list']], [user.pk for user in users[10:20]])
        row = data['list'][0]
        user = users[10]
        expected_spent = sum(Reservation.objects.filter(group__user=user).values_list('payment_amount', flat=True))
        self.assertEqual(row['total_reservations'], 2)
        self.assertEqual(row['total_spent'], expected_spent)
        self.assertEqual(row['age_range'], 'adult')
        self.assertEqual(row['name'], 'QA 會員 qa-member 10')
        self.assertTrue(row['last_visit'])
        self.assertFalse(row['is_manager'])
        self.assertEqual(len(self.get()['list']), 20)

    def test_search_and_single_customer_lookup(self):
        users = self.add_customers(3)
        self.add_customers(2, prefix='other-person')
        found = self.get(search='other-person')
        self.assertEqual(found['total'], 2)
        by_name = self.get(search='qa-member 01')
        self.assertEqual([row['id'] for row in by_name['list']], [users[1].pk])
        single = self.get(id=users[2].pk)
        self.assertEqual([row['id'] for row in single['list']], [users[2].pk])
        self.assertEqual(self.get(id='not-a-number')['total'], 0)
        self.assertEqual(self.get(id=str(2**70))['total'], 0)
        self.assertEqual(self.get(id='-1')['total'], 0)

    def test_merge_targets_list_every_visible_account_without_totals(self):
        self.add_customers(25)
        data = self.get(view='merge_targets')
        self.assertEqual(data['total'], 25)
        self.assertEqual(set(data['list'][0]), {'id', 'name', 'email', 'is_active', 'is_manager', 'is_coach'})
        TenantStaffMembership.objects.filter(user=self.staff).update(admin_permissions=['member_directory'])
        self.assertEqual(self.api.get(CUSTOMERS_URL, {'view': 'merge_targets'}).status_code, 403)

    def test_query_count_does_not_grow_with_rows(self):
        self.add_customers(5)
        self.get()  # warm process-level caches
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(len(self.get(page_size=100)['list']), 5)
        self.add_customers(20)
        with CaptureQueriesContext(connection) as large:
            self.assertEqual(len(self.get(page_size=100)['list']), 25)
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))


class CoachLeaveListPermissionTests(TestCase):
    def setUp(self):
        from Coach.models import Coach

        fixtures.CampusScopeApiTests.setUp(self)
        self.profile.admin_permissions = ['coaches']
        self.profile.save()
        self.coach = Coach.objects.create(client=self.tenant, name='QA coach')
        self.coach.campuses.add(self.campus_a)
        self.api = APIClient()
        self.api.force_authenticate(User.objects.get(pk=self.manager.pk))

    def add_leaves(self, count):
        from datetime import timedelta
        from django.utils import timezone
        from Coach.models import CoachLeaveRequest

        start = timezone.localdate() + timedelta(days=2)
        for _ in range(count):
            CoachLeaveRequest.objects.create(coach=self.coach, start_date=start, end_date=start, reason='QA 請假')

    def list_queries(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.api.get('/api/admin/snowland/coach-leaves/')
        self.assertEqual(response.status_code, 200)
        return len(queries.captured_queries), response.data['data']['list']

    def test_reviewer_permission_is_not_looked_up_per_leave(self):
        self.add_leaves(5)
        self.list_queries()  # warm process-level caches
        small, rows = self.list_queries()
        self.assertTrue(all(row['can_review'] for row in rows))
        self.add_leaves(20)
        large, rows = self.list_queries()
        self.assertEqual(len(rows), 25)
        # Only the per-leave affected-order count remains (tracked as a follow-up).
        self.assertEqual(large - small, 20)
