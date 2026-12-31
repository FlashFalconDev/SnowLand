from datetime import date, time, timedelta
from unittest.mock import patch

from django.test import TestCase
from booking import tests_advanced_booking_scope as fixtures
from booking.models import ReservationGroup, Reservation, Booking, SharedCourseClass
from booking.scheduler import _weekly_coach_load, assign_coachs, reassign_single_reservation
from Coach.models import Coach,CoachResort,CoachCourseLevel,CoachLeaveRequest
from Coursekit.models import CourseTemplate
from Resorts.models import Campus, Resorts
from Client.models import Client, ModuleInfo, ModuleSetting


class SchedulerScopeLeaveTests(TestCase):
    no_default_coach = True

    def setUp(self):
        fixtures.AdvancedBookingScopeTests.setUp(self)
        self.group=ReservationGroup.objects.create(client=self.client_record,campus=self.campus)
        self.row=Reservation.objects.create(group=self.group,resort=self.resort,course_type=self.private_template.course_type,course_template=self.private_template,number_of_people=1,max_ability_level='no_exp',ability_level_counts={'no_exp':1})
        day=self.payload['cart'][0]['courses'][0]['date']
        self.booking=Booking.objects.create(reservation=self.row,date=day,start_time='09:00',end_time='13:00')
        self.booking.refresh_from_db()

    def coach(self,client=None,campus=None):
        coach=Coach.objects.create(client=client or self.client_record,name='QA排課',languages=['zh'],availability_status='active')
        coach.campuses.add(campus or self.campus)
        CoachResort.objects.create(coach=coach,resort=self.resort)
        CoachCourseLevel.objects.create(coach=coach,course_type=self.private_template.course_type,ability_levels=['no_exp'],price_level='Lv1')
        return coach

    def outside_season(self):
        # These tests pin the weekly window. Season fairness (default 11-01..04-30) would
        # count the other weeks first, so January is placed outside a summer-only season.
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})
        ModuleSetting.objects.update_or_create(client=self.client_record, module=module, defaults={
            'settings': {'scheduler_season_start': '05-01', 'scheduler_season_end': '10-31'},
        })

    def assert_unassigned(self):
        success,report=assign_coachs(reservations_to_assign=[self.row])
        self.assertFalse(success)
        self.row.refresh_from_db();self.booking.refresh_from_db()
        self.assertIsNone(self.row.preferred_coach_id);self.assertFalse(self.booking.is_scheduled)
        return report

    def lesson(self, day, starts, ends, *, coach=None, group=None, resort=None, template=None,
               status='manually_assigned', scheduled=True, shared=None):
        template = template or self.private_template
        reservation = Reservation.objects.create(
            group=group or self.group, resort=resort or self.resort, course_type=template.course_type,
            course_template=template, max_ability_level='no_exp', preferred_coach=coach,
            status=status, shared_course_class=shared,
        )
        return Booking.objects.create(
            reservation=reservation, date=day, start_time=time(starts), end_time=time(ends),
            is_scheduled=scheduled,
        )

    def assign_target(self, expected):
        Reservation.objects.filter(pk=self.row.pk).update(status='created', preferred_coach=None)
        self.row.bookings.update(is_scheduled=False)
        success, report = assign_coachs([self.row])
        self.assertTrue(success, report)
        self.row.refresh_from_db()
        self.assertEqual(self.row.preferred_coach_id, expected.pk)
        self.assertFalse(self.row.bookings.live().filter(is_scheduled=False).exists())

    def test_automatic_assignment_waits_until_coach_is_in_employment(self):
        coach = self.coach()
        Coach.objects.filter(pk=coach.pk).update(employment_start=self.booking.date + timedelta(days=1))
        report = self.assert_unassigned()
        self.assertIn('到離職日期', report['conflict_details']['reason'])
        Coach.objects.filter(pk=coach.pk).update(employment_start=self.booking.date)
        self.assign_target(coach)

    def test_weekly_minutes_win_over_resort_score_and_include_another_campus(self):
        first, second = self.coach(), self.coach()
        first.coachresort_set.update(assignment_score=0)
        second.coachresort_set.update(assignment_score=20)
        day = date(2027, 1, 6)
        Booking.objects.filter(pk=self.booking.pk).update(date=day)
        resort = Resorts.objects.create(client=self.client_record, name='other-field')
        campus = Campus.objects.create(client=self.client_record, name='Other', code='other')
        campus.resorts.add(resort)
        first.campuses.add(campus)
        CoachResort.objects.create(coach=first, resort=resort)
        group = ReservationGroup.objects.create(client=self.client_record, campus=campus)
        self.lesson(day - timedelta(days=1), 9, 15, coach=first, group=group, resort=resort)
        self.lesson(day - timedelta(days=1), 9, 13, coach=second)
        self.assign_target(second)

    def test_monday_to_sunday_window_and_stable_tie_order(self):
        first, second = self.coach(), self.coach()
        self.outside_season()
        monday = date(2027, 1, 4)
        Booking.objects.filter(pk=self.booking.pk).update(date=monday)
        self.lesson(monday - timedelta(days=1), 8, 20, coach=first)
        self.lesson(monday + timedelta(days=7), 8, 20, coach=first)
        self.lesson(monday + timedelta(days=6), 9, 10, coach=second)
        self.assign_target(first)

        self.lesson(monday + timedelta(days=1), 9, 10, coach=first)
        self.assign_target(first)  # Matching business ranks finish with coach ID.
        CoachCourseLevel.objects.filter(coach=second).update(course_order=0)
        CoachCourseLevel.objects.filter(coach=first).update(course_order=1)
        self.assign_target(second)

    def test_cross_week_choice_weights_minutes_in_each_week_and_keeps_the_group(self):
        first, second = self.coach(), self.coach()
        sunday = date(2027, 1, 10)
        monday = sunday + timedelta(days=1)
        Booking.objects.filter(pk=self.booking.pk).update(date=sunday, end_time=time(11))
        Booking.objects.create(reservation=self.row, date=monday, start_time=time(9), end_time=time(13))
        self.lesson(monday + timedelta(days=1), 9, 15, coach=first)
        self.lesson(sunday - timedelta(days=1), 9, 17, coach=second)
        self.assign_target(second)

    def test_shared_class_counts_once_and_load_uses_one_query(self):
        first, second = self.coach(), self.coach()
        monday = date(2027, 1, 4)
        Booking.objects.filter(pk=self.booking.pk).update(date=monday)
        tuesday = monday + timedelta(days=1)
        shared = SharedCourseClass.objects.create(
            client=self.client_record, campus=self.campus, resort=self.resort, template=self.private_template,
            date=tuesday, start_time=time(9), end_time=time(12), ability_level='no_exp', status='ready',
        )
        sibling_order = ReservationGroup.objects.create(client=self.client_record, campus=self.campus)
        self.lesson(tuesday, 9, 12, coach=first, shared=shared, status='pending_coach_confirmation')
        self.lesson(tuesday, 9, 12, coach=first, shared=shared, group=sibling_order, status='completed')
        # 第二位的課是另一位客人的訂單；同一張訂單已有的教練會被沿用（規則 1A），不能混在目標訂單裡。
        other_customer = ReservationGroup.objects.create(client=self.client_record, campus=self.campus)
        self.lesson(tuesday, 9, 13, coach=second, group=other_customer)
        with self.assertNumQueries(1):
            load = _weekly_coach_load({first.pk, second.pk}, {monday})
        self.assertEqual(dict(load), {(first.pk, monday): 180, (second.pk, monday): 240})
        self.assign_target(first)

    def test_inactive_test_and_foreign_lessons_do_not_count(self):
        first, second = self.coach(), self.coach()
        monday = date(2027, 1, 4)
        Booking.objects.filter(pk=self.booking.pk).update(date=monday)
        tuesday = monday + timedelta(days=1)
        foreign = Client.objects.create(name='Foreign', internal_code='foreign')
        for group in (
            ReservationGroup.objects.create(client=self.client_record, is_test=True),
            ReservationGroup.objects.create(client=self.client_record, is_deleted=True),
            ReservationGroup.objects.create(client=foreign),
        ):
            self.lesson(tuesday, 9, 15, coach=first, group=group)
        self.lesson(tuesday, 9, 15, coach=first, status='cancelled')
        self.lesson(tuesday, 9, 15, coach=first, scheduled=False)
        archived = self.lesson(tuesday, 9, 15, coach=first)
        Booking.all_objects.filter(pk=archived.pk).update(is_deleted=True)
        self.lesson(tuesday, 9, 10, coach=second)
        self.assign_target(first)

    def test_active_wins_over_a_lighter_passive_coach(self):
        active, passive = self.coach(), self.coach()
        passive.availability_status = 'passive'
        passive.save(update_fields=['availability_status'])
        monday = date(2027, 1, 4)
        Booking.objects.filter(pk=self.booking.pk).update(date=monday)
        self.lesson(monday + timedelta(days=1), 9, 15, coach=active)
        self.assign_target(active)
        self.private_template.allowed_coaches.set([passive])
        self.assign_target(passive)
        self.assertEqual(self.row.status, 'pending_coach_confirmation')

    def test_backtracking_releases_tentative_minutes(self):
        first, second, third = self.coach(), self.coach(), self.coach()
        monday = date(2027, 1, 4)
        Booking.objects.filter(pk=self.booking.pk).update(date=monday)
        self.private_template.allowed_coaches.set([first, second])
        restricted = CourseTemplate.objects.create(course_type=self.row.course_type, name='Restricted', duration_hours=4)
        restricted.allowed_coaches.set([first, third])
        others = [
            self.lesson(
                monday, 9, 13, template=restricted, status='created', scheduled=False,
                group=ReservationGroup.objects.create(client=self.client_record, campus=self.campus),
            ).reservation
            for _ in range(2)
        ]
        actual_load = _weekly_coach_load({first.pk, second.pk, third.pk}, {monday})
        with patch('booking.scheduler._weekly_coach_load', return_value=actual_load):
            success, report = assign_coachs([self.row, *others])
        self.assertTrue(success, report)
        self.row.refresh_from_db()
        self.assertEqual(self.row.preferred_coach_id, second.pk)
        self.assertEqual(dict(actual_load), {(coach.pk, monday): 240 for coach in (first, second, third)})

    def test_refusal_reassignment_uses_the_lesson_week_before_resort_priority(self):
        rejected, first, second = self.coach(), self.coach(), self.coach()
        self.outside_season()
        first.coachresort_set.update(resort_priority=1)
        second.coachresort_set.update(resort_priority=5)
        sunday = date(2027, 1, 10)
        Booking.objects.filter(pk=self.booking.pk).update(date=sunday)
        self.row.rejected_coaches.add(rejected)
        self.lesson(sunday - timedelta(days=1), 9, 15, coach=first)
        self.lesson(sunday - timedelta(days=1), 9, 13, coach=second)
        self.lesson(sunday + timedelta(days=1), 8, 20, coach=second)
        self.assertTrue(reassign_single_reservation(self.row.pk))
        self.row.refresh_from_db()
        self.assertEqual(self.row.preferred_coach_id, second.pk)

    def test_stale_foreign_coach_links_cannot_cross_company(self):
        self.coach(client=Client.objects.create(name='Other',internal_code='other'))
        self.assert_unassigned()

    def test_resort_link_does_not_grant_another_campus_assignment(self):
        other=Campus.objects.create(client=self.client_record,name='Other',code='other')
        self.coach(campus=other)
        self.assert_unassigned()

    def test_approved_leave_is_not_automatically_booked(self):
        coach=self.coach()
        CoachLeaveRequest.objects.create(coach=coach,start_date=self.booking.date,end_date=self.booking.date,status='approved',reason='QA')
        self.assert_unassigned()

    def test_pending_or_cancelled_leave_does_not_block_available_coach(self):
        coach=self.coach()
        leave=CoachLeaveRequest.objects.create(coach=coach,start_date=self.booking.date,end_date=self.booking.date,status='pending',reason='QA')
        for state in ['pending','cancelled','rejected']:
            leave.status=state;leave.save()
            success,_=assign_coachs(reservations_to_assign=[self.row]);self.assertTrue(success)

    def test_preferred_coach_also_cannot_bypass_approved_leave(self):
        coach=self.coach();self.row.preferred_coach=coach;self.row.is_preferred_coach=True;self.row.save()
        CoachLeaveRequest.objects.create(coach=coach,start_date=self.booking.date,end_date=self.booking.date,status='approved',reason='QA')
        success,_=assign_coachs(reservations_to_assign=[self.row]);self.assertFalse(success)
        self.booking.refresh_from_db();self.assertFalse(self.booking.is_scheduled)

    def test_cross_day_leave_automatically_uses_different_coaches(self):
        from datetime import timedelta
        day2=self.booking.date+timedelta(days=1)
        Booking.objects.create(reservation=self.row,date=day2,start_time='09:00',end_time='13:00')
        first=self.coach();second=self.coach()
        CoachLeaveRequest.objects.create(coach=first,start_date=day2,end_date=day2,status='approved',reason='QA')
        CoachLeaveRequest.objects.create(coach=second,start_date=self.booking.date,end_date=self.booking.date,status='approved',reason='QA')
        success,report=assign_coachs(reservations_to_assign=[self.row])
        self.assertTrue(success, report)
        self.assertEqual(list(Booking.objects.filter(reservation__group=self.group).order_by('date')
                              .values_list('reservation__preferred_coach_id', 'is_scheduled')),
                         [(first.pk, True), (second.pk, True)])

    def test_candidate_lookup_excludes_foreign_coach_despite_stale_links(self):
        from booking.scheduler import get_feasible_coaches
        foreign=self.coach(client=Client.objects.create(name='Other',internal_code='other'))
        own=self.coach()
        candidates=get_feasible_coaches('zh',self.resort,self.row.course_type_id,'no_exp',course_template=self.private_template)
        self.assertIn(own,candidates)
        self.assertNotIn(foreign,candidates)

    def test_date_suggestions_exclude_approved_leave_and_keep_other_days(self):
        from datetime import timedelta
        from booking.scheduler import _generate_suggestion_report
        coach=self.coach()
        CoachLeaveRequest.objects.create(coach=coach,start_date=self.booking.date,end_date=self.booking.date,status='approved',reason='QA')
        report=_generate_suggestion_report([self.booking.date],[coach],{},nearby_days=1)['suggestions']
        self.assertNotIn(str(self.booking.date),report)
        self.assertEqual(report[str(self.booking.date+timedelta(days=1))]['上午']['available_sessions'],1)

    def test_pending_leave_still_allows_date_suggestions(self):
        from booking.scheduler import _generate_suggestion_report
        coach=self.coach()
        CoachLeaveRequest.objects.create(coach=coach,start_date=self.booking.date,end_date=self.booking.date,status='pending',reason='QA')
        report=_generate_suggestion_report([self.booking.date],[coach],{},nearby_days=0)['suggestions']
        self.assertEqual(report[str(self.booking.date)]['全天']['available_sessions'],1)

    def assert_preferred_rejected(self,coach):
        self.row.preferred_coach=coach;self.row.is_preferred_coach=True;self.row.save()
        success,_=assign_coachs(reservations_to_assign=[self.row])
        self.assertFalse(success)
        self.booking.refresh_from_db();self.assertFalse(self.booking.is_scheduled)

    def test_preferred_coach_cannot_bypass_course_qualification(self):
        coach=self.coach()
        CoachCourseLevel.objects.filter(coach=coach).delete()
        self.assert_preferred_rejected(coach)

    def test_preferred_coach_cannot_bypass_requested_language(self):
        coach=self.coach();coach.languages=['en'];coach.save()
        self.assert_preferred_rejected(coach)

    def test_preferred_coach_cannot_bypass_required_ability(self):
        coach=self.coach();self.row.max_ability_level='level3';self.row.save()
        self.assert_preferred_rejected(coach)

    def test_public_booking_with_ineligible_preference_never_opens_payment(self):
        # Checkout now applies the scheduler's language rule, so no order or payment is created.
        from copy import deepcopy
        from booking.models import Payment
        coach=self.coach();coach.languages=['en'];coach.save()
        self.coach()  # another qualified coach keeps the slot bookable while this one is ineligible
        self.resort.auto_scheduling_enabled=True;self.resort.save()
        body=deepcopy(self.payload);body['cart'][0]['coach']=coach.pk
        groups=ReservationGroup.objects.count()
        result=self.api.post('/booking/snowland/api/create-reservation/',body,format='json')
        self.assertEqual(result.status_code,400,result.data)
        self.assertIn('語言不含中文',result.data['msg'])
        self.assertEqual(result.data['reason_codes'],['missing_language'])
        self.assertEqual(ReservationGroup.objects.count(),groups)
        self.assertFalse(Payment.objects.exists())

    def test_template_named_coaches_are_a_restriction_not_only_priority(self):
        from booking.scheduler import get_feasible_coaches,coach_matches_course_template
        named=self.coach();outside=self.coach()
        self.private_template.allowed_coaches.add(named)
        candidates=get_feasible_coaches('zh',self.resort,self.row.course_type_id,'no_exp',course_template=self.private_template)
        self.assertEqual([coach.pk for coach in candidates],[named.pk])
        self.assertFalse(coach_matches_course_template(outside,self.private_template))
        self.assert_preferred_rejected(outside)

    def test_empty_template_coach_list_keeps_all_qualified_coaches(self):
        from booking.scheduler import get_feasible_coaches
        first=self.coach();second=self.coach()
        candidates=get_feasible_coaches('zh',self.resort,self.row.course_type_id,'no_exp',course_template=self.private_template)
        self.assertEqual({coach.pk for coach in candidates},{first.pk,second.pk})

    def test_public_coach_picker_excludes_template_outsiders(self):
        named=self.coach();self.coach()
        self.private_template.allowed_coaches.add(named)
        self.resort.auto_scheduling_enabled=True;self.resort.save()
        result=self.api.get('/booking/snowland/api/coaches/',{
            'resort':self.resort.name,'courseType':self.row.course_type_id,
            'courseTemplateId':self.private_template.pk,'abilityLevel':'no_exp',
            'campusId':self.campus.pk,
        })
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual([row['pk'] for row in result.data['coach_list']],[named.pk])

    def test_named_coach_leave_does_not_fall_back_to_unlisted_coach(self):
        named=self.coach();self.coach()
        self.private_template.allowed_coaches.add(named)
        CoachLeaveRequest.objects.create(coach=named,start_date=self.booking.date,end_date=self.booking.date,status='approved',reason='QA')
        self.assert_unassigned()
