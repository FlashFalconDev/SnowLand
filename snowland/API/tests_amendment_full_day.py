from datetime import time, timedelta
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from API import tests_order_amendment_confirm as fixtures
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Coach.payroll import payroll_hours
from Coursekit.models import CourseCategory, CoursePricing, CourseSession, CourseTemplate, CourseType
from booking.models import Booking, OrderAmendment, Payment, Reservation, ReservationGroup


from booking.tests_pricing_modes import add_pool_coaches


class AmendmentFullDayTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentConfirmTests.setUp(self)
        self.kind = CourseType.objects.create(category=self.template.course_type.category, name='全天5H')
        self.full = CourseTemplate.objects.create(course_type=self.kind, name='全天五小時', duration_hours=5,
            payroll_hours=5, max_capacity=4)
        self.full.resorts.add(self.resort_a)
        self.template.payroll_hours = 3
        self.template.save(update_fields=['payroll_hours'])
        CourseSession.objects.create(template=self.full, start_time=time(9), end_time=time(15))
        price = CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=18000,
            peak_season_surcharge=0, additional_person_fee=1000, max_capacity=4)
        price.templates.add(self.full)
        add_pool_coaches(self.tenant, self.resort_a, self.kind)

    def coach(self, suffix, *, assign=False, full=True):
        user = User.objects.create_user(f'qa-amendment-{suffix}')
        profile = user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        coach = Coach.objects.create(client=self.tenant, user=user, name=f'QA教練 {suffix}',
            languages=['zh'], availability_status='active', schedule_visibility='full')
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        for kind in [self.template.course_type, self.kind] if full else [self.template.course_type]:
            CoachCourseLevel.objects.create(coach=coach, course_type=kind, ability_levels=['no_exp'])
        if assign:
            self.reservation.preferred_coach = coach
            self.reservation.status = 'manually_assigned'
            self.reservation.save()
            self.booking.is_scheduled = True
            self.booking.save(update_fields=['is_scheduled'])
        return coach

    def occupy(self, coach):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a, user=self.manager)
        reservation = Reservation.objects.create(group=group, resort=self.resort_a, preferred_coach=coach,
            scheduling_locked=True, status='manually_assigned')
        Payment.objects.create(reservation_group=group, status='paid')
        return Booking.objects.create(reservation=reservation, date=self.day, start_time=time(12),
            end_time=time(14), is_scheduled=True)

    def specified_coach(self):
        coach = self.coach('specified', assign=True)
        self.reservation.is_preferred_coach = True
        self.reservation.save(update_fields=['is_preferred_coach'])
        return coach

    def draft(self, **changes):
        return {'changes': [{'reservation_id': self.reservation.pk, 'courses': [{
            'booking_id': self.booking.pk, 'template_id': self.full.pk, 'date': str(self.day),
            'start_time': '09:00', 'end_time': '15:00',
        }], **changes}]}

    def quote(self, draft):
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def confirm(self, draft, quote):
        return self.api.post(self.url_confirm, {**draft, 'quote_token': quote['quote_token'],
            'reason': 'QA改全天', 'request_key': str(uuid4()), 'confirmed': True}, format='json')

    def test_options_and_paid_price_and_coach_calendar(self):
        coach = self.coach('original', assign=True)
        options = self.api.get(self.url.replace('amendment-quote/', 'amendment-options/'))
        self.assertEqual(options.status_code, 200)
        templates = {row['id']: row for row in options.data['data']['items'][0]['templates']}
        self.assertEqual(templates[self.full.pk]['course_type_name'], '全天5H')
        self.assertEqual(templates[self.full.pk]['duration_hours'], 5)
        self.assertEqual(templates[self.full.pk]['sessions'], [{'start_time': '09:00', 'end_time': '15:00'}])
        draft = self.draft()
        quote = self.quote(draft)
        self.assertEqual(quote['difference_amount'], 8000)
        self.assertFalse(quote['items'][0]['coach_availability']['blocked'])
        response = self.confirm(draft, quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['status'], 'topup_due')
        self.booking.refresh_from_db()
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(
            (self.booking.start_time, self.booking.end_time, self.booking.course_template_id, self.booking.course_type),
            (time(9), time(15), self.full.pk, self.kind.name),
        )
        self.assertEqual((self.reservation.course_type_id, self.reservation.preferred_coach_id, self.payment.status),
                         (self.kind.pk, coach.pk, 'paid'))
        view = APIClient()
        view.force_authenticate(coach.user)
        calendar = view.get('/api/admin/snowland/coach/my-calendar/', {'start': str(self.day), 'end': str(self.day)})
        self.assertEqual(calendar.status_code, 200, calendar.data)
        rows = calendar.data['data']['list']
        self.assertEqual([(row['start_time'][:5], row['end_time'][:5]) for row in rows], [('09:00', '15:00')])

    def test_editor_options_use_each_template_category_including_original_lessons(self):
        category = self.template.course_type.category
        other_category = CourseCategory.objects.create(client=self.tenant, name='另測板類', service_type='ski')
        other_type = CourseType.objects.create(category=other_category, name=self.template.course_type.name)
        other_template = CourseTemplate.objects.create(
            name=self.template.name, duration_hours=self.template.duration_hours, course_type=other_type,
        )
        self.booking.course_template = other_template
        self.booking.save(update_fields=['course_template'])
        legacy = Booking.objects.create(reservation=self.reservation, date=self.day + timedelta(days=1),
                                        start_time=time(9), end_time=time(12))
        options = self.api.get(self.url.replace('amendment-quote/', 'amendment-options/'))
        self.assertEqual(options.status_code, 200, options.data)
        item = options.data['data']['items'][0]
        templates = {row['id']: row for row in item['templates']}
        for template, expected in ((self.template, category), (other_template, other_category)):
            self.assertEqual(templates[template.pk]['course_category_id'], expected.pk)
            self.assertEqual(templates[template.pk]['course_category_name'], expected.name)
        courses = {row['booking_id']: row for row in item['courses']}
        for booking, template, expected in ((self.booking, other_template, other_category),
                                            (legacy, self.template, category)):
            self.assertEqual(courses[booking.pk]['template_id'], template.pk)
            self.assertEqual(courses[booking.pk]['template_name'], template.name)
            self.assertEqual(courses[booking.pk]['template_duration_hours'], template.duration_hours)
            self.assertEqual(courses[booking.pk]['course_category_id'], expected.pk)
            self.assertEqual(courses[booking.pk]['course_category_name'], expected.name)

    def test_conflict_lists_qualified_alternates_and_requires_choice(self):
        original = self.coach('original', assign=True)
        alternate = self.coach('alternate')
        self.coach('half-only', full=False)
        leave = self.coach('leave')
        CoachLeaveRequest.objects.create(coach=leave, start_date=self.day, end_date=self.day, status='approved', reason='QA')
        occupied = self.occupy(original)
        draft = self.draft()
        quote = self.quote(draft)
        review = quote['items'][0]['coach_availability']
        self.assertTrue(review['blocked'])
        self.assertIn('衝突', review['message'])
        self.assertEqual(review['candidates'], [{'id': alternate.pk, 'name': alternate.name}])
        self.assertEqual(self.confirm(draft, quote).status_code, 409)

        chosen = self.draft(replacement_coach_id=alternate.pk)
        quote = self.quote(chosen)
        self.assertFalse(quote['items'][0]['coach_availability']['blocked'])
        self.assertEqual(quote['difference_amount'], 8000)
        response = self.confirm(chosen, quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()
        occupied.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, alternate.pk)
        self.assertFalse(self.reservation.is_preferred_coach)
        self.assertTrue(occupied.is_scheduled)

    def test_conflict_with_no_alternate_blocks_save(self):
        self.occupy(self.coach('original', assign=True))
        draft = self.draft()
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_availability']['message'], '該時段無教練可排')
        self.assertEqual(self.confirm(draft, quote).status_code, 409)
        self.assertFalse(OrderAmendment.objects.exists())

    def test_rechecks_selected_coach_after_quote(self):
        self.occupy(self.coach('original', assign=True))
        alternate = self.coach('alternate')
        draft = self.draft(replacement_coach_id=alternate.pk)
        quote = self.quote(draft)
        self.occupy(alternate)
        self.assertEqual(self.confirm(draft, quote).status_code, 409)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.end_time, time(12))
        self.assertFalse(OrderAmendment.objects.exists())

    def test_removing_specification_keeps_available_coach_on_same_type_six_hour_upgrade(self):
        original = self.specified_coach()
        self.full.course_type = self.template.course_type
        self.full.duration_hours = 6
        self.full.save(update_fields=['course_type', 'duration_hours'])
        draft = self.draft(is_preferred_coach=False, preferred_coach_id=None)
        quote = self.quote(draft)
        self.assertFalse(quote['items'][0]['coach_availability']['blocked'])
        response = self.confirm(draft, quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertFalse(self.reservation.is_preferred_coach)
        self.assertEqual(self.reservation.preferred_coach_id, original.pk)
        self.assertTrue(self.booking.is_scheduled)
        self.assertEqual((self.booking.course_template_id, self.booking.end_time), (self.full.pk, time(15)))

    def test_removing_specification_allows_alternate_when_original_coach_conflicts(self):
        original = self.specified_coach()
        alternate = self.coach('alternate')
        self.occupy(original)
        change = {'is_preferred_coach': False, 'preferred_coach_id': None}
        draft = self.draft(**change)
        quote = self.quote(draft)
        availability = quote['items'][0]['coach_availability']
        self.assertTrue(availability['blocked'])
        self.assertEqual(availability['candidates'], [{'id': alternate.pk, 'name': alternate.name}])
        self.assertEqual(self.confirm(draft, quote).status_code, 409)

        draft = self.draft(**change, replacement_coach_id=alternate.pk)
        response = self.confirm(draft, self.quote(draft))
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()
        self.assertFalse(self.reservation.is_preferred_coach)
        self.assertEqual(self.reservation.preferred_coach_id, alternate.pk)

    def test_removing_specification_keeps_previewed_coach_for_order_without_campus(self):
        self.group.campus = None
        self.group.save(update_fields=['campus'])
        original = self.specified_coach()
        draft = self.draft(is_preferred_coach=False, preferred_coach_id=None)
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_availability']['retained_coach_id'], original.pk)

        response = self.confirm(draft, quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertFalse(self.reservation.is_preferred_coach)
        self.assertEqual(self.reservation.preferred_coach_id, original.pk)
        self.assertEqual(self.booking.course_template_id, self.full.pk)
        self.assertTrue(self.booking.is_scheduled)

    def test_removing_specification_blocks_confirmation_if_coach_loses_order_campus(self):
        original = self.specified_coach()
        draft = self.draft(is_preferred_coach=False, preferred_coach_id=None)
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_availability']['retained_coach_id'], original.pk)
        original.campuses.remove(self.campus_a)

        self.assertEqual(self.confirm(draft, quote).status_code, 409)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertEqual(self.booking.end_time, time(12))

    def test_removing_specification_blocks_save_when_no_coach_is_available(self):
        original = self.specified_coach()
        self.occupy(original)
        draft = self.draft(is_preferred_coach=False, preferred_coach_id=None)
        quote = self.quote(draft)
        availability = quote['items'][0]['coach_availability']
        self.assertTrue(availability['blocked'])
        self.assertEqual(availability['candidates'], [])
        self.assertEqual(self.confirm(draft, quote).status_code, 409)
        self.reservation.refresh_from_db()
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertEqual(self.reservation.preferred_coach_id, original.pk)

    def test_locked_time_edit_keeps_original_coach_and_blocks_replacement(self):
        original = self.coach('locked', assign=True)
        alternate = self.coach('alternate')
        self.reservation.scheduling_locked = True
        self.reservation.save(update_fields=['scheduling_locked'])
        draft = self.draft()
        self.assertFalse(self.quote(draft)['items'][0]['coach_availability']['blocked'])
        self.occupy(original)
        chosen = self.draft(replacement_coach_id=alternate.pk)
        quote = self.quote(chosen)
        self.assertIn('鎖定排課', quote['items'][0]['coach_availability']['message'])
        self.assertEqual(quote['items'][0]['coach_availability']['candidates'], [])
        self.assertEqual(self.confirm(chosen, quote).status_code, 409)
        self.reservation.refresh_from_db()
        self.assertTrue(self.reservation.scheduling_locked)
        self.assertEqual(self.reservation.preferred_coach_id, original.pk)

    def test_unassigned_unpaid_upgrade_changes_payable(self):
        self.payment.status = 'unpaid'
        self.payment.save(update_fields=['status'])
        draft = self.draft()
        quote = self.quote(draft)
        self.assertIn('尚未指派教練', quote['items'][0]['coach_availability']['message'])
        response = self.confirm(draft, quote)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['status'], 'included_in_order')
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.payment_amount, 17500)
        self.assertIsNone(self.reservation.preferred_coach_id)

    def test_only_active_templates_for_current_resort_tenant_and_service_are_selectable(self):
        other = CourseType.objects.create(category=CourseCategory.objects.create(client=self.other_tenant, name='QA'), name='QA')
        external = CourseTemplate.objects.create(course_type=other, name='跨租戶', duration_hours=5)
        other_resort = CourseTemplate.objects.create(course_type=self.kind, name='其他雪場', duration_hours=5)
        other_resort.resorts.add(self.resort_b)
        inactive = CourseTemplate.objects.create(course_type=self.kind, name='停用', duration_hours=5, is_active=False)
        photo_kind = CourseType.objects.create(category=CourseCategory.objects.create(
            client=self.tenant, name='攝影', service_type=CourseCategory.SERVICE_TYPE_PHOTO), name='外拍')
        photo = CourseTemplate.objects.create(course_type=photo_kind, name='雪地攝影', duration_hours=6, max_capacity=4)
        photo.resorts.add(self.resort_a)
        self.pricing.templates.add(photo)
        options = self.api.get(self.url.replace('amendment-quote/', 'amendment-options/'))
        ids = {row['id'] for row in options.data['data']['items'][0]['templates']}
        self.assertIn(self.full.pk, ids)
        for template in (external, other_resort, inactive, photo):
            with self.subTest(template=template.name):
                self.assertNotIn(template.pk, ids)
                draft = self.draft()
                draft['changes'][0]['courses'][0]['template_id'] = template.pk
                self.assertEqual(self.api.post(self.url, draft, format='json').status_code, 400)

    def test_only_selected_lesson_changes_type_and_payroll_hours(self):
        self.coach('mixed', assign=True)
        other = Booking.objects.create(reservation=self.reservation, date=self.day + timedelta(days=1),
            start_time=time(9), end_time=time(12), course_template=self.template, is_scheduled=True)
        self.reservation.course_fee = 20000
        self.reservation.save()
        draft = self.draft()
        draft['changes'][0]['courses'].append({'booking_id': other.pk, 'template_id': self.template.pk,
            'date': str(other.date), 'start_time': '09:00', 'end_time': '12:00'})
        quote = self.quote(draft)
        self.assertEqual(quote['difference_amount'], 8000)
        response = self.confirm(draft, quote)
        self.assertEqual(response.status_code, 201, response.data)
        other.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((other.course_template_id, other.course_type, payroll_hours(other)),
                         (self.template.pk, self.template.course_type.name, 3))
        self.assertEqual((self.booking.course_template_id, payroll_hours(self.booking)), (self.full.pk, 5))
