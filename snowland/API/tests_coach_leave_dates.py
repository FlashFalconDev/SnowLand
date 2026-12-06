from datetime import datetime, timezone as datetime_timezone
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach, CoachLeaveRequest
from Resorts.models import Campus, OperatingPolicy
from booking.models import Booking, Payment, Reservation, ReservationGroup


@override_settings(TIME_ZONE='Asia/Taipei')
class CoachLeaveCalendarDateTests(TestCase):
    def test_cross_campus_leave_enforces_strictest_rules_even_with_selected_campus(self):
        other=Campus.objects.create(client=self.tenant,code='b',name='B')
        self.coach.campuses.add(other)
        OperatingPolicy.objects.create(client=self.tenant,campus=other,leave_advance_days=5,
            leave_max_consecutive_days=1,leave_daily_coach_limit=1)
        rules=self.api.get(self.url,{'campus_id':self.campus.pk}).data['data']
        self.assertEqual(rules['leave_advance_days'],5)
        self.assertEqual(rules['leave_max_consecutive_days'],1)
        rejected=self.post(campus_id=self.campus.pk)
        self.assertEqual(rejected.status_code,400)
        self.assertIn('提前 5 天',rejected.data['msg'])
        self.assertEqual(self.post(start_date='2026-10-23',end_date='2026-10-24').status_code,400)
        self.assertEqual(self.post(start_date='2026-10-23',end_date='2026-10-23').status_code,200)

    def test_cross_campus_daily_limit_uses_each_campus_separately(self):
        other=Campus.objects.create(client=self.tenant,code='b',name='B')
        self.coach.campuses.add(other)
        OperatingPolicy.objects.create(client=self.tenant,campus=other,leave_advance_days=3,
            leave_max_consecutive_days=2,leave_daily_coach_limit=1)
        colleague=Coach.objects.create(client=self.tenant,name='B colleague')
        colleague.campuses.add(other)
        CoachLeaveRequest.objects.create(coach=colleague,start_date='2026-10-21',end_date='2026-10-21',reason='QA',status='approved')
        response=self.post(campus_id=self.campus.pk)
        self.assertEqual(response.status_code,400)
        self.assertIn('（B）',response.data['msg'])
        self.assertFalse(CoachLeaveRequest.objects.filter(coach=self.coach).exists())

    def setUp(self):
        self.tenant=Client.objects.create(name='SnowLand',internal_code='snowland')
        self.campus=Campus.objects.create(client=self.tenant,code='a',name='A')
        self.user=User.objects.create_user('coach',password='test-password')
        profile=self.user.userprofile;profile.is_coach=True;profile.save()
        self.coach=Coach.objects.create(client=self.tenant,user=self.user,name='QA coach')
        self.coach.campuses.add(self.campus)
        OperatingPolicy.objects.create(client=self.tenant,campus=self.campus,leave_advance_days=3,
            leave_max_consecutive_days=2,leave_daily_coach_limit=2)
        self.api=APIClient();self.api.force_authenticate(self.user)
        self.url='/api/admin/snowland/coach/apply-leave/'
        # The school's date is already Oct 18; UTC is still Oct 17.
        self.now=datetime(2026,10,17,16,30,tzinfo=datetime_timezone.utc)

    def post(self,**changes):
        with patch('django.utils.timezone.now',return_value=self.now):
            return self.api.post(self.url,{'start_date':'2026-10-21','end_date':'2026-10-21','reason':'QA假請假',**changes},format='json')

    def test_three_day_rule_uses_school_local_date_not_utc(self):
        result=self.post(start_date='2026-10-20',end_date='2026-10-20')
        self.assertEqual(result.status_code,400,result.data)
        self.assertIn('提前 3 天',result.data['msg'])
        self.assertFalse(CoachLeaveRequest.objects.exists())

    def test_exact_three_local_days_is_valid_and_saved_once(self):
        result=self.post();self.assertEqual(result.status_code,200,result.data)
        row=CoachLeaveRequest.objects.get();self.assertEqual(str(row.start_date),'2026-10-21')
        self.assertEqual(row.status,'pending');self.assertEqual(row.coach,self.coach)
        self.assertEqual(self.post().status_code,400)
        self.assertEqual(CoachLeaveRequest.objects.count(),1)

    def test_malformed_field_types_are_400_not_500(self):
        for fields in [{'start_date':[]},{'end_date':{}},{'reason':['QA']},{'reason':{'text':'QA'}},{'reason':'x'*1001}]:
            with self.subTest(fields=fields):
                result=self.post(**fields)
                self.assertEqual(result.status_code,400,result.data)
        self.assertFalse(CoachLeaveRequest.objects.exists())

    def test_invalid_campus_identifier_is_400_not_500(self):
        for value in ([],{},True,'not-an-id',-1):
            with self.subTest(value=value):
                result=self.post(campus_id=value)
                self.assertEqual(result.status_code,400,result.data)
        self.assertFalse(CoachLeaveRequest.objects.exists())

    def test_rules_get_uses_same_school_day_and_current_policy_without_writes(self):
        policy=OperatingPolicy.objects.get(client=self.tenant,campus=self.campus)
        policy.leave_advance_days=5;policy.save(update_fields=['leave_advance_days'])
        policies_before=OperatingPolicy.objects.count()
        with patch('django.utils.timezone.now',return_value=self.now):
            result=self.api.get(self.url)
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual(result.data['data'],{'today':'2026-10-18','minimum_start_date':'2026-10-23',
            'leave_advance_days':5,'leave_max_consecutive_days':2,'leave_daily_coach_limit':2})
        self.assertFalse(CoachLeaveRequest.objects.exists())
        self.assertEqual(OperatingPolicy.objects.count(),policies_before)

    def test_rules_get_checks_role_and_campus(self):
        self.assertEqual(self.api.get(self.url,{'campus_id':'bad'}).status_code,400)
        other=Client.objects.create(name='Other',internal_code='other')
        campus=Campus.objects.create(client=other,code='other',name='Other')
        self.assertEqual(self.api.get(self.url,{'campus_id':campus.pk}).status_code,400)
        self.api.force_authenticate(User.objects.create_user('ordinary'))
        self.assertEqual(self.api.get(self.url).status_code,403)

    def test_rules_without_saved_policy_do_not_create_settings_on_read(self):
        OperatingPolicy.objects.all().delete()
        self.assertEqual(self.api.get(self.url).status_code,200)
        self.assertFalse(OperatingPolicy.objects.exists())

    def test_admin_consecutive_day_setting_immediately_controls_coach_read_and_submit(self):
        # Three days are rejected by the existing two-day rule before changing it.
        before=self.post(end_date='2026-10-23')
        self.assertEqual(before.status_code,400)
        self.assertIn('最多連續 2 天',before.data['msg'])
        policy=OperatingPolicy.objects.get(client=self.tenant,campus=self.campus)
        admin=APIClient();admin.force_authenticate(User.objects.create_superuser('policy-hq'))
        updated=admin.patch(f'/api/admin/snowland/operating-policies/{policy.pk}/',
            {'leave_max_consecutive_days':3},format='json')
        self.assertEqual(updated.status_code,200,updated.data)
        self.assertEqual(self.api.get(self.url).data['data']['leave_max_consecutive_days'],3)
        accepted=self.post(end_date='2026-10-23')
        self.assertEqual(accepted.status_code,200,accepted.data)
        self.assertEqual(CoachLeaveRequest.objects.get().leave_days,3)
        rejected=self.post(end_date='2026-10-24')
        self.assertEqual(rejected.status_code,400,rejected.data)
        self.assertIn('最多連續 3 天',rejected.data['msg'])
        self.assertEqual(CoachLeaveRequest.objects.count(),1)

    def test_invalid_policy_integer_fields_do_not_partially_change_saved_rules(self):
        policy=OperatingPolicy.objects.get(client=self.tenant,campus=self.campus)
        admin=APIClient();admin.force_authenticate(User.objects.create_superuser('policy-validation-hq'))
        url=f'/api/admin/snowland/operating-policies/{policy.pk}/'
        for field in ('unpaid_hold_days','provisional_extra_groups','leave_advance_days','leave_daily_coach_limit','leave_max_consecutive_days'):
            for value in (-1,1.5,True,'',None,{},[]):
                with self.subTest(field=field,value=value):
                    response=admin.patch(url,{field:value,'cancellation_fee_percent':7},format='json')
                    self.assertEqual(response.status_code,400,response.data)
                    self.assertIn(field,response.data)
                    policy.refresh_from_db()
                    self.assertEqual(getattr(policy,field),{'unpaid_hold_days':3,'provisional_extra_groups':3,
                        'leave_advance_days':3,'leave_daily_coach_limit':2,'leave_max_consecutive_days':2}[field])
                    self.assertEqual(policy.cancellation_fee_percent,5)
                    self.assertEqual(policy.leave_max_consecutive_days,2)

    def affected_course(self):
        group=ReservationGroup.objects.create(client=self.tenant,campus=self.campus,user=self.user)
        reservation=Reservation.objects.create(group=group,preferred_coach=self.coach,status='manually_assigned')
        Booking.objects.create(reservation=reservation,date='2026-10-21',start_time='09:00',end_time='12:00')
        return reservation

    def test_leave_links_affected_course_without_cancelling_it(self):
        reservation=self.affected_course()
        result=self.post();self.assertEqual(result.status_code,200,result.data)
        row=CoachLeaveRequest.objects.get()
        self.assertEqual(list(row.affected_reservations.values_list('pk',flat=True)),[reservation.pk])
        self.assertEqual(result.data['data']['affected_count'],1)
        reservation.refresh_from_db();self.assertEqual(reservation.status,'manually_assigned')

    def test_failed_affected_course_link_leaves_no_partial_application(self):
        reservation=self.affected_course()
        manager=CoachLeaveRequest.affected_reservations.related_manager_cls
        with patch.object(manager,'set',side_effect=RuntimeError('QA affected-course link failure')):
            with self.assertRaisesRegex(RuntimeError,'QA affected-course link failure'):
                self.post()
        self.assertFalse(CoachLeaveRequest.objects.exists())
        reservation.refresh_from_db();self.assertEqual(reservation.status,'manually_assigned')
        # Retrying after recovery must create exactly one complete application.
        self.assertEqual(self.post().status_code,200)
        self.assertEqual(CoachLeaveRequest.objects.count(),1)


class MyCalendarLeaveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='Calendar School', internal_code='calendar')
        cls.campus = Campus.objects.create(client=cls.tenant, code='a', name='A')
        cls.user = User.objects.create_user('calendar-coach')
        profile = cls.user.userprofile
        profile.is_coach = True
        profile.save()
        cls.coach = Coach.objects.create(
            client=cls.tenant, user=cls.user, name='Calendar coach', schedule_visibility='fourteen_days',
        )
        cls.coach.campuses.add(cls.campus)

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def leave(self, start, end=None, *, coach=None, status='approved'):
        CoachLeaveRequest.objects.create(
            coach=coach or self.coach, start_date=start, end_date=end or start,
            status=status, reason='PRIVATE-QA-REASON', processing_result='PRIVATE-QA-REVIEW',
        )

    def calendar(self, start='2026-12-01', end='2026-12-31', *, tenant='calendar', **headers):
        response = self.api.get(
            f'/api/admin/{tenant}/coach/my-calendar/', {'start': start, 'end': end}, **headers,
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.json()['data']

    def test_only_approved_leave_dates_are_returned(self):
        self.leave('2026-12-07')
        for day, status in enumerate(('pending', 'rejected', 'cancelled'), start=8):
            self.leave(f'2026-12-{day:02}', status=status)
        self.leave('2026-11-30')
        self.leave('2027-01-01')

        data = self.calendar()
        self.assertEqual(data['leaves'], [{'start_date': '2026-12-07', 'end_date': '2026-12-07'}])
        self.assertEqual(data['list'], [])
        self.assertEqual(data['total'], 0)
        self.assertEqual(data['visibility_mode'], 'recent_14_days')
        self.assertEqual(self.calendar(start='', end='')['leaves'], [])

    def test_multiday_leave_is_clipped_to_each_month_beyond_course_window(self):
        self.leave('2026-12-30', '2027-01-03')
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.user)
        reservation = Reservation.objects.create(group=group, preferred_coach=self.coach, status='manually_assigned')
        for day in ('2026-12-15', '2026-12-16'):
            Booking.objects.create(
                reservation=reservation, date=day, start_time='09:00', end_time='12:00', is_scheduled=True,
            )
        Payment.objects.create(reservation_group=group, status='paid')

        now = datetime(2026, 12, 1, 4, tzinfo=datetime_timezone.utc)
        with patch('django.utils.timezone.now', return_value=now):
            december = self.calendar()
            january = self.calendar('2027-01-01', '2027-01-31')
            past = self.calendar('2026-11-01', '2026-11-30')

        self.assertEqual(december['leaves'], [{'start_date': '2026-12-30', 'end_date': '2026-12-31'}])
        self.assertEqual([row['date'] for row in december['list']], ['2026-12-15'])
        self.assertEqual(december['total'], 1)
        self.assertEqual(january['leaves'], [{'start_date': '2027-01-01', 'end_date': '2027-01-03'}])
        self.assertEqual(january['total'], 0)
        self.assertEqual(past['leaves'], [])

    def test_campus_selection_cannot_expose_colleagues_leave(self):
        other_campus = Campus.objects.create(client=self.tenant, code='b', name='B')
        self.coach.campuses.add(other_campus)
        for day, campus in ((8, self.campus), (9, other_campus)):
            colleague = Coach.objects.create(client=self.tenant, name=self.coach.name)
            colleague.campuses.add(campus)
            self.leave(f'2026-12-{day:02}', coach=colleague)
        self.leave('2026-12-07')

        for campus in (self.campus, other_campus):
            with self.subTest(campus=campus.code):
                self.assertEqual(
                    self.calendar(HTTP_X_CAMPUS_ID=str(campus.pk))['leaves'],
                    [{'start_date': '2026-12-07', 'end_date': '2026-12-07'}],
                )

    def test_tenant_scope_keeps_the_same_users_coach_profiles_separate(self):
        other_tenant = Client.objects.create(name='Other Calendar School', internal_code='other-calendar')
        other_coach = Coach.objects.create(client=other_tenant, user=self.user, name=self.coach.name)
        self.leave('2026-12-07')
        self.leave('2026-12-10', coach=other_coach)

        self.assertEqual(self.calendar()['leaves'], [{'start_date': '2026-12-07', 'end_date': '2026-12-07'}])
        self.assertEqual(
            self.calendar(tenant='other-calendar')['leaves'],
            [{'start_date': '2026-12-10', 'end_date': '2026-12-10'}],
        )
        foreign = Client.objects.create(name='Foreign Calendar School', internal_code='foreign-calendar')
        response = self.api.get(f'/api/admin/{foreign.internal_code}/coach/my-calendar/')
        self.assertEqual(response.status_code, 403)
