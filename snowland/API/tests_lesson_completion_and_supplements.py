from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone as utc_timezone
from io import BytesIO
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.forms import inlineformset_factory, modelform_factory
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachPayRule, PayrollCourseSupplement, PayrollLine, PayrollStatement
from Coach.payroll import calculate_payroll_statement
from Coach.payroll_supplements import verify_course_supplement
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Resorts.models import Campus, Resorts
from booking.completion_test_fixtures import seed_completion_evidence
from booking.course_timing import TOKYO
from booking.models import (
    Booking, CourseAlbumAsset, CourseEvaluation, CourseMedia, MemberDetail, OrderRevision, Payment,
    Reservation, ReservationGroup, SharedCourseClass,
)
from booking.schedule_publication import TAIPEI


class CompletionMigrationTests(TestCase):
    @skipUnless(connection.vendor == 'mysql', 'requires the MySQL test runner to apply migrations')
    def test_mysql_applies_completion_and_supplement_migrations(self):
        applied = MigrationRecorder(connection).applied_migrations()
        self.assertTrue({
            ('booking', '0068_booking_teaching_content'), ('booking', '0072_booking_undivided_group'),
            ('Coach', '0030_payroll_course_supplement'), ('Coach', '0032_payroll_supplement_awards'),
        }.issubset(applied))
        expected = {
            (Booking._meta.db_table.lower(), 'teaching_content'): ('longtext', False, True, True),
            (Booking._meta.db_table.lower(), 'undivided_group'): ('json', False, True, True),
            (PayrollCourseSupplement._meta.db_table.lower(), 'source_order_id'): ('bigint', True, True, True),
            (PayrollCourseSupplement._meta.db_table.lower(), 'included_awards'): ('json', False, False, True),
        }
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT LOWER(TABLE_NAME), LOWER(COLUMN_NAME), LOWER(DATA_TYPE),
                       LOWER(COLUMN_TYPE) LIKE '%% unsigned%%', IS_NULLABLE = 'YES', COLUMN_DEFAULT IS NULL
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND LOWER(TABLE_NAME) IN (%s, %s)
                    AND COLUMN_NAME IN ('teaching_content', 'undivided_group', 'source_order_id', 'included_awards')
            """, [Booking._meta.db_table.lower(), PayrollCourseSupplement._meta.db_table.lower()])
            actual = {(table, column): (kind, bool(unsigned), bool(nullable), bool(no_default))
                      for table, column, kind, unsigned, nullable, no_default in cursor.fetchall()}
            constraints = connection.introspection.get_constraints(cursor, PayrollCourseSupplement._meta.db_table)
        self.assertEqual(actual.keys(), expected.keys())
        for field, definition in expected.items():
            with self.subTest(field=field):
                self.assertEqual(actual[field], definition)
        self.assertEqual(PayrollCourseSupplement._meta.get_field('included_awards').get_default(), [])
        self.assertTrue(any(item['index'] and item['columns'] == ['source_order_id'] for item in constraints.values()))
        unique_source = constraints['uniq_payroll_supplement_work']
        self.assertTrue(unique_source['unique'])
        self.assertEqual(unique_source['columns'], ['source_statement_id', 'work_key'])
        print(f'[221 MySQL] {self.id()} fresh bot schema and legacy uniqueness verified')


class LessonWorkflowFixture:
    def setUp(self):
        super().setUp()
        self.tenant = Client.objects.create(internal_code='snowland', name='QA SnowLand')
        self.foreign_tenant = Client.objects.create(internal_code='qa-other', name='QA Other')
        self.campus = Campus.objects.create(client=self.tenant, name='QA East', code='east')
        self.other_campus = Campus.objects.create(client=self.tenant, name='QA West', code='west')
        self.coach_user, self.coach_api = self.staff('qa-coach', 'coach', is_coach=True)
        self.coach = Coach.objects.create(client=self.tenant, user=self.coach_user, name='QA Coach')
        self.coach.campuses.add(self.campus)
        self.admin_user, self.admin = self.staff('qa-admin', 'hq_admin', ['evaluations', 'order_edit', 'order_view'])
        self.finance_user, self.finance = self.staff('qa-finance', 'hq_admin', ['payroll_statements'])
        self.other_finance_user, self.other_finance = self.staff('qa-other-finance', 'hq_admin', ['payroll_statements'], campus=self.other_campus)
        self.foreign_finance_user, self.foreign_finance = self.staff('qa-foreign-finance', 'hq_admin', ['payroll_statements'], tenant=self.foreign_tenant)
        self.assistant_user, self.assistant = self.staff('qa-assistant', 'assistant', ['evaluations', 'order_edit'])
        today = timezone.localdate(timezone=TAIPEI)
        self.learner = User.objects.create_user('qa-learner')
        self.group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.learner)
        self.reservation = Reservation.objects.create(group=self.group, preferred_coach=self.coach, status='manually_assigned')
        self.first = Booking.objects.create(reservation=self.reservation, date=today - timedelta(days=2),
            start_time=time(9), end_time=time(13), course_name='QA 雙板', is_scheduled=True)
        self.second = Booking.objects.create(reservation=self.reservation, date=today - timedelta(days=1),
            start_time=time(9), end_time=time(13), course_name='QA 雙板', is_scheduled=True)
        self.member = MemberDetail.objects.create(reservation=self.reservation, user=self.learner)
        Payment.objects.create(reservation_group=self.group, user=self.learner, status='paid')
        self.complete_url = '/api/admin/snowland/coach/evaluations/course-completion/'
        self.admin_complete_url = f'/api/admin/snowland/orders/{self.group.pk}/complete-course/'
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA Booking')
        self.rollout = ModuleSetting.objects.create(client=self.tenant, module=module)
        self.set_cutoff(self.first.date)

    def set_cutoff(self, day):
        self.rollout.settings = {'lesson_completion_first_lesson_date': day.isoformat()} if day else {}
        self.rollout.save(update_fields=['settings'])

    def staff(self, username, role, permissions=None, *, campus=None, is_coach=False, tenant=None):
        user = User.objects.create_user(username)
        profile = TenantStaffMembership.objects.create(user=user, client=tenant or self.tenant, role=role,
            is_coach=is_coach, is_manager=not is_coach, admin_permissions=permissions, all_campuses=tenant is not None)
        if tenant is None:
            profile.campuses.add(campus or self.campus)
        api = APIClient()
        api.force_authenticate(user)
        return user, api

    def content_url(self, booking, coach=True):
        prefix = 'coach/' if coach else ''
        return f'/api/admin/snowland/{prefix}evaluations/lesson-content/{booking.pk}/'

    def submit_assessment(self, booking):
        url = f'/api/admin/snowland/coach/evaluations/lesson-assessment/{booking.pk}/{self.member.pk}/'
        return self.coach_api.patch(url, {'completed_at': timezone.now().isoformat(), 'learning_progress': {'QA': '煞車已完成'},
            'coach_notes': ''}, format='json')

    def album_photo(self, booking):
        return CourseAlbumAsset.objects.create(booking=booking, media_type='photo', file=f'course-albums/qa-{booking.pk}.webp')

    def finish(self):
        return self.coach_api.patch(self.complete_url, {'reservation_id': self.reservation.pk}, format='json')

    def seal_ready_course(self):
        for booking in (self.first, self.second):
            Booking.objects.filter(pk=booking.pk).update(teaching_content=f'QA teaching {booking.pk}')
            self.assertEqual(self.submit_assessment(booking).status_code, 200)
            self.album_photo(booking)
        response = self.finish()
        self.assertEqual(response.status_code, 200, response.data)

    def statement(self, status):
        return PayrollStatement.objects.create(coach=self.coach, campus=self.campus, period_start=self.first.date,
            period_end=self.second.date, status=status, total_amount=300, settlement_snapshot={'original': 300})

    def supplement(self, statement, **overrides):
        return {'booking_id': self.first.pk, 'amount': 450, 'note': 'QA 財務已核對', 'verified': True, **overrides}

    def supplement_url(self, statement, tenant='snowland'):
        return f'/api/admin/{tenant}/payroll-statements/{statement.pk}/course-supplements/'


class LessonCompletionEvidenceTests(LessonWorkflowFixture, TestCase):
    def test_tokyo_course_opens_photos_assessments_and_member_records_at_lesson_end(self):
        ends = datetime(2030, 1, 12, 4, tzinfo=utc_timezone.utc)
        Booking.objects.filter(pk=self.first.pk).update(date=ends.date() - timedelta(days=1))
        Booking.objects.filter(pk=self.second.pk).update(date=ends.date())
        for booking in (self.first, self.second):
            booking.refresh_from_db()

        member_api = APIClient()
        member_api.force_authenticate(self.learner)
        dashboard = '/booking/snowland/api/member-center/'
        albums = '/booking/snowland/api/course-albums/'
        final_album = f'/api/admin/snowland/coach/course-albums/{self.second.pk}/'
        coach_courses = '/api/admin/snowland/coach/my-courses/'
        photo = BytesIO()
        Image.new('RGB', (8, 8), '#334455').save(photo, 'PNG')

        def upload(album_url):
            return self.coach_api.post(album_url, {
                'file': SimpleUploadedFile('synthetic.png', photo.getvalue(), content_type='image/png'),
            }, format='multipart')

        def final_lesson_available():
            response = self.coach_api.get(coach_courses)
            self.assertEqual(response.status_code, 200, response.data)
            return next(lesson['album_available'] for course in response.data['data']['list']
                        for lesson in course['bookings'] if lesson['id'] == self.second.pk)

        with TemporaryDirectory() as folder, self.settings(PRIVATE_COURSE_MEDIA_ROOT=folder):
            with patch('django.utils.timezone.now', return_value=ends - timedelta(minutes=1)):
                self.assertFalse(final_lesson_available())
                self.assertEqual(upload(final_album).status_code, 404)
                self.assertEqual(self.submit_assessment(self.second).status_code, 400)
                self.assertEqual(self.finish().status_code, 400)

            with patch('django.utils.timezone.now', return_value=ends):
                self.rollout.settings = {**self.rollout.settings,
                    'course_timezones': {'campuses': {str(self.campus.pk): 'Asia'}},
                }
                self.rollout.save(update_fields=['settings'])
                response = upload(final_album)
                self.assertEqual(response.status_code, 201, response.data)
                self.assertTrue(final_lesson_available())
                self.assertEqual(upload(f'/api/admin/snowland/coach/course-albums/{self.first.pk}/').status_code, 201)
                for booking in (self.first, self.second):
                    response = self.coach_api.patch(self.content_url(booking), {'teaching_content': 'QA 課堂練習'}, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                    rubric = self.coach_api.get('/api/admin/snowland/coach/evaluations/rubric/').data['data']
                    assessment_url = f'/api/admin/snowland/coach/evaluations/lesson-assessment/{booking.pk}/{self.member.pk}/'
                    response = self.coach_api.patch(assessment_url, {
                        'completed_at': ends.isoformat(),
                        'skill_review': {'revision': rubric['revision'], 'entries': {
                            'snowboard': {'scores': {'heel-leaf': 2}, 'next_steps': []},
                        }},
                    }, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                response = self.finish()
                self.assertEqual(response.status_code, 200, response.data)

                response = member_api.get(dashboard)
                self.assertEqual(response.status_code, 200, response.data)
                records = response.data['learning_records']
                self.assertEqual(len(records), 2)
                self.assertTrue(all(row['completed_at'] for row in records))
                self.assertEqual([row['technical_assessment'][0]['level'] for row in records], [1, 1])
                response = member_api.get(albums)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual({row['id'] for row in response.data['albums']}, {self.first.pk, self.second.pk})
                self.assertTrue(all(len(row['assets']) == 1 for row in response.data['albums']))

    def test_two_lessons_need_own_evidence_and_share_content_without_review_comments(self):
        end = self.second.date + timedelta(days=1)
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', hourly_rate=450)
        payroll = {'coach': self.coach, 'campus': self.campus, 'period_start': self.first.date, 'period_end': end}
        self.assertEqual(calculate_payroll_statement(**payroll).course_pay, 0)
        self.assertEqual(self.coach_api.patch(self.content_url(self.first), {'teaching_content': '  QA 前刃  '}, format='json').status_code, 200)
        self.assertEqual(self.admin.patch(self.content_url(self.second, coach=False), {'teaching_content': 'QA 後刃'}, format='json').status_code, 200)
        self.assertEqual(self.submit_assessment(self.first).status_code, 200)
        self.album_photo(self.first)
        CourseAlbumAsset.objects.create(booking=self.second, media_type='video', file='course-albums/qa.mp4')
        result = self.finish()
        self.assertEqual(result.status_code, 400)
        self.assertIn(f'{self.second.date} 09:00 缺少學員評量、本堂私有照片', result.data['msg'])
        self.assertEqual(self.admin.post(self.admin_complete_url, {'reservation_id': self.reservation.pk}, format='json').status_code, 400)
        self.assertEqual(self.submit_assessment(self.second).status_code, 200)
        evaluation = CourseEvaluation.objects.get(booking=self.second, member=self.member)
        photo = CourseMedia.objects.create(evaluation=evaluation, media_type='photo', is_public=True, file='course-records/qa.webp')
        self.assertEqual(self.finish().status_code, 400)
        photo.is_public = False
        photo.save(update_fields=['is_public'])
        CourseAlbumAsset.objects.filter(booking=self.second, media_type='video').delete()
        self.assertEqual(self.finish().status_code, 200)
        progress = OrderRevision.objects.get(group=self.group).snapshot['completed_lessons']
        self.assertEqual([row['teaching_content'] for row in progress], ['QA 前刃', 'QA 後刃'])
        self.assertEqual(progress[1]['photo'], {'source': 'assessment', 'id': photo.pk})
        self.assertEqual(progress[1]['assessment_ids'], [evaluation.pk])
        evaluation_url = f'/api/admin/snowland/evaluations/{evaluation.pk}/'
        self.assertEqual(self.admin.delete(evaluation_url).status_code, 409)
        self.assertTrue(CourseMedia.objects.filter(pk=photo.pk, evaluation=evaluation, is_public=False).exists())
        detail = self.admin.get(self.admin_complete_url.removesuffix('complete-course/'))
        self.assertNotIn('completed_lessons', detail.data['data']['revisions'][0]['snapshot'])
        self.assertEqual(self.coach_api.patch(self.content_url(self.first), {'teaching_content': '修改封存'}, format='json').status_code, 400)
        self.assertEqual(self.finish().status_code, 200)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 1)
        self.assertEqual(calculate_payroll_statement(**payroll).course_pay, 3600)
        self.assertEqual(CourseEvaluation.objects.filter(booking__in=[self.first, self.second], coach_notes='').count(), 2)

    def test_a_lesson_without_applicable_members_can_use_its_own_teaching_record(self):
        self.member.is_active = False
        self.member.save(update_fields=['is_active'])
        for booking in (self.first, self.second):
            saved = self.coach_api.patch(self.content_url(booking), {'teaching_content': 'QA 共用堂次紀錄'}, format='json')
            self.assertEqual(saved.status_code, 200, saved.data)
            self.album_photo(booking)
        self.assertEqual(self.finish().status_code, 200)
        evidence = OrderRevision.objects.get(group=self.group).snapshot['completed_lessons']
        self.assertEqual([row['assessment_ids'] for row in evidence], [[], []])

    def test_scope_and_start_time_and_cancellation_are_preserved(self):
        payload = {'teaching_content': 'QA 請勿跨角色存取'}
        self.assertEqual(self.assistant.patch(self.content_url(self.first, coach=False), payload, format='json').status_code, 403)
        self.assertFalse(self.assistant.get(self.content_url(self.first, coach=False)).data['data']['can_edit'])
        self.assertEqual(self.admin.patch(self.content_url(self.first, coach=False), payload, format='json',
            HTTP_X_CAMPUS_ID=str(self.other_campus.pk)).status_code, 403)
        outsider, api = self.staff('qa-outside-coach', 'coach', is_coach=True)
        Coach.objects.create(client=self.tenant, user=outsider, name='QA 備用教練')
        self.assertEqual(api.patch(self.content_url(self.first), payload, format='json').status_code, 404)
        future = timezone.localdate(timezone=TAIPEI) + timedelta(days=1)
        Booking.objects.filter(pk=self.first.pk).update(date=future)
        self.assertEqual(self.coach_api.patch(self.content_url(self.first), payload, format='json').status_code, 400)
        self.assertEqual(self.finish().status_code, 400)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
        self.assertEqual(self.coach_api.patch(self.content_url(self.second), payload, format='json').status_code, 400)


class LessonCutoverTests(LessonWorkflowFixture, TestCase):
    def setUp(self):
        super().setUp()
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', hourly_rate=450)

    def calculate(self):
        return calculate_payroll_statement(coach=self.coach, campus=self.campus,
            period_start=self.first.date, period_end=self.second.date)

    def test_already_completed_legacy_courses_keep_payroll_with_or_without_photos(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        self.assertFalse(OrderRevision.objects.filter(group=self.group, snapshot__has_key='completed_lessons').exists())
        self.assertEqual(self.calculate().course_pay, 3600)

        self.album_photo(self.first)
        self.album_photo(self.second)
        self.assertEqual(self.calculate().course_pay, 3600)

    def assert_completion_mode(self, expected):
        coach = self.coach_api.get(self.complete_url, {'booking': self.first.pk})
        detail = self.admin.get(self.admin_complete_url.removesuffix('complete-course/'))
        course, = coach.data['data']['list']
        self.assertEqual(course['completion_evidence_mode'], expected)
        self.assertEqual(detail.data['data']['reservations'][0]['completion_evidence_mode'], expected)
        return course

    def test_empty_cutoff_leaves_old_completion_and_payroll_available(self):
        self.set_cutoff(None)
        course, = self.coach_api.get(self.complete_url, {'booking': self.first.pk}).data['data']['list']
        detail = self.admin.get(self.admin_complete_url.removesuffix('complete-course/')).data['data']
        self.assertNotIn('completion_evidence_mode', course)
        self.assertNotIn('completion_evidence_mode', detail['reservations'][0])
        self.assertTrue(all('completion_missing' not in row and 'has_private_photo' not in row
                            for row in course['sessions']))
        response = self.admin.post(self.admin_complete_url, {'reservation_id': self.reservation.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.calculate().course_pay, 3600)

    def test_current_module_forms_reject_malformed_cutoff_dates(self):
        form_class = modelform_factory(ModuleSetting, fields=('client', 'module', 'is_active', 'settings'))
        cutoff = 'lesson_completion_first_lesson_date'
        for value in ('2027/01/31', '20270131', '2027-02-29', ' 2027-01-31 ', 20270131, False, {}):
            with self.subTest(value=value):
                form = form_class(instance=self.rollout, data={
                    'client': self.tenant.pk, 'module': self.rollout.module_id, 'is_active': True,
                    'settings': {cutoff: value},
                })
                self.assertFalse(form.is_valid())
                self.assertIn('YYYY-MM-DD', form.errors['settings'][0])
        for settings in ({}, {cutoff: None}, {cutoff: ''}, {cutoff: '2028-02-29'}):
            form = form_class(instance=self.rollout, data={
                'client': self.tenant.pk, 'module': self.rollout.module_id, 'is_active': True, 'settings': settings,
            })
            self.assertTrue(form.is_valid(), form.errors)

        formset_class = inlineformset_factory(
            Client, ModuleSetting, fields=('module', 'is_active', 'settings'), extra=0,
        )
        formset = formset_class(instance=self.tenant, prefix='modules', data={
            'modules-TOTAL_FORMS': 1, 'modules-INITIAL_FORMS': 1,
            'modules-0-id': self.rollout.pk, 'modules-0-module': self.rollout.module_id,
            'modules-0-is_active': True, 'modules-0-settings': {cutoff: '2027/01/31'},
        })
        self.assertFalse(formset.is_valid())
        self.assertIn('YYYY-MM-DD', formset.errors[0]['settings'][0])

    def test_admin_lesson_content_display_flag_is_omitted_when_cutoff_is_cleared(self):
        url = self.content_url(self.first, coach=False)
        self.assertEqual(self.admin.patch(url, {'teaching_content': 'QA classroom'}, format='json').status_code, 200)
        self.assertIs(self.admin.get(url).data['data']['completion_enabled'], True)
        self.set_cutoff(None)
        saved = self.admin.get(url).data['data']
        self.assertNotIn('completion_enabled', saved)
        self.assertFalse(saved['can_edit'])
        self.assertEqual(saved['teaching_content'], 'QA classroom')

    def test_first_local_lesson_governs_the_whole_group_and_current_reschedule(self):
        self.set_cutoff(self.second.date)
        self.assert_completion_mode('legacy')

        Booking.objects.filter(pk=self.first.pk).update(date=self.second.date, start_time=time(0), end_time=time(1))
        course = self.assert_completion_mode('evidence')
        self.assertTrue(all(row['completion_missing'] for row in course['sessions']))
        self.assertEqual(self.finish().status_code, 400)

        self.set_cutoff(self.second.date + timedelta(days=1))
        self.assert_completion_mode('legacy')
        response = self.finish()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.calculate().course_pay, 2250)

    def test_strict_groups_do_not_pay_until_evidence_is_ready(self):
        during_lesson = datetime.combine(self.second.date, time(11), tzinfo=TOKYO)
        after_lesson = datetime.combine(self.second.date, time(13, 1), tzinfo=TOKYO)
        with patch('django.utils.timezone.now', return_value=during_lesson):
            self.assertEqual(self.finish().status_code, 400)
            self.assertEqual(self.calculate().course_pay, 0)

        with patch('django.utils.timezone.now', return_value=after_lesson):
            response = self.admin.post(self.admin_complete_url, {'reservation_id': self.reservation.pk}, format='json')
            self.assertEqual(response.status_code, 400)
            self.assertIn('當次教學內容、學員評量、本堂私有照片', response.data['msg'])
            self.assertEqual(self.calculate().course_pay, 0)

        self.seal_ready_course()
        self.assertEqual(self.calculate().course_pay, 3600)


class CourseSupplementTests(LessonWorkflowFixture, TestCase):
    def test_sealed_references_survive_rejected_removal_and_finance_replay(self):
        with TemporaryDirectory() as root, self.settings(PRIVATE_COURSE_MEDIA_ROOT=root):
            locked = self.statement('paid')
            original_statement = PayrollStatement.objects.filter(pk=locked.pk).values().get()
            self.seal_ready_course()
            revision = OrderRevision.objects.get(group=self.group)
            album = CourseAlbumAsset.objects.get(booking=self.first)
            album.uploaded_by = self.coach_user
            album.save(update_fields=['uploaded_by'])
            album.file.storage.save(album.file.name, ContentFile(b'QA sealed photo'))
            evaluation = CourseEvaluation.objects.get(booking=self.first, member=self.member)
            original_assessment = CourseEvaluation.objects.filter(pk=evaluation.pk).values().get()
            url = self.supplement_url(locked)
            payload = self.supplement(locked)
            first = self.finance.post(url, payload, format='json')
            self.assertEqual(first.status_code, 201, first.data)

            albums = f'/api/admin/snowland/course-albums/{self.first.pk}/'
            coach_albums = f'/api/admin/snowland/coach/course-albums/{self.first.pk}/'
            self.assertEqual(self.assistant.delete(f'{albums}?asset_id={album.pk}').status_code, 403)
            for api, endpoint in [(self.admin, albums), (self.coach_api, coach_albums)]:
                denied = api.delete(f'{endpoint}?asset_id={album.pk}')
                self.assertEqual(denied.status_code, 409, denied.data)
            self.assertTrue(album.file.storage.exists(album.file.name))
            self.assertTrue(CourseAlbumAsset.objects.filter(pk=album.pk).exists())

            evaluations = f'/api/admin/snowland/evaluations/{evaluation.pk}/'
            coach_evaluations = f'/api/admin/snowland/coach/evaluations/{evaluation.pk}/'
            for api, endpoint in [(self.admin, evaluations), (self.coach_api, coach_evaluations)]:
                denied = api.patch(endpoint, {'completed_at': None}, format='json')
                self.assertEqual(denied.status_code, 409, denied.data)
            self.assertEqual(self.admin.delete(evaluations).status_code, 409)
            extra_member = MemberDetail.objects.create(reservation=self.reservation, user=self.learner)
            self.assertEqual(self.admin.patch(evaluations, {'member': extra_member.pk}, format='json').status_code, 409)

            unrelated = CourseEvaluation.objects.create(booking=self.first, member=extra_member, coach=self.coach,
                coach_notes='QA unrelated', completed_at=timezone.now())
            unrelated_url = f'/api/admin/snowland/evaluations/{unrelated.pk}/'
            self.assertEqual(self.admin.patch(unrelated_url, {'completed_at': None}, format='json').status_code, 200)
            self.assertEqual(self.admin.delete(unrelated_url).status_code, 204)
            spare = CourseAlbumAsset.objects.create(booking=self.first, media_type='photo', uploaded_by=self.coach_user,
                file='course-albums/qa-unreferenced.webp')
            spare.file.storage.save(spare.file.name, ContentFile(b'QA unreferenced photo'))
            self.assertEqual(self.coach_api.delete(f'{coach_albums}?asset_id={spare.pk}').status_code, 204)
            self.assertFalse(spare.file.storage.exists(spare.file.name))

            self.assertEqual(self.finish().status_code, 200)
            self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 1)
            self.assertEqual(OrderRevision.objects.get(pk=revision.pk).snapshot, revision.snapshot)
            self.assertEqual(CourseEvaluation.objects.filter(pk=evaluation.pk).values().get(), original_assessment)
            replay = self.finance.post(url, payload, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.data['data']['id'], first.data['data']['id'])
            self.assertEqual(PayrollCourseSupplement.objects.count(), 1)
            self.assertFalse(PayrollLine.objects.exists())
            self.assertEqual(PayrollStatement.objects.filter(pk=locked.pk).values().get(), original_statement)

    def test_finance_scope_replay_conflict_and_locked_history(self):
        locked = self.statement('paid')
        original = PayrollStatement.objects.filter(pk=locked.pk).values().get()
        self.seal_ready_course()
        url = self.supplement_url(locked)
        payload = self.supplement(locked)
        self.assertEqual(self.admin.post(url, payload, format='json').status_code, 403)
        self.assertEqual(self.other_finance.post(url, payload, format='json').status_code, 404)
        self.assertEqual(self.foreign_finance.post(url, payload, format='json').status_code, 403)
        self.assertEqual(self.foreign_finance.post(self.supplement_url(locked, tenant='qa-other'), payload, format='json').status_code, 404)
        self.assertEqual(self.finance.post(url, {**payload, 'verified': False}, format='json').status_code, 400)
        self.assertEqual([row['id'] for row in self.finance.get(url).data['data']['bookings']], [self.first.pk, self.second.pk])
        first = self.finance.post(url, payload, format='json')
        replay = self.finance.post(url, payload, format='json')
        self.assertEqual((first.status_code, replay.status_code), (201, 200))
        self.assertEqual(first.data['data']['id'], replay.data['data']['id'])
        self.assertEqual(self.finance.post(url, {**payload, 'amount': 999}, format='json').status_code, 409)
        row = PayrollCourseSupplement.objects.get()
        self.assertEqual((row.source_statement_id, row.booking_id, row.verified_by_id, row.amount),
            (locked.pk, self.first.pk, self.finance_user.pk, 450))
        self.assertTrue(row.verified_at)
        self.assertEqual(PayrollStatement.objects.filter(pk=locked.pk).values().get(), original)
        self.assertFalse(PayrollLine.objects.exists())

    def test_failed_insert_rolls_back_before_retry_and_already_paid_work_is_denied(self):
        locked = self.statement('confirmed')
        self.seal_ready_course()
        PayrollLine.objects.create(statement=locked, booking=self.second, description='QA already paid work', line_type='course')
        self.assertEqual(self.finance.post(self.supplement_url(locked), self.supplement(locked, booking_id=self.second.pk), format='json').status_code, 409)
        original_create = PayrollCourseSupplement.objects.create

        def fail_after_insert(**values):
            original_create(**values)
            raise RuntimeError('QA insert transaction failed')

        with patch.object(PayrollCourseSupplement.objects, 'create', side_effect=fail_after_insert):
            with self.assertRaisesRegex(RuntimeError, 'QA insert'):
                verify_course_supplement(source_statement=locked, booking_id=self.first.pk, amount=450,
                    note='QA 財務已核對', actor=self.finance_user)
        self.assertFalse(PayrollCourseSupplement.objects.exists())
        self.assertEqual(self.finance.post(self.supplement_url(locked), self.supplement(locked), format='json').status_code, 201)
        self.assertEqual(PayrollCourseSupplement.objects.count(), 1)

    def test_only_completed_work_in_a_settled_period_can_be_supplemented_even_without_a_seal(self):
        self.set_cutoff(None)
        statement = self.statement('draft')
        self.assertEqual(self.finance.post(self.supplement_url(statement), self.supplement(statement), format='json').status_code, 400)
        PayrollStatement.objects.filter(pk=statement.pk).update(status='confirmed')
        self.assertEqual(self.finance.post(self.supplement_url(statement), self.supplement(statement), format='json').status_code, 400)
        response = self.admin.post(self.admin_complete_url, {'reservation_id': self.reservation.pk}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(OrderRevision.objects.filter(group=self.group, snapshot__has_key='completed_lessons').exists())
        self.assertEqual(self.finance.post(self.supplement_url(statement), self.supplement(statement), format='json').status_code, 201)

    def shared_class(self):
        category = CourseCategory.objects.create(client=self.tenant, name='QA 類別')
        course_type = CourseType.objects.create(category=category, name='QA 共班')
        template = CourseTemplate.objects.create(course_type=course_type, name='QA 共班範本', duration_hours=2)
        resort = Resorts.objects.create(client=self.tenant, name='qa-resort')
        shared = SharedCourseClass.objects.create(client=self.tenant, campus=self.campus, template=template,
            resort=resort, date=self.first.date, start_time=time(14), end_time=time(16), status='ready', ability_level='no_exp')
        bookings = []
        for _ in range(2):
            group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
            reservation = Reservation.objects.create(group=group, preferred_coach=self.coach,
                status='manually_assigned', shared_course_class=shared)
            bookings.append(Booking.objects.create(reservation=reservation, date=shared.date,
                start_time=shared.start_time, end_time=shared.end_time, is_scheduled=True))
            Payment.objects.create(reservation_group=group, status='paid')
            seed_completion_evidence(reservation)
        return shared, bookings

    def finish_class(self, *bookings):
        for booking in bookings:
            response = self.coach_api.patch(self.complete_url, {'reservation_id': booking.reservation_id}, format='json')
            self.assertEqual(response.status_code, 200, response.data)

    def test_second_order_of_a_settled_class_can_still_settle_its_own_designation_fee(self):
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', hourly_rate=450, specified_fee=300)
        period = {'coach': self.coach, 'campus': self.campus, 'period_start': self.first.date, 'period_end': self.second.date}
        for finished_before in (0, 1):
            with self.subTest(finished_before=finished_before), transaction.atomic():
                _, bookings = self.shared_class()
                Reservation.objects.filter(pk__in=[row.reservation_id for row in bookings]).update(
                    is_preferred_coach=True, coach_fee=1000)
                self.finish_class(*bookings[:finished_before])
                locked = calculate_payroll_statement(**period) if finished_before else self.statement('confirmed')
                PayrollStatement.objects.filter(pk=locked.pk).update(status='confirmed')
                self.finish_class(*bookings[finished_before:])
                url = self.supplement_url(locked)
                if not finished_before:
                    lesson, = self.finance.get(url).data['data']['bookings']
                    saved = self.finance.post(url, self.supplement(locked, booking_id=lesson['id'], amount=1200,
                        award_keys=[row['key'] for row in lesson['award_options']]), format='json')
                    self.assertEqual(saved.status_code, 201, saved.data)
                left, = self.finance.get(url).data['data']['bookings']
                self.assertEqual((left['id'], left['fees_only'], left['hourly_amount']), (bookings[1].pk, True, None))
                payload = self.supplement(locked, booking_id=left['id'], amount=300, fees_only=True,
                    award_keys=[row['key'] for row in left['award_options']])
                self.assertEqual([self.finance.post(url, payload, format='json').status_code for _ in range(2)], [201, 200])
                self.assertEqual(self.finance.get(url).data['data']['bookings'], [])
                transaction.set_rollback(True)

    def test_a_fee_only_record_does_not_settle_a_lesson_hour(self):
        from Coach.payroll_eligibility import settled_work

        statement = self.statement('paid')
        PayrollCourseSupplement.objects.create(
            source_statement=statement, source_order_id=self.group.pk, booking_id=self.first.pk,
            work_key=f'fees:{self.first.pk}:1', amount=300, note='QA fee audit', verified_by_id=self.finance_user.pk,
            included_awards=[{'key': 'QA-fee', 'kind': 'specified', 'reservation_id': self.reservation.pk, 'amount': 300}],
        )
        self.assertNotIn(self.first.pk, settled_work([self.first], self.tenant.pk)[0])

    def test_records_name_the_lesson_the_order_and_the_verifier(self):
        locked = self.statement('paid')
        self.seal_ready_course()
        self.finance.post(self.supplement_url(locked), self.supplement(locked), format='json')
        record, = self.finance.get(self.supplement_url(locked)).data['data']['records']
        self.assertEqual(record['verified_by'], 'qa-finance')
        self.assertEqual(record['lesson'], {'date': self.first.date, 'start_time': self.first.start_time,
            'name': 'QA 雙板', 'order_number': self.group.order_number or f'訂單 #{self.group.pk}'})

    def test_shared_class_bookings_have_one_payroll_identity(self):
        locked = self.statement('paid')
        shared, bookings = self.shared_class()
        self.finish_class(*bookings)
        replies = [self.finance.post(self.supplement_url(locked), self.supplement(locked, booking_id=booking.pk), format='json')
                   for booking in bookings]
        self.assertEqual([reply.status_code for reply in replies], [201, 200])
        self.assertEqual(replies[0].data['data']['id'], replies[1].data['data']['id'])
        self.assertEqual(PayrollCourseSupplement.objects.get().work_key, f'class:{shared.pk}')


class CourseSupplementConcurrencyTests(LessonWorkflowFixture, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_simultaneous_matching_requests_share_one_record(self):
        locked = self.statement('paid')
        self.seal_ready_course()
        barrier = Barrier(2)

        def submit():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                row, created = verify_course_supplement(source_statement=locked, booking_id=self.first.pk,
                    amount=450, note='QA 財務已核對', actor=self.finance_user)
                return row.pk, created
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(submit) for _ in range(2)]
            receipts = [future.result(timeout=30) for future in futures]
        self.assertEqual(receipts[0][0], receipts[1][0])
        self.assertCountEqual([created for _, created in receipts], [True, False])
        self.assertEqual(PayrollCourseSupplement.objects.count(), 1)
        print(f'[221 MySQL] {self.id()} assertions passed')
