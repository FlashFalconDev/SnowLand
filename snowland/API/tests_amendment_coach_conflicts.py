import json
from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from API import tests_order_amendment_resorts as fixtures
from API.order_amendment_coach_conflicts import logger
from Coach.models import CoachLeaveRequest
from Coursekit.models import CourseTemplate
from Resorts.models import ResortFee
from booking.models import MemberDetail, StaffBookingLink, StaffLinkCapacityHold


LOGGER = 'API.order_amendment_coach_conflicts'


class AmendmentCoachConflictTests(TestCase):
    draft = fixtures.OrderAmendmentResortTests.draft
    preview = fixtures.OrderAmendmentResortTests.preview
    confirm = fixtures.OrderAmendmentResortTests.confirm
    coach = fixtures.OrderAmendmentResortTests.coach
    competing_booking = fixtures.OrderAmendmentResortTests.competing_booking
    assert_unchanged = fixtures.OrderAmendmentResortTests.assert_unchanged

    def setUp(self):
        fixtures.OrderAmendmentResortTests.setUp(self)
        for resort in (self.resort_a, self.target):
            ResortFee.objects.create(resort=resort, fee_type='coach_general', price=700)

    def assert_block_log(self, logs, phase, coach, details):
        self.assertEqual(len(logs.records), 1)
        event, data = logs.records[0].getMessage().split(' ', 1)
        self.assertEqual(event, 'order_amendment_coach_blocked')
        record = json.loads(data)
        self.assertIsNotNone(datetime.fromisoformat(record.pop('occurred_at')).utcoffset())
        self.assertEqual(record, {
            'phase': phase, 'actor_id': self.superuser.pk, 'order_id': self.group.pk,
            'blocked_coaches': [{'coach_id': coach.pk, 'lessons': details}],
        })

    def approved_leave(self, coach, day):
        CoachLeaveRequest.objects.create(
            coach=coach, start_date=day, end_date=day, status='approved', reason='QA未公開請假原因',
        )

    def test_same_resort_preview_reports_only_affected_lessons_and_safe_categories(self):
        coach = self.coach(self.resort_a)
        another = self.competing_booking(self.resort_a, coach)
        MemberDetail.objects.create(reservation=another.reservation, insurance_data={'full_name': 'QA其他客人姓名'})
        same_order = self.competing_booking(self.resort_a, coach)
        same_order.reservation.group = self.group
        same_order.reservation.save(update_fields=['group'])
        second_day = self.day + timedelta(days=1)
        self.approved_leave(coach, second_day)
        expires = timezone.now() + timedelta(hours=1)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus_a, created_by=self.superuser, expires_at=expires,
            cart_snapshot=[{'coach': coach.pk, 'resort': self.resort_a.name, 'courses': [{
                'courseTemplateId': self.template.pk, 'date': str(self.day),
                'timeSlotStart': '09:00', 'timeSlotEnd': '12:00',
            }]}],
        )
        StaffLinkCapacityHold.objects.create(
            client=self.tenant, staff_link=link, course_template=self.template, resort=self.resort_a, date=self.day,
            start_time=time(9), end_time=time(12), expires_at=expires,
        )
        draft = self.draft(resort_id=self.resort_a.pk, is_preferred_coach=True, preferred_coach_id=coach.pk)
        courses = draft['changes'][0]['courses']
        courses[0].update(start_time='10:00', end_time='13:00')
        courses.append({**courses[0], 'booking_id': None, 'date': str(second_day)})
        courses.append({**courses[0], 'booking_id': None, 'date': str(second_day + timedelta(days=1))})
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            quote = self.preview(draft)
        availability = quote['items'][0]['coach_availability']
        self.assertTrue(availability['blocked'])
        expected = [
            {'lesson_number': number, 'date': day, 'start_time': '10:00:00', 'end_time': '13:00:00',
             'reason_codes': reasons}
            for number, day, reasons in [
                (1, str(self.day), ['other_booking', 'same_order_booking', 'staff_link_hold']),
                (2, str(second_day), ['on_leave']),
            ]
        ]
        self.assertEqual(availability['coach_conflicts'], expected)
        self.assert_block_log(logs, 'preview', coach, expected)
        self.assertNotIn('QA其他客人姓名', str(quote))
        self.assertNotIn('QA未公開請假原因', str(quote))
        self.assert_unchanged()

    def test_same_resort_preview_names_coach_and_only_dates_outside_employment(self):
        coach = self.coach(self.resort_a)
        coach.employment_end = self.day
        coach.save(update_fields=['employment_end'])
        alternate = self.coach(self.resort_a)
        draft = self.draft(resort_id=self.resort_a.pk, is_preferred_coach=True, preferred_coach_id=coach.pk)
        courses = draft['changes'][0]['courses']
        outside = str(self.day + timedelta(days=1))
        courses.append({**courses[0], 'booking_id': None, 'date': outside})
        availability = self.preview(draft)['items'][0]['coach_availability']
        self.assertTrue(availability['blocked'])
        self.assertIn(coach.name, availability['message'])
        self.assertIn(outside, availability['message'])
        self.assertNotIn(str(self.day), availability['message'])
        self.assertIn('改選教練', availability['message'])
        self.assertEqual(availability['candidates'], [{'id': alternate.pk, 'name': alternate.name}])
        self.assertEqual(availability['coach_conflicts'], [{
            'lesson_number': 2, 'date': outside, 'start_time': '09:00:00',
            'end_time': '12:00:00', 'reason_codes': ['outside_employment'],
        }])

    def test_people_change_warns_about_departed_designated_coach_only_for_unassigned_lesson(self):
        coach = self.coach(self.resort_a)
        coach.employment_end = self.day - timedelta(days=1)
        coach.save(update_fields=['employment_end'])
        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = coach
        self.reservation.save(update_fields=['is_preferred_coach', 'preferred_coach'])
        self.booking.is_scheduled = False
        self.booking.save(update_fields=['is_scheduled'])
        draft = self.draft(resort_id=self.resort_a.pk, is_preferred_coach=True, preferred_coach_id=coach.pk)

        availability = self.preview(draft)['items'][0]['coach_availability']
        self.assertTrue(availability['blocked'])
        self.assertIn(coach.name, availability['message'])
        self.assertIn(str(self.day), availability['message'])
        self.assertIn('改為不指定', availability['message'])
        self.assertEqual(availability['coach_conflicts'][0]['reason_codes'], ['outside_employment'])

        self.booking.is_scheduled = True
        self.booking.save(update_fields=['is_scheduled'])
        self.assertIsNone(self.preview(draft)['items'][0]['coach_availability'])

    def test_amendment_editor_includes_employment_dates_for_the_designated_coach(self):
        coach = self.coach(self.resort_a)
        coach.employment_end = self.day - timedelta(days=1)
        coach.save(update_fields=['employment_end'])
        response = self.api.get(self.url.replace('amendment-quote/', 'amendment-options/'))
        self.assertEqual(response.status_code, 200, response.data)
        options = response.data['data']['items'][0]['coaches']
        option = next(item for item in options if item['id'] == coach.pk)
        self.assertIsNone(option['employment_start'])
        self.assertEqual(str(option['employment_end']), str(coach.employment_end))

    def test_cross_resort_preview_and_confirmation_report_new_leave(self):
        coach = self.coach(self.target)
        draft = self.draft(reprice_resort=True, is_preferred_coach=True, preferred_coach_id=coach.pk)
        with self.assertNoLogs(LOGGER, 'WARNING'):
            quote = self.preview(draft)
        self.approved_leave(coach, self.day)
        expected = [{
            'lesson_number': 1, 'date': str(self.day), 'start_time': '09:00:00',
            'end_time': '12:00:00', 'reason_codes': ['on_leave'],
        }]
        for phase in ('confirm', 'preview'):
            with self.subTest(phase=phase), self.assertLogs(LOGGER, 'WARNING') as logs:
                response = self.confirm(draft, quote) if phase == 'confirm' else self.api.post(self.url, draft, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['coach_conflicts'], expected)
                self.assertNotIn('QA未公開請假原因', str(response.data))
            self.assert_block_log(logs, phase, coach, expected)
        self.assert_unchanged()

    def test_same_resort_confirmation_logs_conflict_after_rollback(self):
        coach = self.coach(self.resort_a)
        draft = self.draft(resort_id=self.resort_a.pk, is_preferred_coach=True, preferred_coach_id=coach.pk)
        quote = self.preview(draft)
        self.competing_booking(self.resort_a, coach)

        rollback_boundary = len(connection.savepoint_ids)
        log_savepoints = []

        def record_boundary(*args):
            log_savepoints.append(len(connection.savepoint_ids))
            original_warning(*args)

        original_warning = logger.warning
        with self.assertLogs(LOGGER, 'WARNING') as logs, patch.object(logger, 'warning', side_effect=record_boundary):
            response = self.confirm(draft, quote)
        self.assertEqual(response.status_code, 409, response.data)
        expected = [{
            'lesson_number': 1, 'date': str(self.day), 'start_time': '09:00:00',
            'end_time': '12:00:00', 'reason_codes': ['other_booking'],
        }]
        self.assertEqual(response.data['coach_conflicts'], expected)
        self.assertEqual(log_savepoints, [rollback_boundary])
        self.assert_block_log(logs, 'confirm', coach, expected)
        self.assert_unchanged()

    def test_overlap_retains_validation_status_and_identifies_later_lessons(self):
        coach = self.coach(self.resort_a)
        draft = self.draft(resort_id=self.resort_a.pk, is_preferred_coach=True, preferred_coach_id=coach.pk)
        courses = draft['changes'][0]['courses']
        longer = CourseTemplate.objects.create(
            course_type=self.template.course_type, name='QA 長堂次', duration_hours=8, max_capacity=4,
        )
        for start, end in [('09:00', '12:00'), ('12:00', '15:00')]:
            courses.append({**courses[0], 'booking_id': None, 'start_time': start, 'end_time': end})
        courses[0].update(template_id=longer.pk, start_time='08:00', end_time='16:00')
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['changes'], '同一組的上課時段不可重疊')
        expected = [{
            'lesson_number': number, 'date': str(self.day), 'start_time': start,
            'end_time': end, 'reason_codes': ['overlapping_lessons'],
        } for number, start, end in [(2, '09:00:00', '12:00:00'), (3, '12:00:00', '15:00:00')]]
        self.assertEqual(response.data['coach_conflicts'], expected)
        self.assert_block_log(logs, 'preview', coach, expected)
        self.assert_unchanged()
