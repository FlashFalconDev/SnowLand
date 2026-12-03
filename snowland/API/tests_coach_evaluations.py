from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.course_summary import summarize_course_payroll
from Coach.models import Coach
from Control.models import TenantStaffMembership, UserProfile
from Resorts.models import Campus
from booking.loyalty import DEFAULT_RULES, start_order_loyalty, sync_order_loyalty
from booking.models import Booking, CourseEvaluation, MemberDetail, Payment, Reservation, ReservationGroup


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

    def rows(self, **params):
        response = self.api.get(self.completion_url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['list']

    def lesson_url(self, booking, member):
        return f'{self.evaluations_url}lesson-assessment/{booking.pk}/{member.pk}/'

    def test_coach_and_admin_confirm_with_the_same_effects_and_keep_the_first_actor(self):
        for coach_confirms in (True, False):
            with self.subTest(coach_confirms=coach_confirms):
                reservation, booking, member = self.course()
                group = reservation.group
                order = start_order_loyalty(group, 0, {**DEFAULT_RULES, 'enabled': True})
                sync_order_loyalty(group, confirmed_base=1000)
                prior = timezone.now()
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

    def test_time_boundary_uses_taipei_and_requires_every_live_lesson_to_end(self):
        reservation, booking, member = self.course()
        today = timezone.localdate()
        latest = Booking.objects.create(
            reservation=reservation, date=today, start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        for now, status in ((time(10, 59, 59), 400), (time(11), 200)):
            with self.subTest(now=now), patch('booking.operations.timezone.now', return_value=timezone.make_aware(datetime.combine(today, now))):
                if status == 400:
                    self.assertIn('尚未結束', self.rows()[0]['blocked_reason'])
                    self.assertEqual(self.rows()[0]['evaluations'], [])
                    self.assertEqual(self.api.patch(self.lesson_url(booking, member), {'coach_notes': 'QA'}, format='json').status_code, 400)
                    self.assertEqual(self.confirm(reservation, admin=True).status_code, 400)
                    self.assertFalse(reservation.group.revisions.exists())
                response = self.confirm(reservation)
                self.assertEqual(response.status_code, status, response.data)
        self.assertEqual(set(CourseEvaluation.objects.filter(member=member).values_list('booking_id', flat=True)), {booking.pk, latest.pk})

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
                self.assertFalse(reservation.group.revisions.exists())
                self.assertFalse(CourseEvaluation.objects.filter(member=member).exists())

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
        confirmed = self.confirm(reservation)
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.assertEqual(CourseEvaluation.objects.get(booking=booking, member=member).pk, evaluation.pk)
        evaluation.refresh_from_db()
        self.assertEqual(evaluation.coach_notes, review['coach_notes'])
        record = member_api.get(member_url).data['learning_records'][0]
        self.assertEqual(record['id'], evaluation.pk)
        self.assertEqual(record['technical_assessment'][0]['level'], 1)
