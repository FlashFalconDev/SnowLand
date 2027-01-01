from datetime import date, datetime, timedelta, timezone as utc
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_campus_scope as fixtures
from API.staff_positions import apply_position_access
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach
from Control.models import TenantStaffMembership, TenantStaffPosition
from booking.models import Booking, MemberDetail, Reservation, ReservationGroup


class InsuranceProcessingTests(TestCase):
    document = {'full_name': 'QA 原學員', 'birth_date': '1990-01-01', 'id_type': 'national_id', 'id_number': 'I234567895'}

    def setUp(self):
        fixtures.CampusScopeApiTests.setUp(self)
        self.group = ReservationGroup.objects.create(client=self.tenant,campus=self.campus_a)
        self.member = MemberDetail.objects.create(reservation=Reservation.objects.create(group=self.group),
            insurance_data=self.document,insurance_completed_at=timezone.now(),
            waiver_signature='QA 原簽名',waiver_document_version='QA-v1',waiver_document_snapshot='QA 原文件')
        self.api = APIClient()
        self.api.force_authenticate(self.superuser)
        self.url = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        self.report_url = self.url+'processing/'

    def payload(self, **changes):
        return {'status':'checking','premium_amount':None,'currency':'','expected_updated_at':None,**changes}

    def configure_eligibility(self, **flags):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '訂課'})
        row, _ = ModuleSetting.objects.get_or_create(client=self.tenant, module=module)
        row.settings = {**row.settings, **flags}
        row.save(update_fields=['settings'])
        return row

    def report(self, status, **changes):
        return self.api.post(self.report_url, self.payload(status=status, **changes), format='json')

    def sign_in_with_role(self, role, permissions=None):
        self.profile.role = role
        self.profile.admin_permissions = permissions
        self.profile.save(update_fields=['role', 'admin_permissions'])
        self.api.force_authenticate(User.objects.get(pk=self.manager.pk))

    def test_eligibility_requires_an_explicit_boolean_on_an_active_tenant_row(self):
        listing = '/api/admin/snowland/insurance-records/'
        self.assertEqual(self.report('ineligible').status_code, 400)
        self.assertIs(self.api.get(listing, {'page_size': 100}).data['data']['insurance_eligibility_enabled'], False)
        row = self.configure_eligibility(another_setting='keep')
        ModuleSetting.objects.create(client=self.other_tenant, module=row.module,
                                     settings={'insurance_eligibility_enabled': True})
        self.assertEqual(self.report('ineligible').status_code, 400)
        for value in (False, 'true', 1, None):
            with self.subTest(value=value):
                self.configure_eligibility(insurance_eligibility_enabled=value)
                self.assertEqual(self.report('ineligible').status_code, 400)
        row = self.configure_eligibility(insurance_eligibility_enabled=True)
        row.is_active = False
        row.save(update_fields=['is_active'])
        self.assertEqual(self.report('ineligible').status_code, 400)
        row.is_active = True
        row.save(update_fields=['is_active'])
        row.module.is_active = False
        row.module.save(update_fields=['is_active'])
        self.assertEqual(self.report('ineligible').status_code, 400)
        row.module.is_active = True
        row.module.save(update_fields=['is_active'])
        self.assertIs(self.api.get(listing, {'page_size': 100}).data['data']['insurance_eligibility_enabled'], True)
        self.assertEqual(self.report('ineligible').status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.settings['another_setting'], 'keep')

    def test_insurance_staff_can_mark_each_open_status_and_restore_only_to_checking(self):
        self.configure_eligibility(insurance_eligibility_enabled=True)
        self.sign_in_with_role('insurance')
        for previous in ('pending', 'checking', 'processing'):
            with self.subTest(previous=previous):
                MemberDetail.objects.filter(pk=self.member.pk).update(
                    insurance_processing_status=previous, insurance_processing_updated_at=None,
                )
                self.assertEqual(self.api.get(self.url).data['insurance_eligibility'], {'can_mark': True, 'can_restore': False})
                marked = self.report('ineligible')
                self.assertEqual(marked.status_code, 200, marked.data)
                self.member.refresh_from_db()
                self.assertEqual(self.member.insurance_processing_status, 'ineligible')
                self.assertEqual(self.member.insurance_processing_updated_by_id, self.manager.pk)
                version = marked.data['data']['insurance_processing_updated_at']
                self.assertIsNotNone(version)
                for forbidden in ('pending', 'processing', 'insured'):
                    result = self.report(forbidden, confirm_insured=True, expected_updated_at=version)
                    self.assertEqual(result.status_code, 400, result.data)
                    self.assertIn('僅能復原為對資料中', result.data['msg'])
                self.assertEqual(self.report('insured', expected_updated_at=version).status_code, 400)
                self.assertEqual(self.report('checking').status_code, 409)
                self.assertEqual(self.report('checking', expected_updated_at=version).status_code, 200)
                self.member.refresh_from_db()
                self.assertEqual(self.member.insurance_processing_status, 'checking')

    def test_hq_can_mark_with_effective_permission_but_insured_cannot_be_marked(self):
        self.configure_eligibility(insurance_eligibility_enabled=True)
        self.sign_in_with_role('hq_admin', ['order_view'])
        self.assertEqual(self.report('ineligible').status_code, 403)
        self.sign_in_with_role('hq_admin')
        self.member.insurance_processing_status = 'insured'
        self.member.save(update_fields=['insurance_processing_status'])
        self.assertIs(self.api.get(self.url).data['insurance_eligibility']['can_mark'], False)
        rejected = self.report('ineligible')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn('已投保完成的紀錄不能直接標記', rejected.data['msg'])
        self.member.insurance_processing_status = 'pending'
        self.member.save(update_fields=['insurance_processing_status'])
        self.assertEqual(self.report('ineligible').status_code, 200)

    def test_assistant_requires_explicit_opt_in_to_mark_or_restore(self):
        self.configure_eligibility(insurance_eligibility_enabled=True)
        self.sign_in_with_role('assistant')
        for admin_flag in (False, 'true', 1):
            self.configure_eligibility(insurance_eligibility_allow_admin=admin_flag)
            self.assertIs(self.api.get(self.url).data['insurance_eligibility']['can_mark'], False)
            self.assertEqual(self.report('ineligible').status_code, 403)
        self.configure_eligibility(insurance_eligibility_allow_admin=True)
        marked = self.report('ineligible')
        self.assertEqual(marked.status_code, 200, marked.data)
        version = marked.data['data']['insurance_processing_updated_at']
        self.configure_eligibility(insurance_eligibility_allow_admin=False)
        self.assertIs(self.api.get(self.url).data['insurance_eligibility']['can_restore'], False)
        self.assertEqual(self.report('checking', expected_updated_at=version).status_code, 403)
        self.configure_eligibility(insurance_eligibility_enabled=False, insurance_eligibility_allow_admin=True)
        self.assertEqual(self.report('checking', expected_updated_at=version).status_code, 200)

    def test_combined_insurance_position_honors_permission_tenant_campus_and_csrf(self):
        self.configure_eligibility(insurance_eligibility_enabled=True)
        self.sign_in_with_role('assistant')
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=self.manager)
        assistant = TenantStaffPosition.objects.create(client=self.tenant, name='QA 行政', role='assistant',
                                                       permissions=['order_view'], all_campuses=True)
        insurance = TenantStaffPosition.objects.create(client=self.tenant, name='QA 保險', role='insurance',
                                                       permissions=['insurance_records'])
        insurance.campuses.add(self.campus_a)
        apply_position_access(membership, [assistant, insurance], False)
        membership.positions.set([assistant, insurance])
        self.assertEqual(membership.role, 'assistant')
        self.assertEqual(self.api.post(self.report_url.replace('/snowland/', '/other/'),
                                       self.payload(status='ineligible'), format='json').status_code, 403)
        self.group.campus = self.campus_b
        self.group.save(update_fields=['campus'])
        self.assertEqual(self.report('ineligible').status_code, 404)
        self.group.campus = self.campus_a
        self.group.save(update_fields=['campus'])
        session = APIClient(enforce_csrf_checks=True)
        session.force_login(self.manager)
        self.assertEqual(session.post(self.report_url, self.payload(status='ineligible'), format='json').status_code, 403)
        self.assertEqual(self.report('ineligible').status_code, 200)
        coach = User.objects.create_user('qa-insurance-coach')
        coach_profile = coach.userprofile
        coach_profile.is_coach = True
        coach_profile.save(update_fields=['is_coach'])
        Coach.objects.create(client=self.tenant, user=coach, name='QA 教練').campuses.add(self.campus_a)
        self.api.force_authenticate(coach)
        self.assertEqual(self.report('ineligible').status_code, 403)

    def test_ineligible_rejects_new_positive_premiums_and_leaves_existing_amount_untouched(self):
        self.configure_eligibility(insurance_eligibility_enabled=True)
        self.member.insurance_premium_amount = '350.50'
        self.member.insurance_premium_currency = 'JPY'
        self.member.save(update_fields=['insurance_premium_amount', 'insurance_premium_currency'])
        self.assertEqual(self.report('ineligible', premium_amount='1').status_code, 400)
        version = None
        for amount in ('0', '', None):
            response = self.report('ineligible', premium_amount=amount, expected_updated_at=version)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['insurance_premium_amount'], '350.50')
            self.assertEqual(response.data['data']['insurance_premium_currency'], 'JPY')
            version = response.data['data']['insurance_processing_updated_at']
        self.assertEqual(self.report('ineligible', premium_amount='1', currency='TWD', expected_updated_at=version).status_code, 400)

    def test_disabled_tenant_still_lists_filters_and_restores_previously_marked_records(self):
        self.sign_in_with_role('insurance')
        self.member.insurance_processing_status = 'ineligible'
        self.member.save(update_fields=['insurance_processing_status'])
        other = MemberDetail.objects.create(reservation=self.member.reservation)
        url = '/api/admin/snowland/insurance-records/'
        default = self.api.get(url, {'status': 'all', 'page_size': 100}).data['data']
        self.assertEqual([row['id'] for row in default['list']], [other.pk])
        self.assertEqual(self.api.get(url, {'processing_status': 'ineligible', 'page_size': 100}).data['data']['list'], [])
        all_rows = self.api.get(url, {'status': 'all', 'include_ineligible': '1', 'page_size': 100}).data['data']
        self.assertIs(all_rows['insurance_eligibility_enabled'], False)
        self.assertEqual({row['id']: row['insurance_processing_status'] for row in all_rows['list']},
                         {self.member.pk: 'ineligible', other.pk: 'pending'})
        filters = {'processing_status': 'ineligible', 'include_ineligible': '1', 'page_size': 100}
        filtered = self.api.get(url, filters).data['data']
        self.assertEqual([row['id'] for row in filtered['list']], [self.member.pk])
        self.assertEqual(self.api.get(self.url).data['insurance_eligibility'], {'can_mark': False, 'can_restore': True})
        self.assertEqual(self.report('checking').status_code, 200)
        self.assertEqual(self.api.get(url, filters).data['data']['list'], [])

    def test_export_uses_same_eligibility_filter_and_only_exports_summary(self):
        Booking.objects.create(reservation=self.member.reservation, date=date(2026, 12, 7),
                               start_time='09:00', end_time='13:00')
        self.member.insurance_processing_status = 'ineligible'
        self.member.save(update_fields=['insurance_processing_status'])
        MemberDetail.objects.create(reservation=self.member.reservation, insurance_data={'full_name': 'QA 可投保'})
        url = '/api/admin/snowland/insurance-records/'
        default = self.api.get(url, {'export': 'csv'})
        self.assertEqual(default.status_code, 200)
        self.assertIn('QA 可投保', default.content.decode('utf-8-sig'))
        self.assertNotIn('QA 原學員', default.content.decode('utf-8-sig'))
        filters = {'export': 'csv', 'include_ineligible': '1', 'processing_status': 'ineligible'}
        included = self.api.get(url, {**filters, 'course_date': '2026-12-07'})
        csv = included.content.decode('utf-8-sig')
        self.assertIn('QA 原學員', csv)
        self.assertIn('2026-12-07', csv)
        wrong_day = self.api.get(url, {**filters, 'course_date': '2026-12-08'})
        self.assertNotIn('QA 原學員', wrong_day.content.decode('utf-8-sig'))
        self.assertIn('不符投保資格', csv)
        self.assertNotIn('QA 可投保', csv)
        self.assertNotIn(self.document['id_number'], csv)
        self.assertNotIn('QA 原簽名', csv)

    def test_cutoff_blocks_new_processing_premium_and_confirmation(self):
        self.member.insurance_completed_at = None
        self.member.save(update_fields=['insurance_completed_at'])
        booking = Booking.objects.create(reservation=self.member.reservation,
            date=date(2026, 12, 6), start_time='09:00', end_time='13:00')
        with patch('django.utils.timezone.now', return_value=datetime(2026, 12, 4, 16, 5, tzinfo=utc.utc)):
            self.assertIn('加保截止', self.api.get(self.url).data['insurance_cutoff_error'])
            for response in (
                self.report('processing'),
                self.report('insured', confirm_insured=True),
                self.report('checking', premium_amount='100', currency='TWD'),
                self.api.post(self.url + 'complete/', {'field': 'insurance'}, format='json'),
            ):
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('加保截止', response.data['msg'])
            self.member.refresh_from_db()
            self.assertEqual(self.member.insurance_processing_status, 'pending')
            self.assertIsNone(self.member.insurance_premium_amount)
            self.assertIsNone(self.member.insurance_completed_at)

            self.configure_eligibility(insurance_cutoff_days=True)
            self.assertIn('加保截止', self.report('processing').data['msg'])

            # An explicit per-school setting of zero permits tomorrow.
            self.configure_eligibility(insurance_cutoff_days=0)
            allowed = self.report('processing')
            self.assertEqual(allowed.status_code, 200, allowed.data)
            self.configure_eligibility(insurance_cutoff_days=1)
            booking.date = date(2026, 12, 5)
            booking.save(update_fields=['date'])
            self.member.refresh_from_db()
            response = self.report('insured', confirm_insured=True,
                                   expected_updated_at=self.member.insurance_processing_updated_at.isoformat())
            self.assertEqual(response.status_code, 200, response.data)

    def test_filled_member_data_does_not_mean_insurance_has_been_purchased(self):
        response=self.api.get(self.url)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.data.get('insurance_processing_status'),'pending')
        self.assertIsNone(response.data['insurance_premium_amount'])

    def test_course_dates_are_unique_and_cancelled_courses_do_not_populate_calendar(self):
        for start,end in [('09:00','12:00'),('13:00','15:00')]:
            Booking.objects.create(reservation=self.member.reservation,date='2026-10-21',start_time=start,end_time=end)
        self.assertEqual(self.api.get(self.url).json()['course_dates'],['2026-10-21'])
        self.member.reservation.status='cancelled';self.member.reservation.save()
        response=self.api.get(self.url)
        self.assertEqual(response.data['course_dates'],[])
        self.assertFalse(response.data['can_remind'])

    def test_list_adds_whole_order_dates_and_pending_count_regardless_of_filters(self):
        listing = '/api/admin/snowland/insurance-records/'
        first = self.member.reservation
        # The signed member is complete; the second person of the same course group is not.
        waiting = MemberDetail.objects.create(reservation=first)
        Booking.objects.create(reservation=first, date='2026-10-21', start_time='09:00', end_time='12:00')
        third_day = Reservation.objects.create(group=self.group)
        MemberDetail.objects.create(reservation=third_day, insurance_processing_status='ineligible')
        Booking.objects.create(reservation=third_day, date='2026-10-23', start_time='09:00', end_time='12:00')
        cancelled = Reservation.objects.create(group=self.group, status='cancelled')
        MemberDetail.objects.create(reservation=cancelled)
        Booking.objects.create(reservation=cancelled, date='2026-10-25', start_time='09:00', end_time='12:00')
        other = MemberDetail.objects.create(reservation=Reservation.objects.create(
            group=ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)))

        before_courses = datetime(2026, 10, 1, tzinfo=utc.utc)
        for params in ({'status': 'all'}, {'status': 'missing'}, {'status': 'all', 'processing_status': 'pending'}):
            with self.subTest(params=params), patch('django.utils.timezone.now', return_value=before_courses):
                rows = {row['id']: row for row in self.api.get(listing, {**params, 'page_size': 100}).json()['data']['list']}
                row = rows[waiting.pk]
                self.assertEqual(row['order_id'], self.group.pk)
                self.assertEqual(row['course_dates'], ['2026-10-21'])
                self.assertEqual(row['order_course_dates'], ['2026-10-21', '2026-10-23'])
                self.assertEqual(row['order_pending_count'], 1)
                self.assertEqual(rows[other.pk]['order_course_dates'], [])
                self.assertEqual(rows[other.pk]['order_pending_count'], 0)  # no live session
        waiting.refresh_from_db()
        self.assertIsNone(waiting.insurance_completed_at)
        self.assertEqual(waiting.insurance_processing_status, 'pending')

    def order_summary(self):
        rows = self.api.get('/api/admin/snowland/insurance-records/', {'status': 'all', 'page_size': 100}).json()['data']['list']
        return next(row for row in rows if row['id'] == self.member.pk)

    def add_session(self, reservation, day, **changes):
        return Booking.objects.create(reservation=reservation, date=day, start_time='09:00',
                                      end_time='12:00', **changes)

    def test_order_dates_come_from_live_sessions_even_without_learner_rows(self):
        self.add_session(self.member.reservation, '2026-12-13')
        no_learners = Reservation.objects.create(group=self.group)
        self.add_session(no_learners, '2026-12-14')
        self.add_session(no_learners, '2026-12-16', is_deleted=True)
        self.add_session(Reservation.objects.create(group=self.group), '2026-12-15')
        for changes in ({'status': 'cancelled'}, {'status': 'deleted'}, {'is_deleted': True}):
            self.add_session(Reservation.objects.create(group=self.group, **changes), '2026-12-20')
        row = self.order_summary()
        self.assertEqual(row['course_dates'], ['2026-12-13'])
        self.assertEqual(row['order_course_dates'], ['2026-12-13', '2026-12-14', '2026-12-15'])

    def test_order_pending_count_adds_groups_and_separates_closed_intake(self):
        self.add_session(self.member.reservation, '2026-12-13')
        MemberDetail.objects.create(reservation=self.member.reservation)
        second = Reservation.objects.create(group=self.group)
        MemberDetail.objects.create(reservation=second)
        self.add_session(second, '2026-12-15')
        started = Reservation.objects.create(group=self.group)
        late = MemberDetail.objects.create(reservation=started)
        self.add_session(started, '2026-12-06')
        # 2026-12-05 00:05 in Taipei; the default cutoff closes courses up to 12-06.
        with patch('django.utils.timezone.now', return_value=datetime(2026, 12, 4, 16, 5, tzinfo=utc.utc)):
            row = self.order_summary()
            self.assertEqual((row['order_pending_count'], row['order_cutoff_missing_count']), (2, 1))
            self.assertEqual(row['order_course_dates'], ['2026-12-06', '2026-12-13', '2026-12-15'])
            self.configure_eligibility(insurance_cutoff_days=0)
            row = self.order_summary()
            self.assertEqual((row['order_pending_count'], row['order_cutoff_missing_count']), (3, 0))
        late.refresh_from_db()
        self.assertIsNone(late.insurance_completed_at)

    def test_order_counts_skip_course_groups_without_a_live_session(self):
        self.add_session(self.member.reservation, '2026-12-13')
        archived = Reservation.objects.create(group=self.group, number_of_people=3)
        MemberDetail.objects.create(reservation=archived)
        self.add_session(archived, '2026-12-01', is_deleted=True)
        MemberDetail.objects.create(reservation=Reservation.objects.create(group=self.group, number_of_people=2))
        for changes in ({'status': 'cancelled'}, {'status': 'deleted'}, {'is_deleted': True}):
            dropped = Reservation.objects.create(group=self.group, number_of_people=2, **changes)
            self.add_session(dropped, '2026-12-01')
        with patch('django.utils.timezone.now', return_value=datetime(2026, 12, 4, 16, 5, tzinfo=utc.utc)):
            row = self.order_summary()
        self.assertEqual(row['order_course_dates'], ['2026-12-13'])
        self.assertEqual(
            (row['order_pending_count'], row['order_cutoff_missing_count'], row['order_unbuilt_count']), (0, 0, 0),
        )

    def test_order_unbuilt_places_are_booked_people_minus_learner_rows(self):
        self.add_session(self.member.reservation, '2026-12-13')  # 0 booked, 1 row: never negative
        empty = Reservation.objects.create(group=self.group, number_of_people=2)
        self.add_session(empty, '2026-12-14')
        self.add_session(empty, '2026-12-15')  # two sessions must not double the places
        partial = Reservation.objects.create(group=self.group, number_of_people=3)
        self.add_session(partial, '2026-12-15')
        MemberDetail.objects.create(reservation=partial)
        MemberDetail.objects.create(reservation=partial, is_deleted=True)
        before = MemberDetail.objects.count()
        with patch('django.utils.timezone.now', return_value=datetime(2026, 12, 1, tzinfo=utc.utc)):
            row = self.order_summary()
        self.assertEqual((row['order_pending_count'], row['order_unbuilt_count']), (1, 4))
        self.assertEqual(MemberDetail.objects.count(), before)

    def order_summaries(self, params=None, **headers):
        response = self.api.get(
            '/api/admin/snowland/insurance-records/', {'status': 'all', 'page_size': 100, **(params or {})}, **headers,
        )
        self.assertEqual(response.status_code, 200, response.data)
        data = response.json()['data']
        self.last_list_data = data
        return data['list'], {summary['order_id']: summary for summary in data['order_summaries']}

    def test_order_summaries_cover_unbuilt_only_dates_and_orders_without_learner_rows(self):
        self.add_session(self.member.reservation, '2026-12-13')
        self.add_session(Reservation.objects.create(group=self.group, number_of_people=2), '2026-12-14')
        empty = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        self.add_session(Reservation.objects.create(group=empty, number_of_people=3), '2026-12-14')
        before = MemberDetail.objects.count()
        for params in ({'status': 'all'}, {'status': 'missing'}, {'status': 'all', 'processing_status': 'insured'}):
            with self.subTest(params=params):
                rows, summaries = self.order_summaries(params)
                self.assertNotIn(empty.pk, {row['order_id'] for row in rows})
                self.assertEqual(set(summaries), {self.group.pk, empty.pk})
                mixed, bare = summaries[self.group.pk], summaries[empty.pk]
                self.assertEqual(mixed['order_course_dates'], ['2026-12-13', '2026-12-14'])
                self.assertEqual((mixed['order_unbuilt_count'], mixed['order_learner_count']), (2, 1))
                self.assertEqual(bare['order_course_dates'], ['2026-12-14'])
                self.assertEqual(
                    (bare['order_pending_count'], bare['order_unbuilt_count'], bare['order_learner_count']), (0, 3, 0),
                )
                self.assertEqual(bare['order_number'], empty.order_number)
                self.assertEqual(bare['sn'][-4:], f'{empty.pk:04d}')
                self.assertEqual(set(bare), {
                    'order_id', 'sn', 'order_number', 'campus_name', 'order_course_dates', 'order_pending_count',
                    'order_cutoff_missing_count', 'order_unbuilt_count', 'order_learner_count',
                    'order_extra_days', 'order_addable_days', 'order_extra_days_locked',
                })
        self.assertEqual(MemberDetail.objects.count(), before)
        # Which orders have learner rows across every page, for summary-only cards.
        self.order_summaries()
        self.assertEqual(self.last_list_data['listed_order_ids'], [self.group.pk])
        self.assertEqual(self.last_list_data['day_order_ids'], [])
        self.order_summaries({'course_date': '2026-12-14'})
        self.assertEqual(self.last_list_data['day_order_ids'], [])
        self.order_summaries({'course_date': '2026-12-13'})
        self.assertEqual(self.last_list_data['day_order_ids'], [self.group.pk])

    def test_order_summaries_stay_inside_tenant_campus_and_live_order_scope(self):
        def order(day='2026-12-14', reservation=None, **changes):
            group = ReservationGroup.objects.create(**{'client': self.tenant, 'campus': self.campus_a, **changes})
            self.add_session(Reservation.objects.create(group=group, number_of_people=2, **(reservation or {})), day)
            return group.pk

        visible = order()
        other_campus = order(campus=self.campus_b)
        hidden = {order(client=self.other_tenant, campus=None), order(is_test=True),
                  order(reservation={'status': 'cancelled'}), order(reservation={'status': 'deleted'})}
        archived = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        self.add_session(Reservation.objects.create(group=archived, number_of_people=2), '2026-12-14', is_deleted=True)
        hidden.add(archived.pk)

        _, summaries = self.order_summaries()
        self.assertEqual(set(summaries), {visible, other_campus})
        _, summaries = self.order_summaries(HTTP_X_CAMPUS_ID=str(self.campus_a.pk))
        self.assertEqual(set(summaries), {visible})
        # A campus-limited manager sees only the assigned campus.
        self.sign_in_with_role('campus_manager', ['insurance_records'])
        self.profile.campuses.set([self.campus_a])
        _, summaries = self.order_summaries()
        self.assertEqual(set(summaries), {visible})
        self.assertFalse(hidden & set(summaries))

    def test_save_processing_and_amount_without_mutating_signed_or_member_data(self):
        response=self.api.post(self.report_url,self.payload(status='processing',premium_amount='350.50',currency='jpy'),format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status,'processing')
        self.assertEqual(str(self.member.insurance_premium_amount),'350.50')
        self.assertEqual(self.member.insurance_premium_currency,'JPY')
        self.assertEqual(self.member.insurance_processing_updated_by_id,self.superuser.pk)
        self.assertIsNotNone(self.member.insurance_processing_updated_at)
        self.assertEqual(self.member.insurance_data,self.document)
        self.assertEqual(self.member.waiver_signature,'QA 原簽名')
        self.assertEqual(self.member.waiver_document_snapshot,'QA 原文件')

    def test_invalid_values_do_not_partially_save_or_allow_extra_member_fields(self):
        for changes in ({'premium_amount':'-1','currency':'TWD'}, {'premium_amount':'NaN','currency':'TWD'},
                        {'premium_amount':'12.345','currency':'TWD'}, {'premium_amount':'100','currency':''},
                        {'currency':'123'}, {'status':'bad'}, {'guardian':self.manager.pk},
                        {'insurance_data':{'full_name':'不該覆蓋'}}):
            with self.subTest(changes=changes):
                response=self.api.post(self.report_url,self.payload(**changes),format='json')
                self.assertEqual(response.status_code,400,response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_data,self.document)
        self.assertEqual(self.member.insurance_processing_status,'pending')

    def test_mark_insured_requires_explicit_confirmation_and_never_sets_form_or_signature(self):
        Booking.objects.create(reservation=self.member.reservation, date=timezone.localdate() + timedelta(days=7),
                               start_time='09:00', end_time='12:00')
        self.member.insurance_completed_at=None
        self.member.save(update_fields=['insurance_completed_at'])
        response=self.api.post(self.report_url,self.payload(status='insured'),format='json')
        self.assertEqual(response.status_code,400,response.data)
        response=self.api.post(self.report_url,self.payload(status='insured',confirm_insured=True),format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status,'insured')
        self.assertIsNone(self.member.insurance_completed_at)
        self.assertEqual(self.member.waiver_signature,'QA 原簽名')

    def test_same_staff_member_reopens_saved_insurance_report_with_original_documents(self):
        self.sign_in_with_role('assistant')
        Booking.objects.create(
            reservation=self.member.reservation, date=timezone.localdate() + timedelta(days=14),
            start_time='09:00', end_time='12:00',
        )
        opened = self.api.get(self.url)
        self.assertEqual(opened.status_code, 200, opened.data)
        previous = opened.json()
        self.assertEqual(previous['id'], self.member.pk)
        self.assertTrue(previous['can_process_insurance'])
        self.assertNotEqual(previous['insurance_processing_status'], 'insured')
        saved = self.report(
            'insured', confirm_insured=True,
            expected_updated_at=previous['insurance_processing_updated_at'],
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        del opened, saved
        reopened_client = APIClient()
        reopened_client.force_authenticate(User.objects.get(pk=self.manager.pk))
        reopened = reopened_client.get(self.url)
        self.assertEqual(reopened.status_code, 200, reopened.data)
        after = reopened.json()
        self.assertEqual(after['id'], previous['id'])
        self.assertEqual(after['course_dates'], previous['course_dates'])
        self.assertEqual(after['insurance_processing_status'], 'insured')
        self.assertIsNotNone(after['insurance_processing_updated_at'])
        self.assertEqual(after['insurance_completed_at'], previous['insurance_completed_at'])
        self.assertEqual(after['waiver_signature'], previous['waiver_signature'])

    def test_stale_editor_cannot_overwrite_newer_report(self):
        first=self.api.post(self.report_url,self.payload(status='checking'),format='json')
        self.assertEqual(first.status_code,200,first.data)
        stale=self.api.post(self.report_url,self.payload(status='processing'),format='json')
        self.assertEqual(stale.status_code,409,stale.data)
        updated=self.api.post(self.report_url,self.payload(status='processing',expected_updated_at=first.data['data']['insurance_processing_updated_at']),format='json')
        self.assertEqual(updated.status_code,200,updated.data)

    def test_assistant_can_report_insurance_progress_but_member_forms_remain_readonly(self):
        # Customer slide59 separates operational insurance reporting from signed forms.
        self.profile.role='assistant'
        self.profile.admin_permissions=None
        self.profile.save()
        self.api.force_authenticate(User.objects.get(pk=self.manager.pk))
        detail=self.api.get(self.url)
        self.assertEqual(detail.status_code,200)
        self.assertFalse(detail.data['can_mark_complete'])
        self.assertTrue(detail.data['can_process_insurance'])
        result=self.api.post(self.report_url,self.payload(status='checking',premium_amount='350.50',currency='JPY'),format='json')
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual(self.api.patch(self.url,{'age_range':'19-24y'},format='json').status_code,403)
        self.assertEqual(self.api.post(self.url+'complete/',{'field':'waiver'},format='json').status_code,403)
        self.assertEqual(self.api.get('/api/admin/snowland/campuses/').status_code,403)
        self.assertEqual(self.api.get('/api/admin/snowland/payroll-statements/').status_code,403)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status,'checking')
        self.assertEqual(self.member.insurance_processing_updated_by_id,self.manager.pk)
        self.assertEqual(self.member.insurance_data,self.document)
        self.assertEqual(self.member.waiver_signature,'QA 原簽名')
        self.assertEqual(self.member.waiver_document_snapshot,'QA 原文件')

    def test_assistant_insured_report_still_needs_confirmation_and_cannot_forge_form_fields(self):
        Booking.objects.create(reservation=self.member.reservation, date=timezone.localdate() + timedelta(days=7),
                               start_time='09:00', end_time='12:00')
        self.profile.role='assistant';self.profile.admin_permissions=None;self.profile.save()
        self.api.force_authenticate(User.objects.get(pk=self.manager.pk))
        self.assertEqual(self.api.post(self.report_url,self.payload(status='insured'),format='json').status_code,400)
        self.assertEqual(self.api.post(self.report_url,self.payload(insurance_data={'full_name':'不應改動'}),format='json').status_code,400)
        result=self.api.post(self.report_url,self.payload(status='insured',confirm_insured=True),format='json')
        self.assertEqual(result.status_code,200,result.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status,'insured')
        self.assertEqual(self.member.insurance_data,self.document)
        self.assertEqual(self.member.waiver_document_version,'QA-v1')

    def test_assistant_processing_requires_current_permission_scope_and_csrf(self):
        self.profile.role='assistant';self.profile.admin_permissions=None;self.profile.save()
        api=APIClient(enforce_csrf_checks=True);api.force_login(User.objects.get(pk=self.manager.pk))
        self.assertEqual(api.post(self.report_url,self.payload(),format='json').status_code,403)
        self.assertEqual(api.get(self.url).status_code,200)
        token=api.cookies['csrftoken'].value
        self.assertEqual(api.post(self.report_url,self.payload(),format='json',HTTP_X_CSRFTOKEN=token,
            HTTP_X_CAMPUS_ID=str(self.campus_b.pk)).status_code,404)
        self.assertEqual(api.post(self.report_url,self.payload(),format='json',HTTP_X_CSRFTOKEN=token).status_code,200)
        self.profile.admin_permissions=['orders'];self.profile.save(update_fields=['admin_permissions'])
        self.assertEqual(api.get(self.url).status_code,403)
        self.assertEqual(api.post(self.report_url,self.payload(),format='json',HTTP_X_CSRFTOKEN=token).status_code,403)

    def test_generic_patch_cannot_rebind_guardian_or_rewrite_form_completion(self):
        response=self.api.patch(self.url,{'guardian':self.manager.pk,'insurance_completed_at':None},format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.member.refresh_from_db()
        self.assertIsNone(self.member.guardian_id)
        self.assertIsNotNone(self.member.insurance_completed_at)

    def test_processing_uses_campus_scope_and_requires_csrf(self):
        self.profile.admin_permissions=['insurance_records']
        self.profile.save()
        self.api.force_authenticate(User.objects.get(pk=self.manager.pk))
        self.group.campus=self.campus_b
        self.group.save(update_fields=['campus'])
        self.assertEqual(self.api.post(self.report_url,self.payload(),format='json').status_code,404)
        api=APIClient(enforce_csrf_checks=True)
        api.force_login(self.superuser)
        self.assertEqual(api.post(self.report_url,self.payload(),format='json').status_code,403)
        api.get(self.url)
        allowed=api.post(self.report_url,self.payload(),format='json',HTTP_X_CSRFTOKEN=api.cookies['csrftoken'].value)
        self.assertEqual(allowed.status_code,200,allowed.data)
