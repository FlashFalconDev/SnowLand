import json
from datetime import date, datetime, time, timedelta, timezone as datetime_timezone
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API.order_amendments import amendment_state
from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.course_summary import summarize_course_payroll
from Coach.models import Coach, CoachCourseLevel, CoachPayRule, CoachResort
from Coach.payroll import calculate_payroll_statement
from Control.models import TenantStaffMembership, UserProfile
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate, CourseType
from Resorts.models import Campus, Resorts
from booking.assessment import COACH_DRAFT_KEY
from booking.completion_test_fixtures import seed_completion_evidence
from booking.course_timing import TOKYO
from booking.insurance_cutoff import insurance_course_dates
from booking.loyalty import DEFAULT_RULES, start_order_loyalty, sync_order_loyalty
from booking.models import (
    Booking, CourseAlbumAsset, CourseEvaluation, CourseMedia, MemberDetail, NotificationDelivery, NotificationTemplate,
    Payment, Reservation, ReservationGroup,
)
from booking.order_scheduler import _assign_new
from booking.schedule_publication import TAIPEI, movable_assignments, with_course_history
from booking.scheduler import assign_coachs


class CoachEvaluationTests(TestCase):
    url = '/api/admin/snowland/coach/evaluations/'

    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.campus = Campus.objects.create(client=self.tenant, name='道東', code='east')
        self.member = User.objects.create_user('evaluation-member')
        self.coach_user = User.objects.create_user('evaluation-coach')
        profile, _ = UserProfile.objects.get_or_create(user=self.coach_user)
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        self.coach_user.refresh_from_db()
        self.coach = Coach.objects.create(client=self.tenant, user=self.coach_user, name='QA Coach')
        self.coach.campuses.add(self.campus)
        self.other = Coach.objects.create(client=self.tenant, name='Other Coach')
        self.own = self.evaluation(self.coach)
        self.foreign = self.evaluation(self.other)
        self.api = APIClient()
        self.api.force_authenticate(self.coach_user)

    def evaluation(self, coach, status='completed'):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.member)
        reservation = Reservation.objects.create(group=group, preferred_coach=coach, status=status)
        booking = Booking.objects.create(reservation=reservation, date=timezone.localdate()-timedelta(days=1), start_time='09:00', end_time='12:00')
        member = MemberDetail.objects.create(reservation=reservation, user=self.member, insurance_data={'full_name': 'QA Student'})
        return CourseEvaluation.objects.create(booking=booking, member=member, coach=coach)

    def test_coach_lists_and_edits_only_own_completed_course_and_member_sees_notes(self):
        pending = self.evaluation(self.coach, 'auto_assigned')
        self.own.member.insurance_data.update(nickname='  QA Nick  ', address='Private address')
        self.own.member.save(update_fields=['insurance_data'])
        response = self.api.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['data']['list']
        self.assertEqual([row['id'] for row in rows], [self.own.id])
        self.assertEqual(rows[0]['booking'], self.own.booking_id)
        self.assertEqual(rows[0]['member_name'], 'QA Student')
        self.assertEqual(rows[0]['member_nickname'], 'QA Nick')
        self.assertNotIn('insurance_data', rows[0])
        updated = self.api.patch(f'{self.url}{self.own.id}/', {'coach_notes': '已能安全煞車', 'learning_progress': {'turn': '進步'}, 'completed_at': timezone.now().isoformat()}, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(self.api.patch(f'{self.url}{self.foreign.id}/', {'coach_notes': '不可修改'}, format='json').status_code, 404)
        self.assertEqual(self.api.get(f'{self.url}{pending.id}/').status_code, 404)
        member_api = APIClient()
        member_api.force_authenticate(self.member)
        rows = member_api.get('/booking/snowland/api/member-center/').data['learning_records']
        self.assertEqual(next(row for row in rows if row['id'] == self.own.id)['coach_notes'], '已能安全煞車')

    def test_no_reassignment_no_member_rating_write_no_create_or_delete(self):
        for field, value in [('booking', self.foreign.booking_id), ('member', self.foreign.member_id), ('coach', self.other.id), ('self_assessment', {'satisfaction_rating': 5})]:
            with self.subTest(field=field):
                response = self.api.patch(f'{self.url}{self.own.id}/', {field: value}, format='json')
                self.assertEqual(response.status_code, 400, response.data)
        self.own.refresh_from_db()
        self.assertEqual(self.own.coach_id, self.coach.id)
        self.assertFalse(self.own.self_assessment)
        self.assertEqual(self.api.delete(f'{self.url}{self.own.id}/').status_code, 405)
        self.assertEqual(self.api.post(self.url, {}, format='json').status_code, 405)

    def test_other_tenant_non_coach_and_admin_modules_are_denied(self):
        Client.objects.create(name='Other', internal_code='other')
        self.assertEqual(self.api.get('/api/admin/other/coach/evaluations/').status_code, 403)
        self.assertEqual(self.api.get('/api/admin/snowland/evaluations/').status_code, 403)
        self.assertEqual(self.api.get('/api/admin/snowland/insurance-records/').status_code, 403)
        self.api.force_authenticate(self.member)
        self.assertEqual(self.api.get(self.url).status_code, 403)

    def test_coach_media_is_private_and_invalid_media_does_not_save_notes(self):
        url = f'{self.url}{self.own.id}/'
        for media in [{'media_type': 'photo', 'url': 'javascript:alert(1)'}, {'media_type': 'photo', 'url': 'https://example.test/photo.jpg', 'is_public': True}]:
            response = self.api.patch(url, {'coach_notes': '不應保存', 'new_media': media}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
        self.own.refresh_from_db()
        self.assertEqual(self.own.coach_notes, '')
        self.assertFalse(self.own.media.exists())
        saved = self.api.patch(url, {'coach_notes': '會員可看', 'new_media': {'media_type': 'photo', 'url': 'https://example.test/photo.jpg', 'is_public': False}}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertFalse(self.own.media.get().is_public)

    def test_member_feedback_is_visible_to_own_coach_but_cannot_be_changed_by_coach(self):
        member_api = APIClient()
        member_api.force_authenticate(self.member)
        saved = member_api.post('/booking/snowland/api/member-center/', {
            'action': 'submit_satisfaction', 'evaluation_id': self.own.id,
            'rating': 4, 'feedback': '教練說明清楚，希望增加練習時間',
        }, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        row = self.api.get(self.url).data['data']['list'][0]
        self.assertEqual(row['self_assessment']['satisfaction_rating'], 4)
        self.assertEqual(row['self_assessment']['satisfaction_feedback'], '教練說明清楚，希望增加練習時間')
        denied = self.api.patch(f'{self.url}{self.own.id}/', {'self_assessment': {}}, format='json')
        self.assertEqual(denied.status_code, 400, denied.data)
        self.own.refresh_from_db()
        self.assertEqual(self.own.self_assessment['satisfaction_rating'], 4)


class CoachCourseCompletionTests(TestCase):
    evaluations_url = '/api/admin/snowland/coach/evaluations/'
    completion_url = evaluations_url + 'course-completion/'

    @classmethod
    def setUpTestData(cls):
        cls.school = Client.objects.create(name='QA School', internal_code='snowland')
        cls.coach_user = User.objects.create_user('completion-coach')
        cls.coach = Coach.objects.create(client=cls.school, user=cls.coach_user, name='QA Coach')
        TenantStaffMembership.objects.create(client=cls.school, user=cls.coach_user, is_coach=True, role='coach')
        cls.admin_user = User.objects.create_user('completion-admin')
        TenantStaffMembership.objects.create(client=cls.school, user=cls.admin_user, role='hq_admin', is_manager=True)
        cls.learner = User.objects.create_user('completion-learner')

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.coach_user)
        self.admin = APIClient()
        self.admin.force_authenticate(self.admin_user)

    def course(self, *, coach=None, tenant=None, status='manually_assigned', paid=True):
        group = ReservationGroup.objects.create(client=tenant or self.school, user=self.learner)
        reservation = Reservation.objects.create(group=group, preferred_coach=coach or self.coach, status=status)
        booking = Booking.objects.create(
            reservation=reservation, date=timezone.localdate() - timedelta(days=1),
            start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        member = MemberDetail.objects.create(reservation=reservation, user=self.learner)
        if paid:
            Payment.objects.create(reservation_group=group, user=self.learner, status='paid', payment_method='bank_transfer')
        return reservation, booking, member

    def confirm(self, reservation, *, admin=False):
        payload = {'reservation_id': reservation.pk}
        if admin:
            return self.admin.post(f'/api/admin/snowland/orders/{reservation.group_id}/complete-course/', payload, format='json')
        return self.api.patch(self.completion_url, payload, format='json')

    def rows(self, api=None, **params):
        response = (api or self.api).get(self.completion_url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['list']

    def lesson_url(self, booking, member):
        return f'{self.evaluations_url}lesson-assessment/{booking.pk}/{member.pk}/'

    def test_ended_lesson_photo_status_only_counts_its_own_private_upload(self):
        reservation, lesson, member = self.course()
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA Booking')
        ModuleSetting.objects.create(client=self.school, module=module, settings={
            'lesson_completion_first_lesson_date': lesson.date.isoformat(),
        })
        sibling = Booking.objects.create(reservation=reservation, date=lesson.date, start_time=time(13),
            end_time=time(15), is_scheduled=True)
        future = Booking.objects.create(reservation=reservation, date=timezone.localdate() + timedelta(days=1),
            start_time=time(9), end_time=time(11), is_scheduled=True)
        evaluation = CourseEvaluation.objects.create(booking=lesson, member=member, coach=self.coach)
        CourseAlbumAsset.objects.create(booking=sibling, media_type='photo', file='course-albums/qa-sibling.webp')
        CourseAlbumAsset.objects.create(booking=lesson, media_type='video', file='course-albums/qa-video.mp4')
        CourseMedia.objects.create(evaluation=evaluation, media_type='photo', url='https://example.test/qa-photo.jpg')
        media = CourseMedia.objects.create(evaluation=evaluation, media_type='photo', is_public=True,
            file='course-records/qa-public-photo.webp')

        def get_sessions():
            course, = self.rows()
            return {session['id']: session for session in course['sessions']}

        sessions = get_sessions()
        self.assertIs(sessions[lesson.pk]['has_private_photo'], False)
        self.assertIs(sessions[sibling.pk]['has_private_photo'], True)
        self.assertNotIn('has_private_photo', sessions[future.pk])

        media.is_public = False
        media.save(update_fields=['is_public'])
        self.assertIs(get_sessions()[lesson.pk]['has_private_photo'], True)

        reservation.status = 'cancelled'
        reservation.save(update_fields=['status'])
        course, = self.rows(booking=lesson.pk)
        self.assertNotIn('has_private_photo', course['sessions'][0])

    def display_name_url(self, member, *, admin=False):
        prefix = '/api/admin/snowland/evaluations/' if admin else self.evaluations_url
        return f'{prefix}display-name/{member.pk}/'

    def test_evaluation_display_name_updates_only_the_reservation_member_and_audits_changes(self):
        reservation, booking, member = self.course(status='completed')
        member.insurance_data = {'full_name': 'QA Legal Name', 'nickname': 'QA Legacy Nickname'}
        member.save(update_fields=['insurance_data'])
        evaluation = CourseEvaluation.objects.create(booking=booking, member=member, coach=self.coach)
        _, other_booking, other_member = self.course(status='completed')
        other = CourseEvaluation.objects.create(booking=other_booking, member=other_member, coach=self.coach)
        admin_list = '/api/admin/snowland/evaluations/'
        state = amendment_state(reservation.group)

        url = self.display_name_url(member)
        before = timezone.now()
        response = self.api.patch(url, {'evaluation_display_name': '  QA Snow Name  '}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['evaluation_display_name'], 'QA Snow Name')
        for client, list_url in ((self.api, self.evaluations_url), (self.admin, admin_list)):
            rows = client.get(list_url).data['data']['list']
            names = {row['id']: row['member_name'] for row in rows}
            self.assertEqual(names[evaluation.pk], 'QA Snow Name')
            self.assertEqual(names[other.pk], other_member.display_name)
        search = self.admin.get(admin_list, {'search': 'QA Snow Name'})
        self.assertEqual([row['id'] for row in search.data['data']['list']], [evaluation.pk])
        member.refresh_from_db()
        self.assertEqual(member.display_name, 'QA Legal Name')
        self.assertEqual(member.insurance_data, {'full_name': 'QA Legal Name', 'nickname': 'QA Legacy Nickname'})
        self.assertEqual(amendment_state(reservation.group), state)
        self.assertEqual(self.api.patch(url, {'evaluation_display_name': 'QA Snow Name'}, format='json').status_code, 200)

        response = self.admin.patch(self.display_name_url(member, admin=True), {'evaluation_display_name': ''}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['data']['evaluation_display_name'])
        row = self.api.get(f'{self.evaluations_url}{evaluation.pk}/').data
        self.assertEqual((row['member_name'], row['member_nickname']), ('QA Legal Name', 'QA Legacy Nickname'))
        audit = list(LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(MemberDetail), object_id=str(member.pk),
        ).order_by('pk'))
        self.assertEqual([entry.user_id for entry in audit], [self.coach_user.pk, self.admin_user.pk])
        self.assertTrue(all(entry.action_flag == CHANGE and before <= entry.action_time <= timezone.now() for entry in audit))
        self.assertEqual([json.loads(entry.change_message) for entry in audit], [
            {'field': 'evaluation_display_name', 'old': None, 'new': 'QA Snow Name'},
            {'field': 'evaluation_display_name', 'old': 'QA Snow Name', 'new': None},
        ])

    def test_evaluation_display_name_permissions_scope_and_live_slot(self):
        reservation, _, member = self.course(status='completed')
        other_coach_user = User.objects.create_user('display-name-other-coach')
        other_coach = Coach.objects.create(client=self.school, user=other_coach_user)
        TenantStaffMembership.objects.create(client=self.school, user=other_coach_user, is_coach=True, role='coach')
        outsider = APIClient()
        outsider.force_authenticate(other_coach_user)
        url = self.display_name_url(member)
        data = {'evaluation_display_name': 'QA Name'}
        self.assertEqual(outsider.patch(url, data, format='json').status_code, 403)
        outsider.force_authenticate(self.learner)
        self.assertEqual(outsider.patch(url, data, format='json').status_code, 403)
        self.assertEqual(outsider.patch(self.display_name_url(member, admin=True), data, format='json').status_code, 403)

        assistant = User.objects.create_user('display-name-assistant')
        TenantStaffMembership.objects.create(client=self.school, user=assistant, is_manager=True, role='assistant')
        outsider.force_authenticate(assistant)
        self.assertEqual(outsider.patch(self.display_name_url(member, admin=True), data, format='json').status_code, 403)
        foreign_school = Client.objects.create(name='QA Outside School', internal_code='outside-display-name')
        _, _, foreign_member = self.course(tenant=foreign_school, status='completed')
        self.assertEqual(self.api.patch(self.display_name_url(foreign_member), data, format='json').status_code, 404)
        self.assertEqual(self.admin.patch(self.display_name_url(foreign_member, admin=True), data, format='json').status_code, 404)

        reservation.preferred_coach = other_coach
        reservation.save(update_fields=['preferred_coach'])
        self.assertEqual(self.api.patch(url, data, format='json').status_code, 403)
        outsider.force_authenticate(other_coach_user)
        self.assertEqual(outsider.patch(url, data, format='json').status_code, 200)
        member.is_active = False
        member.save(update_fields=['is_active'])
        self.assertEqual(outsider.patch(url, data, format='json').status_code, 404)
        self.assertEqual(self.admin.patch(self.display_name_url(member, admin=True), data, format='json').status_code, 404)

    def test_evaluation_display_name_validates_and_works_before_an_evaluation_exists(self):
        _, booking, member = self.course()
        url = self.display_name_url(member)
        for data in ({}, {'evaluation_display_name': 42}, {'evaluation_display_name': '雪' * 61}):
            with self.subTest(data=data):
                self.assertEqual(self.api.patch(url, data, format='json').status_code, 400)
        self.assertFalse(LogEntry.objects.exists())
        maximum = '雪' * 60
        response = self.api.patch(url, {'evaluation_display_name': f'  {maximum}  '}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(CourseEvaluation.objects.filter(booking=booking, member=member).exists())
        self.assertEqual(self.rows()[0]['evaluations'][0]['member_name'], maximum)
        response = self.api.patch(url, {'evaluation_display_name': None}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.rows()[0]['evaluations'][0]['member_name'], member.display_name)

    def test_coach_and_admin_confirm_with_the_same_effects_and_keep_the_first_actor(self):
        for coach_confirms in (True, False):
            with self.subTest(coach_confirms=coach_confirms):
                reservation, booking, member = self.course()
                group = reservation.group
                order = start_order_loyalty(group, 0, {**DEFAULT_RULES, 'enabled': True})
                sync_order_loyalty(group, confirmed_base=1000)
                prior = timezone.now()
                seed_completion_evidence(reservation)
                response = self.confirm(reservation, admin=not coach_confirms)
                self.assertEqual(response.status_code, 200, response.data)
                reservation.refresh_from_db()
                self.assertEqual(reservation.status, 'completed')
                self.assertEqual(CourseEvaluation.objects.get(booking=booking, member=member).coach_id, self.coach.pk)
                payroll = summarize_course_payroll(reservation.bookings.live(), coach=self.coach)
                self.assertEqual(payroll['actual']['total_hours'], 2)
                order.refresh_from_db()
                self.assertEqual((order.points_earned, order.rewards_earned), (1000, 40))
                revision = group.revisions.get()
                self.assertEqual(revision.created_by, self.coach_user if coach_confirms else self.admin_user)
                self.assertTrue(prior <= revision.created_at <= timezone.now())
                self.assertEqual(revision.snapshot['completed_reservation_id'], reservation.pk)
                self.assertEqual(revision.snapshot['reservations'][0]['status'], 'completed')
                self.assertEqual(revision.reason, '教練確認課程完成' if coach_confirms else '後台確認課程完成')
                retry = self.confirm(reservation, admin=coach_confirms)
                self.assertEqual((retry.status_code, retry.data['msg']), (200, '此課程已確認完成'))
                self.assertEqual(group.revisions.count(), 1)
                self.assertEqual(order.entries.count(), 1)
                self.assertEqual(self.rows(booking=booking.pk)[0]['completed'], True)

    def test_other_coach_and_tenant_are_excluded_and_non_coaches_are_denied(self):
        other_school = Client.objects.create(name='Other QA', internal_code='other')
        foreign_coach = Coach.objects.create(client=self.school, name='Other Coach')
        own, _, _ = self.course()
        other, booking, member = self.course(coach=foreign_coach)
        foreign, foreign_booking, foreign_member = self.course(tenant=other_school)
        self.assertEqual([row['reservation_id'] for row in self.rows()], [own.pk])
        for reservation, lesson, learner in ((other, booking, member), (foreign, foreign_booking, foreign_member)):
            with self.subTest(reservation=reservation.pk):
                self.assertEqual(self.confirm(reservation).status_code, 404)
                self.assertEqual(self.rows(booking=lesson.pk), [])
                self.assertEqual(self.api.patch(self.lesson_url(lesson, learner), {'coach_notes': 'QA'}, format='json').status_code, 404)
                reservation.refresh_from_db()
                self.assertEqual(reservation.status, 'manually_assigned')
                self.assertFalse(reservation.group.revisions.exists())
        self.assertEqual(self.api.patch(self.completion_url.replace('snowland', 'other'), {'reservation_id': foreign.pk}).status_code, 403)
        self.assertEqual(self.api.post(f'/api/admin/snowland/orders/{own.group_id}/complete-course/', {'reservation_id': own.pk}).status_code, 403)
        self.api.force_authenticate(self.learner)
        self.assertEqual(self.confirm(own).status_code, 403)

    def test_time_boundary_uses_tokyo_and_requires_every_live_lesson_to_end(self):
        reservation, booking, member = self.course()
        today = timezone.localdate()
        latest = Booking.objects.create(
            reservation=reservation, date=today, start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        for now, status in ((time(10, 59, 59), 400), (time(11), 200)):
            with self.subTest(now=now), patch('booking.operations.timezone.now', return_value=datetime.combine(today, now, tzinfo=TOKYO)):
                if status == 400:
                    waiting = '還有課程尚未結束，不能標記完課'
                    course = self.rows()[0]
                    self.assertEqual(course['blocked_reason'], waiting)
                    self.assertEqual([row['booking'] for row in course['evaluations']], [booking.pk, latest.pk])
                    response = self.api.patch(self.lesson_url(booking, member), {'coach_notes': 'QA'}, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertIsNone(response.data['completed_at'])
                    submitted = self.api.patch(self.lesson_url(booking, member), {
                        'coach_notes': '不可覆蓋草稿', 'completed_at': timezone.now().isoformat(),
                    }, format='json')
                    self.assertEqual((submitted.status_code, submitted.data['msg']), (400, waiting))
                    self.assertEqual(CourseEvaluation.objects.get(booking=booking, member=member).coach_notes, 'QA')
                    rejected = self.confirm(reservation, admin=True)
                    self.assertEqual((rejected.status_code, rejected.data['msg']), (400, waiting))
                    self.assertFalse(reservation.group.revisions.exists())
                else:
                    seed_completion_evidence(reservation)
                response = self.confirm(reservation)
                self.assertEqual(response.status_code, status, response.data)
                if status == 400:
                    self.assertEqual(response.data['msg'], waiting)
        self.assertEqual(set(CourseEvaluation.objects.filter(member=member).values_list('booking_id', flat=True)), {booking.pk, latest.pk})

    def test_completion_and_drafts_follow_lesson_location_at_utc_boundaries(self):
        canada = Resorts.objects.create(client=self.school, name='canmore', display_name='QA Alberta venue')
        japan = Resorts.objects.create(client=self.school, name='tomamu', display_name='QA Tomamu')
        campus = Campus.objects.create(client=self.school, name='QA BC Campus', code='qa-bc')
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA Booking')
        ModuleSetting.objects.create(client=self.school, module=module, settings={
            'lesson_completion_first_lesson_date': '2000-01-01',
            'course_timezones': {
                'resorts': {str(canada.pk): 'America/Edmonton'},
                'campuses': {str(campus.pk): 'America/Vancouver'},
            },
        })

        for resort, day, start, end, utc_start, utc_end in (
            (japan, date(2030, 1, 15), time(14), time(15),
             '2030-01-15T05:00:00+00:00', '2030-01-15T06:00:00+00:00'),
            (japan, date(2030, 1, 16), time(0), time(0, 30),
             '2030-01-15T15:00:00+00:00', '2030-01-15T15:30:00+00:00'),
            (canada, date(2024, 7, 15), time(14), time(15),
             '2024-07-15T20:00:00+00:00', '2024-07-15T21:00:00+00:00'),
            (canada, date(2024, 1, 15), time(14), time(15),
             '2024-01-15T21:00:00+00:00', '2024-01-15T22:00:00+00:00'),
        ):
            with self.subTest(resort=resort.name, day=day):
                reservation, booking, member = self.course()
                reservation.resort = resort
                reservation.save(update_fields=['resort'])
                if resort == canada:
                    ReservationGroup.objects.filter(pk=reservation.group_id).update(campus=campus)
                booking.date, booking.start_time, booking.end_time = day, start, end
                booking.save(update_fields=['date', 'start_time', 'end_time'])
                starts_at = datetime.fromisoformat(utc_start)
                ends_at = datetime.fromisoformat(utc_end)
                for minutes in (-1, 1):
                    with patch('booking.operations.timezone.now', return_value=starts_at + timedelta(minutes=minutes)):
                        course = self.rows(booking=booking.pk)[0]
                        self.assertEqual(course['sessions'][0]['can_save_draft'], minutes > 0)
                        response = self.api.patch(self.lesson_url(booking, member), {'coach_notes': 'QA'}, format='json')
                        self.assertEqual(response.status_code, 200 if minutes > 0 else 400, response.data)
                with patch('booking.operations.timezone.now', return_value=ends_at - timedelta(minutes=1)):
                    course = self.rows(booking=booking.pk)[0]
                    self.assertIn('尚未結束', course['blocked_reason'])
                    self.assertNotIn('completion_missing', course['sessions'][0])
                    self.assertEqual(self.confirm(reservation, admin=True).status_code, 400)
                    self.assertEqual(self.confirm(reservation).status_code, 400)
                    detail = self.admin.get(f'/api/admin/snowland/orders/{reservation.group_id}/')
                    self.assertEqual(detail.status_code, 200, detail.data)
                    value = detail.data['data']['reservations'][0]['completion_available_at']
                    self.assertEqual(datetime.fromisoformat(value.replace('Z', '+00:00')), ends_at)
                with patch('booking.operations.timezone.now', return_value=ends_at + timedelta(minutes=1)):
                    course = self.rows(booking=booking.pk)[0]
                    self.assertEqual(course['blocked_reason'], '')
                    self.assertIn('本堂私有照片', course['sessions'][0]['completion_missing'])
                    seed_completion_evidence(reservation)
                    response = self.confirm(reservation, admin=resort == japan)
                    self.assertEqual(response.status_code, 200, response.data)
                    member_api = APIClient()
                    member_api.force_authenticate(self.learner)
                    evaluation = CourseEvaluation.objects.get(booking=booking, member=member)
                    feedback = member_api.post('/booking/snowland/api/member-center/', {
                        'action': 'submit_satisfaction', 'evaluation_id': evaluation.pk, 'rating': 5,
                    }, format='json')
                    self.assertEqual(feedback.status_code, 200, feedback.data)

    def test_cancelled_pending_unpaid_and_unscheduled_lessons_explain_the_block(self):
        for status, paid, scheduled, message in (
            ('cancelled', True, True, '已取消'),
            ('pending_coach_confirmation', True, True, '完成排課與教練確認'),
            ('manually_assigned', False, True, '付款尚未確認'),
            ('manually_assigned', True, False, '排定教練及所有課程時段'),
        ):
            with self.subTest(status=status, paid=paid, scheduled=scheduled):
                reservation, booking, member = self.course(status=status, paid=paid)
                Booking.objects.filter(pk=booking.pk).update(is_scheduled=scheduled)
                self.assertIn(message, self.rows(booking=booking.pk)[0]['blocked_reason'])
                response = self.confirm(reservation)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(message, response.data['msg'])
                denied = self.api.patch(self.lesson_url(booking, member), {'coach_notes': '不可存草稿'}, format='json')
                self.assertEqual(denied.status_code, 400)
                self.assertFalse(self.rows(booking=booking.pk)[0]['sessions'][0]['can_save_draft'])
                self.assertFalse(reservation.group.revisions.exists())
                self.assertFalse(CourseEvaluation.objects.filter(member=member).exists())

    def test_draft_unlocks_at_the_target_lesson_start_in_tokyo(self):
        reservation, booking, member = self.course()
        second_member = MemberDetail.objects.create(reservation=reservation)
        future = Booking.objects.create(
            reservation=reservation, date=booking.date, start_time=time(13), end_time=time(15), is_scheduled=True,
        )
        start = datetime.combine(booking.date, booking.start_time, tzinfo=TOKYO).astimezone(datetime_timezone.utc)
        url = self.lesson_url(booking, member)
        with timezone.override(datetime_timezone.utc), patch('booking.operations.timezone.now', return_value=start - timedelta(seconds=1)):
            course = self.rows(booking=booking.pk)[0]
            self.assertFalse(course['sessions'][0]['can_save_draft'])
            self.assertEqual(course['evaluations'], [])
            for data in ({'coach_notes': 'QA'}, {'completed_at': start.isoformat()}):
                denied = self.api.patch(url, data, format='json')
                self.assertEqual(denied.status_code, 400)
                self.assertEqual(denied.data['msg'], '課程尚未開始，還不能填寫評量')
            self.assertFalse(CourseEvaluation.objects.filter(booking=booking).exists())
        with timezone.override(datetime_timezone.utc), patch('booking.operations.timezone.now', return_value=start):
            course = self.rows(booking=booking.pk)[0]
            self.assertEqual([session['can_save_draft'] for session in course['sessions']], [True, False])
            self.assertEqual({(row['booking'], row['member']) for row in course['evaluations']},
                             {(booking.pk, member.pk), (booking.pk, second_member.pk)})
            self.assertEqual(self.api.patch(self.lesson_url(future, member), {'coach_notes': 'QA'}, format='json').status_code, 400)
            for target, notes in ((member, '第一份草稿'), (second_member, '第二份草稿')):
                saved = self.api.patch(self.lesson_url(booking, target), {'coach_notes': notes}, format='json')
                self.assertEqual(saved.status_code, 200, saved.data)
                self.assertIsNone(saved.data['completed_at'])
            attached = self.api.patch(url, {'coach_notes': '不可覆蓋', 'new_media': {
                'media_type': 'photo', 'url': 'https://example.test/lesson.jpg',
            }}, format='json')
            self.assertEqual((attached.status_code, attached.data['msg']), (400, '評量草稿不能加入課程附件'))
            for field, value in {
                'booking': future.pk, 'member': second_member.pk, 'coach': self.coach.pk, 'self_assessment': {},
            }.items():
                with self.subTest(field=field):
                    self.assertEqual(self.api.patch(url, {field: value}, format='json').status_code, 400)
        self.assertEqual(dict(CourseEvaluation.objects.filter(booking=booking).values_list('member_id', 'coach_notes')),
                         {member.pk: '第一份草稿', second_member.pk: '第二份草稿'})
        self.assertFalse(CourseMedia.objects.filter(evaluation__booking=booking).exists())

    def test_member_and_guardian_only_see_draft_content_after_submission_and_course_completion(self):
        reservation, booking, member = self.course()
        guardian = User.objects.create_user('completion-guardian')
        member.guardian = guardian
        member.save(update_fields=['guardian'])
        revision = self.api.get(self.evaluations_url + 'rubric/').data['data']['revision']
        start = datetime.combine(booking.date, booking.start_time, tzinfo=TOKYO)
        url = self.lesson_url(booking, member)
        with patch('booking.operations.timezone.now', return_value=start):
            saved = self.api.patch(url, {
                'coach_notes': '私人草稿',
                'coach_assessment': {'control': '穩定'},
                'learning_progress': {'turn': '已開始'},
                'trail_names': ['練習道'],
                'skill_review': {'revision': revision, 'entries': {'snowboard': {'scores': {'heel-leaf': 2}, 'next_steps': []}}},
            }, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['coach_assessment'], {'control': '穩定'})
        evaluation = CourseEvaluation.objects.get(pk=saved.data['id'])
        _, legacy_booking, legacy_member = self.course(status='completed')
        legacy = CourseEvaluation.objects.create(
            booking=legacy_booking, member=legacy_member, coach=self.coach, coach_notes='舊評語', trail_names=['舊雪道'],
            coach_assessment={'turn': '舊評量'}, learning_progress={'brake': '舊進度'},
        )
        clients = [APIClient(), APIClient()]
        for client, viewer in zip(clients, (self.learner, guardian)):
            client.force_authenticate(viewer)
        member_url = '/booking/snowland/api/member-center/'

        def learning_record(client, record_id):
            records = client.get(member_url).data['learning_records']
            return next((row for row in records if row['id'] == record_id), None)

        for client in clients:
            self.assertIsNone(learning_record(client, evaluation.pk))
        # An already completed legacy order may still have an unsubmitted assessment.
        Reservation.objects.filter(pk=reservation.pk).update(status='completed')
        CourseMedia.objects.create(evaluation=evaluation, media_type='photo', url='https://example.test/existing.jpg')
        feedback = clients[1].post(member_url, {
            'action': 'submit_satisfaction', 'evaluation_id': evaluation.pk, 'rating': 4,
        }, format='json')
        self.assertEqual(feedback.status_code, 200, feedback.data)
        legacy_record = learning_record(clients[0], legacy.pk)
        self.assertEqual(legacy_record['coach_notes'], '舊評語')
        self.assertEqual(legacy_record['trail_names'], ['舊雪道'])
        self.assertEqual(legacy_record['coach_assessment'], {'turn': '舊評量'})
        self.assertEqual(legacy_record['learning_progress'], {'brake': '舊進度'})
        for client in clients:
            row = learning_record(client, evaluation.pk)
            self.assertEqual(row['coach_notes'], '')
            self.assertEqual(row['coach_assessment'], {})
            self.assertEqual(row['learning_progress'], {})
            self.assertEqual(row['trail_names'], [])
            self.assertEqual(row['technical_assessment'], [])
            self.assertIsNone(row['completed_at'])
            self.assertEqual(row['self_assessment']['satisfaction_rating'], 4)
            self.assertEqual(len(row['media']), 1)

        submitted = self.api.patch(f'{self.evaluations_url}{evaluation.pk}/', {
            'completed_at': timezone.now().isoformat(),
        }, format='json')
        self.assertEqual(submitted.status_code, 200, submitted.data)
        evaluation.refresh_from_db()
        self.assertNotIn(COACH_DRAFT_KEY, evaluation.coach_assessment)
        for client in clients:
            row = learning_record(client, evaluation.pk)
            for field in ('coach_notes', 'coach_assessment', 'learning_progress', 'trail_names'):
                self.assertEqual(row[field], saved.data[field])
            self.assertEqual(row['technical_assessment'][0]['level'], 1)

    def test_stale_draft_cannot_overwrite_a_submitted_assessment(self):
        reservation, booking, member = self.course()
        stale_tab = APIClient()
        stale_tab.force_authenticate(self.coach_user)
        self.assertIsNone(self.rows(api=stale_tab, booking=booking.pk)[0]['evaluations'][0]['completed_at'])
        submitted = self.submit_assessment(booking, member)
        url = self.lesson_url(booking, member)
        stale = {'coach_notes': '私人草稿', 'trail_names': ['草稿雪道']}
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                if confirmed:
                    seed_completion_evidence(reservation, assessments=False)
                    self.assertEqual(self.confirm(reservation).status_code, 200)
                denied = stale_tab.patch(url, stale, format='json')
                self.assertEqual(denied.status_code, 400, denied.data)
                self.assertEqual(denied.data['code'], 'evaluation_already_submitted')
        member_api = APIClient()
        member_api.force_authenticate(self.learner)
        member_url = '/booking/snowland/api/member-center/'
        row = member_api.get(member_url).data['learning_records'][0]
        self.assertEqual((row['coach_notes'], row['trail_names']), (submitted['coach_notes'], []))
        corrected = self.api.patch(url, {
            'coach_notes': '教練正式修正', 'completed_at': submitted['completed_at'],
        }, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        row = member_api.get(member_url).data['learning_records'][0]
        self.assertEqual(row['coach_notes'], '教練正式修正')

    def test_draft_marks_prefilled_and_legacy_rows_and_admin_edits_preserve_it(self):
        reservation, booking, member = self.course()
        legacy_member = MemberDetail.objects.create(reservation=reservation, user=self.learner)
        legacy = CourseEvaluation.objects.create(
            booking=booking, member=legacy_member, coach=self.coach,
            coach_assessment={'legacy': '內容'}, coach_notes='舊評語',
        )
        Reservation.objects.filter(pk=reservation.pk).update(status='completed')
        prefilled = CourseEvaluation.objects.create(booking=booking, member=member, coach=self.coach)
        member_api = APIClient()
        member_api.force_authenticate(self.learner)
        member_url = '/booking/snowland/api/member-center/'
        admin_prefix = '/api/admin/snowland/evaluations/'
        rejected = self.admin.patch(f'{admin_prefix}{legacy.pk}/', {
            'coach_assessment': {COACH_DRAFT_KEY: True},
        }, format='json')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn('coach_assessment', rejected.data)
        for evaluation in (prefilled, legacy):
            with self.subTest(evaluation=evaluation.pk):
                saved = self.api.patch(self.lesson_url(booking, evaluation.member), {
                    'coach_notes': '私人草稿',
                }, format='json')
                self.assertEqual(saved.status_code, 200, saved.data)
                self.assertEqual(saved.data['id'], evaluation.pk)
                self.assertTrue(saved.data['is_coach_draft'])
                evaluation.refresh_from_db()
                self.assertIs(evaluation.coach_assessment.get(COACH_DRAFT_KEY), True)
                admin_url = f'{admin_prefix}{evaluation.pk}/'
                denied = self.admin.patch(admin_url, {
                    'coach_assessment': {COACH_DRAFT_KEY: False},
                }, format='json')
                self.assertEqual(denied.status_code, 400, denied.data)
                edited = self.admin.patch(admin_url, {
                    'coach_assessment': {'turn': '已評估'}, 'coach_notes': '仍為私人草稿',
                }, format='json')
                self.assertEqual(edited.status_code, 200, edited.data)
                self.assertEqual(edited.data['coach_assessment'], {'turn': '已評估'})
                evaluation.refresh_from_db()
                self.assertIs(evaluation.coach_assessment.get(COACH_DRAFT_KEY), True)
                records = member_api.get(member_url).data['learning_records']
                row = next(record for record in records if record['id'] == evaluation.pk)
                self.assertEqual((row['coach_notes'], row['coach_assessment']), ('', {}))

    def test_early_admin_completion_does_not_unlock_coach_submission_or_correction(self):
        reservation, booking, member = self.course()
        last_lesson = Booking.objects.create(
            reservation=reservation, date=booking.date, start_time=time(13), end_time=time(15), is_scheduled=True,
        )
        start = datetime.combine(booking.date, booking.start_time, tzinfo=TOKYO)
        end = datetime.combine(last_lesson.date, last_lesson.end_time, tzinfo=TOKYO)
        url = self.lesson_url(booking, member)
        media_only = {'new_media': {'media_type': 'photo', 'url': 'https://example.test/lesson.jpg'}}
        # Completed data can already exist before the scheduled end, e.g. from the admin API.
        Reservation.objects.filter(pk=reservation.pk).update(status='completed')
        evaluation = CourseEvaluation.objects.create(booking=booking, member=member, coach=self.coach)
        with patch('booking.operations.timezone.now', return_value=start - timedelta(seconds=1)):
            other_member = MemberDetail.objects.create(reservation=reservation)
            other_evaluation = CourseEvaluation.objects.create(booking=last_lesson, member=other_member, coach=self.coach)
            admin_updated = self.admin.patch(f'/api/admin/snowland/evaluations/{other_evaluation.pk}/', {
                'coach_notes': '後台評量', 'completed_at': start.isoformat(),
            }, format='json')
            self.assertEqual(admin_updated.status_code, 200, admin_updated.data)
            detail = f'{self.evaluations_url}{evaluation.pk}/'
            for target in (url, detail):
                denied = self.api.patch(target, {'coach_notes': '過早'}, format='json')
                self.assertEqual(denied.status_code, 400, denied.data)
                self.assertIn('尚未開始', str(denied.data))
        review = {'coach_notes': '已評估', 'completed_at': end.isoformat()}
        with patch('booking.operations.timezone.now', return_value=end - timedelta(seconds=1)):
            saved = self.api.patch(url, {'coach_notes': '私人草稿'}, format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            for target in (url, detail):
                for data in (review, media_only):
                    denied = self.api.patch(target, data, format='json')
                    self.assertEqual(denied.status_code, 400, denied.data)
                    self.assertIn('尚未結束', str(denied.data))
        with patch('booking.operations.timezone.now', return_value=end):
            attached = self.api.patch(url, media_only, format='json')
            self.assertEqual(attached.status_code, 200, attached.data)
            self.assertIsNone(attached.data['completed_at'])
            self.assertTrue(attached.data['is_coach_draft'])
            evaluation.refresh_from_db()
            self.assertEqual(evaluation.coach_notes, '私人草稿')
            self.assertEqual(evaluation.media.count(), 1)
            submitted = self.api.patch(url, review, format='json')
            self.assertEqual(submitted.status_code, 200, submitted.data)
            self.assertFalse(submitted.data['is_coach_draft'])
            corrected = self.api.patch(detail, {'coach_notes': '正式修正'}, format='json')
            self.assertEqual(corrected.status_code, 200, corrected.data)

    def test_empty_completed_at_is_rejected_and_does_not_create_a_draft(self):
        _, booking, member = self.course()
        response = self.api.patch(self.lesson_url(booking, member), {
            'completed_at': '', 'coach_notes': '不得保存',
        }, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('completed_at', response.data)
        self.assertFalse(CourseEvaluation.objects.filter(booking=booking, member=member).exists())

    def test_draft_endpoint_refuses_other_coaches_tenants_and_removed_learners(self):
        reservation, booking, member = self.course()
        another_user = User.objects.create_user('different-coach')
        Coach.objects.create(client=self.school, user=another_user, name='QA Other')
        TenantStaffMembership.objects.create(client=self.school, user=another_user, is_coach=True, role='coach')
        another_api = APIClient()
        another_api.force_authenticate(another_user)
        tenant = Client.objects.create(name='Other School', internal_code='other')
        foreign_coach = Coach.objects.create(client=tenant, user=self.coach_user, name='QA Foreign')
        TenantStaffMembership.objects.create(client=tenant, user=self.coach_user, is_coach=True, role='coach')
        _, foreign_booking, foreign_member = self.course(coach=foreign_coach, tenant=tenant)
        inactive = MemberDetail.objects.create(reservation=reservation, is_active=False)
        removed = MemberDetail.objects.create(reservation=reservation)
        removed.delete()
        for api, url in (
            (another_api, self.lesson_url(booking, member)),
            (self.api, self.lesson_url(foreign_booking, foreign_member)),
            (self.api, self.lesson_url(booking, inactive)),
            (self.api, self.lesson_url(booking, removed)),
        ):
            with self.subTest(url=url):
                response = api.patch(url, {'coach_notes': '不得保存'}, format='json')
                self.assertEqual(response.status_code, 404, getattr(response, 'data', None))
        self.assertFalse(CourseEvaluation.objects.exists())

    def test_draft_keeps_payroll_loyalty_insurance_and_reminder_eligibility_tied_to_course_completion(self):
        reservation, booking, member = self.course()
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA Booking')
        ModuleSetting.objects.create(client=self.school, module=module, settings={
            'lesson_completion_first_lesson_date': booking.date.isoformat(),
        })
        group = reservation.group
        campus = Campus.objects.create(client=self.school, name='QA Campus', code='qa')
        group.campus = campus
        group.save(update_fields=['campus'])
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', hourly_rate=1000, referral_percent=0)
        order = start_order_loyalty(group, 0, {**DEFAULT_RULES, 'enabled': True})
        sync_order_loyalty(group, confirmed_base=1000)
        template = NotificationTemplate.objects.create(
            client=self.school, event='evaluation_due', channel='in_app', name='評量提醒', body='請完成評量',
        )
        payroll_args = dict(coach=self.coach, campus=campus, period_start=booking.date, period_end=booking.date)
        start = datetime.combine(booking.date, booking.start_time, tzinfo=TOKYO)
        notes = '待送出的評語'
        with patch('booking.operations.timezone.now', return_value=start):
            saved = self.api.patch(self.lesson_url(booking, member), {'coach_notes': notes}, format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            self.assertEqual(calculate_payroll_statement(**payroll_args).course_pay, 0)
            self.assertEqual(summarize_course_payroll(reservation.bookings.live(), coach=self.coach)['actual']['total_hours'], 0)
            self.assertEqual(insurance_course_dates(reservation), [booking.date])
            sync_order_loyalty(group)
            order.refresh_from_db()
            self.assertEqual((order.points_earned, order.rewards_earned, order.entries.count()), (0, 0, 0))
            call_command('process_snowland_jobs', stdout=StringIO())
            self.assertFalse(NotificationDelivery.objects.filter(group=group).exists())
        self.assertEqual(self.confirm(reservation).status_code, 400)
        seed_completion_evidence(reservation, assessments=False)
        submitted_at = timezone.now()
        submitted = self.api.patch(self.lesson_url(booking, member), {'completed_at': submitted_at.isoformat()}, format='json')
        self.assertEqual(submitted.status_code, 200, submitted.data)
        response = self.confirm(reservation)
        self.assertEqual(response.status_code, 200, response.data)
        call_command('process_snowland_jobs', stdout=StringIO())
        evaluations = CourseEvaluation.objects.filter(booking=booking, member=member)
        self.assertEqual(list(evaluations.values_list('pk', 'coach_notes', 'completed_at')),
                         [(saved.data['id'], notes, submitted_at)])
        self.assertEqual(evaluations.filter(completed_at__isnull=False).count(), 1)
        self.assertEqual(NotificationDelivery.objects.filter(group=group, template=template).count(), 0)
        self.assertEqual(calculate_payroll_statement(**payroll_args).course_pay, 2000)
        reservation.refresh_from_db()
        self.assertEqual(summarize_course_payroll(reservation.bookings.live(), coach=self.coach)['actual']['total_hours'], 2)
        self.assertEqual(insurance_course_dates(reservation), [booking.date])
        order.refresh_from_db()
        self.assertEqual((order.points_earned, order.rewards_earned, order.entries.count()), (1000, 40, 1))

    def test_future_draft_is_not_scheduling_history_and_stays_with_the_lesson_if_split(self):
        reservation, booking, member = self.course(status='auto_assigned')
        first = Booking.objects.create(
            reservation=reservation, date=booking.date, start_time=time(7), end_time=time(8), is_scheduled=True,
        )
        start = datetime.combine(booking.date, booking.start_time, tzinfo=TOKYO)
        with patch('booking.operations.timezone.now', return_value=start):
            response = self.api.patch(self.lesson_url(booking, member), {'coach_notes': '拆組仍保留'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        reservations = Reservation.objects.filter(pk=reservation.pk)
        self.assertFalse(with_course_history(reservations).exists())
        future_day = timezone.localdate() + timedelta(days=30)
        Booking.objects.filter(pk__in=(first.pk, booking.pk)).update(date=future_day)
        reservation.assignment_unpublished_until = timezone.now() + timedelta(days=14)
        reservation.save(update_fields=['assignment_unpublished_until'])
        first.refresh_from_db()
        booking.refresh_from_db()
        self.assertTrue(movable_assignments().filter(pk=reservation.pk).exists())
        legacy = CourseEvaluation.objects.create(booking=first, member=member, coach=self.coach)
        self.assertTrue(with_course_history(reservations).exists())
        self.assertFalse(movable_assignments().filter(pk=reservation.pk).exists())
        legacy.delete()

        replacement = Coach.objects.create(client=self.school, name='QA Replacement')
        [split_id] = _assign_new(reservation, [(self.coach, [first]), (replacement, [booking])], timezone.now(), False)
        booking.refresh_from_db()
        draft = CourseEvaluation.objects.select_related('member').get(pk=response.data['id'])
        self.assertEqual(booking.reservation_id, split_id)
        self.assertEqual((draft.booking_id, draft.member.reservation_id, draft.member.user_id, draft.coach_id),
                         (booking.pk, split_id, member.user_id, replacement.pk))
        self.assertEqual((draft.coach_notes, draft.completed_at), ('拆組仍保留', None))
    def test_assessment_can_be_submitted_independently_and_survives_confirmation(self):
        reservation, booking, member = self.course()
        _, _, other_member = self.course()
        targets = self.rows(booking=booking.pk)[0]['evaluations']
        self.assertEqual([(row['id'], row['booking'], row['member']) for row in targets], [(None, booking.pk, member.pk)])
        self.assertFalse(CourseEvaluation.objects.filter(booking=booking).exists())
        revision = self.api.get(self.evaluations_url + 'rubric/').data['data']['revision']
        review = {
            'coach_notes': '已能安全煞車',
            'completed_at': timezone.now().isoformat(),
            'skill_review': {'revision': revision, 'entries': {'snowboard': {'scores': {'heel-leaf': 2}, 'next_steps': []}}},
        }
        self.assertEqual(self.api.patch(self.lesson_url(booking, other_member), review, format='json').status_code, 404)
        invalid = {**review, 'skill_review': {'revision': -1, 'entries': {}}}
        self.assertEqual(self.api.patch(self.lesson_url(booking, member), invalid, format='json').status_code, 400)
        self.assertFalse(CourseEvaluation.objects.filter(booking=booking).exists())
        submitted = self.api.patch(self.lesson_url(booking, member), review, format='json')
        self.assertEqual(submitted.status_code, 200, submitted.data)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, 'manually_assigned')
        self.assertFalse(reservation.group.revisions.exists())
        evaluation = CourseEvaluation.objects.get(booking=booking, member=member)
        self.assertIsNotNone(evaluation.completed_at)
        self.assertEqual(self.rows(booking=booking.pk)[0]['evaluations'][0]['coach_notes'], review['coach_notes'])
        member_api = APIClient()
        member_api.force_authenticate(self.learner)
        member_url = '/booking/snowland/api/member-center/'
        self.assertEqual(member_api.get(member_url).data['learning_records'], [])
        seed_completion_evidence(reservation, assessments=False)
        confirmed = self.confirm(reservation)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(CourseEvaluation.objects.get(booking=booking, member=member).pk, evaluation.pk)
        evaluation.refresh_from_db()
        self.assertEqual(evaluation.coach_notes, review['coach_notes'])
        record = member_api.get(member_url).data['learning_records'][0]
        self.assertEqual(record['id'], evaluation.pk)
        self.assertEqual(record['technical_assessment'][0]['level'], 1)

    def editable_course(self):
        reservation, booking, member = self.course()
        campus = Campus.objects.create(client=self.school, name='QA Campus', code='qa')
        resort = Resorts.objects.create(client=self.school, name='QA Resort')
        kind = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.school, name='單板'), name='私人課',
        )
        template = CourseTemplate.objects.create(course_type=kind, name='半天', duration_hours=2)
        template.resorts.add(resort)
        pricing = CoursePricing.objects.create(
            resort=resort, base_price_off_peak=10000, peak_season_surcharge=0, additional_person_fee=0, max_capacity=4,
        )
        pricing.templates.add(template)
        reservation.group.campus = campus
        reservation.group.save(update_fields=['campus'])
        reservation.resort = resort
        reservation.course_type = kind
        reservation.course_template = template
        reservation.number_of_people = 1
        reservation.language = 'zh'
        reservation.course_fee = 10000
        reservation.save()
        booking.course_template = template
        booking.fee_snapshot = {'course': 10000}
        booking.save(update_fields=['course_template', 'fee_snapshot'])
        replacement_user = User.objects.create_user('replacement-coach')
        replacement = Coach.objects.create(client=self.school, user=replacement_user, name='QA Replacement')
        TenantStaffMembership.objects.create(client=self.school, user=replacement_user, is_coach=True, role='coach')
        for coach in (self.coach, replacement):
            coach.languages = ['zh']
            coach.save(update_fields=['languages'])
            coach.campuses.add(campus)
            CoachResort.objects.create(coach=coach, resort=resort)
            CoachCourseLevel.objects.create(coach=coach, course_type=kind, price_level='Lv1', ability_levels=['no_exp'])
        replacement_api = APIClient()
        replacement_api.force_authenticate(replacement_user)
        return reservation, booking, member, replacement, replacement_api

    def submit_assessment(self, booking, member):
        revision = self.api.get(self.evaluations_url + 'rubric/').data['data']['revision']
        response = self.api.patch(self.lesson_url(booking, member), {
            'coach_notes': '已能安全煞車',
            'completed_at': timezone.now().isoformat(),
            'skill_review': {'revision': revision, 'entries': {'snowboard': {'scores': {'heel-leaf': 2}, 'next_steps': []}}},
            'new_media': {'media_type': 'photo', 'url': 'https://example.test/lesson.jpg', 'is_public': False},
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def reassign(self, reservation, coach):
        return self.admin.put(f'/api/admin/snowland/orders/{reservation.group_id}/', {
            'action': 'save', 'reservation_updates': [{'reservation_id': reservation.pk, 'coach_id': coach.pk}],
        }, format='json')

    def test_reassigned_coach_can_take_over_and_confirm_the_existing_assessment(self):
        self.check_reassigned_assessment(admin_confirms=False)

    def test_admin_can_confirm_the_existing_assessment_for_the_reassigned_coach(self):
        self.check_reassigned_assessment(admin_confirms=True)

    def test_locked_automatic_assignment_publishes_on_schedule_and_hands_off_assessment(self):
        reservation, booking, member, replacement, replacement_api = self.editable_course()
        replacement.auto_assignment_enabled = False
        replacement.save(update_fields=['auto_assignment_enabled'])
        reservation.status = 'created'
        reservation.preferred_coach = None
        reservation.save(update_fields=['status', 'preferred_coach'])
        booking.date = timezone.localdate() + timedelta(days=30)
        booking.is_scheduled = False
        booking.save(update_fields=['date', 'is_scheduled'])

        assigned, report = assign_coachs([reservation], new_order=True)
        self.assertTrue(assigned, report)
        reservation.refresh_from_db()
        self.assertEqual(reservation.preferred_coach_id, self.coach.pk)
        self.assertEqual(reservation.status, 'auto_assigned')
        deadline = datetime.combine(booking.date - timedelta(days=14), time.min, tzinfo=TAIPEI)
        self.assertEqual(reservation.assignment_unpublished_until, deadline)
        self.assertTrue(movable_assignments().filter(pk=reservation.pk).exists())
        self.assertEqual(self.rows(), [])

        lock_url = f'/api/admin/snowland/orders/{reservation.group_id}/reservations/{reservation.pk}/scheduling-lock/'
        locked = self.admin.put(lock_url, {'locked': True}, format='json')
        self.assertEqual(locked.status_code, 200, locked.data)
        self.assertFalse(movable_assignments().filter(pk=reservation.pk).exists())
        with patch('booking.schedule_publication.timezone.now', return_value=deadline - timedelta(seconds=1)):
            self.assertEqual(self.rows(booking=booking.pk), [])
        with patch('booking.schedule_publication.timezone.now', return_value=deadline):
            self.assertIn('尚未結束', self.rows(booking=booking.pk)[0]['blocked_reason'])

        lesson_end = datetime.combine(booking.date, booking.end_time, tzinfo=TOKYO)
        with patch('booking.operations.timezone.now', return_value=lesson_end):
            submitted = self.submit_assessment(booking, member)
            replacement.auto_assignment_enabled = True
            replacement.save(update_fields=['auto_assignment_enabled'])
            changed = self.reassign(reservation, replacement)
            self.assertEqual(changed.status_code, 200, changed.data)
            self.assertEqual(self.rows(booking=booking.pk), [])
            inherited = self.rows(api=replacement_api, booking=booking.pk)[0]['evaluations'][0]
            self.assertEqual((inherited['id'], inherited['coach']), (submitted['id'], replacement.pk))
        reservation.refresh_from_db()
        self.assertTrue(reservation.scheduling_locked)
        self.assertIsNone(reservation.assignment_unpublished_until)
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).coach_id, replacement.pk)

    def check_reassigned_assessment(self, *, admin_confirms):
        reservation, booking, member, replacement, replacement_api = self.editable_course()
        submitted = self.submit_assessment(booking, member)
        changed = self.reassign(reservation, replacement)
        self.assertEqual(changed.status_code, 200, changed.data)
        assessments = self.rows(api=replacement_api, booking=booking.pk)[0]['evaluations']
        self.assertEqual([row['id'] for row in assessments], [submitted['id']])
        inherited = assessments[0]
        self.assertEqual(inherited['coach'], replacement.pk)
        for field in ('coach_notes', 'skill_snapshot', 'media', 'completed_at'):
            self.assertEqual(inherited[field], submitted[field])
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).coach_id, replacement.pk)

        lesson_url = self.lesson_url(booking, member)
        self.assertEqual(self.rows(booking=booking.pk), [])
        self.assertEqual(self.api.patch(lesson_url, {'coach_notes': '不能修改'}, format='json').status_code, 404)
        self.assertEqual(self.confirm(reservation).status_code, 404)
        notes = submitted['coach_notes']
        seed_completion_evidence(reservation, assessments=False)
        if admin_confirms:
            confirmed = self.confirm(reservation, admin=True)
        else:
            notes = '已能安全煞車並換刃'
            saved = replacement_api.patch(lesson_url, {
                'coach_notes': notes, 'completed_at': submitted['completed_at'],
            }, format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            confirmed = replacement_api.patch(self.completion_url, {'reservation_id': reservation.pk}, format='json')
        self.assertEqual(confirmed.status_code, 200, confirmed.data)

        listed = replacement_api.get(self.evaluations_url).data['data']['list']
        self.assertEqual([(row['id'], row['coach'], row['coach_notes']) for row in listed],
                         [(submitted['id'], replacement.pk, notes)])
        self.assertEqual(listed[0]['skill_snapshot'], submitted['skill_snapshot'])
        self.assertEqual(listed[0]['media'], submitted['media'])
        self.assertEqual(self.api.get(self.evaluations_url).data['data']['list'], [])
        detail = f"{self.evaluations_url}{submitted['id']}/"
        self.assertEqual(self.api.get(detail).status_code, 404)
        self.assertEqual(self.api.patch(detail, {'coach_notes': '不能修改'}, format='json').status_code, 404)
        rejected = self.reassign(reservation, self.coach)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).coach_id, replacement.pk)

    def test_existing_stale_owner_is_reconciled_on_save_or_confirmation(self):
        reservation, booking, member, replacement, replacement_api = self.editable_course()
        submitted = self.submit_assessment(booking, member)
        # An assignment saved before the handoff existed can still have the old coach on the row.
        Reservation.objects.filter(pk=reservation.pk).update(preferred_coach=replacement)
        row = self.rows(api=replacement_api, booking=booking.pk)[0]['evaluations'][0]
        self.assertEqual((row['id'], row['coach']), (submitted['id'], replacement.pk))
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).coach_id, self.coach.pk)

        saved = replacement_api.patch(self.lesson_url(booking, member), {
            'coach_notes': '已複核評語', 'completed_at': submitted['completed_at'],
        }, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).coach_id, replacement.pk)
        CourseEvaluation.objects.filter(pk=submitted['id']).update(coach=self.coach)
        seed_completion_evidence(reservation, assessments=False)
        confirmed = self.confirm(reservation, admin=True)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        evaluation = CourseEvaluation.objects.get(pk=submitted['id'])
        self.assertEqual((evaluation.coach_id, evaluation.coach_notes), (replacement.pk, '已複核評語'))

    def test_rescheduled_future_lesson_retains_assessment_as_an_unsubmitted_draft(self):
        self.check_rescheduled_assessment(submit_first=True)

    def test_rescheduled_future_lesson_keeps_private_draft_and_refuses_writes(self):
        self.check_rescheduled_assessment(submit_first=False)

    def check_rescheduled_assessment(self, *, submit_first):
        reservation, booking, member, replacement, _ = self.editable_course()
        replacement.auto_assignment_enabled = False
        replacement.save(update_fields=['auto_assignment_enabled'])
        reservation.is_preferred_coach = True
        reservation.save(update_fields=['is_preferred_coach'])
        if submit_first:
            submitted = self.submit_assessment(booking, member)
        else:
            start = datetime.combine(booking.date, booking.start_time, tzinfo=TOKYO)
            with patch('booking.operations.timezone.now', return_value=start):
                saved = self.api.patch(self.lesson_url(booking, member), {'coach_notes': '改期保留草稿'}, format='json')
                self.assertEqual(saved.status_code, 200, saved.data)
                submitted = saved.data
        new_day = timezone.localdate() + timedelta(days=2)
        order_url = f'/api/admin/snowland/orders/{reservation.group_id}/'
        draft = {'changes': [{
            'reservation_id': reservation.pk,
            'is_preferred_coach': False,
            'courses': [{
                'booking_id': booking.pk, 'template_id': booking.course_template_id, 'date': new_day.isoformat(),
                'start_time': '09:00', 'end_time': '11:00',
            }],
        }]}
        quote = self.admin.post(order_url + 'amendment-quote/', draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        amended = self.admin.post(order_url + 'amendment-confirm/', {
            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA 課程改期', 'confirmed': True, 'reschedule': True,
        }, format='json')
        self.assertEqual(amended.status_code, 201, amended.data)
        booking.refresh_from_db()
        self.assertEqual(booking.date, new_day)
        self.assertTrue(booking.is_scheduled)
        self.assertIsNone(CourseEvaluation.objects.get(pk=submitted['id']).completed_at)
        pending = self.rows(booking=booking.pk)[0]
        self.assertIn('尚未結束', pending['blocked_reason'])
        self.assertEqual(pending['evaluations'], [])
        lesson_url = self.lesson_url(booking, member)
        rejected = self.api.patch(lesson_url, {'coach_notes': '還不能送出'}, format='json')
        self.assertEqual((rejected.status_code, rejected.data['msg']), (400, '課程尚未開始，還不能填寫評量'))
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).coach_notes, submitted['coach_notes'])
        self.assertEqual(self.confirm(reservation, admin=True).status_code, 400)

        new_end = datetime.combine(new_day, time(11), tzinfo=TOKYO)
        with patch('booking.operations.timezone.now', return_value=new_end):
            restored = self.rows(booking=booking.pk)[0]['evaluations'][0]
            self.assertEqual(restored['id'], submitted['id'])
            self.assertIsNone(restored['completed_at'])
            for field in ('coach_notes', 'skill_snapshot', 'media'):
                self.assertEqual(restored[field], submitted[field])
            resubmitted = self.api.patch(lesson_url, {'completed_at': new_end.isoformat()}, format='json')
            self.assertEqual(resubmitted.status_code, 200, resubmitted.data)
            seed_completion_evidence(reservation, assessments=False)
            confirmed = self.confirm(reservation)
            self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(CourseEvaluation.objects.get(pk=submitted['id']).completed_at, new_end)
