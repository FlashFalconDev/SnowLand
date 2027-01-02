from datetime import time, timedelta
from unittest.mock import patch

from django import forms
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach, PayrollLine, PayrollStatement
from Control.models import TenantStaffMembership
from Resorts.models import Campus
from booking.admin import lock_reservations
from booking.models import Booking, CourseEvaluation, MemberDetail, Reservation, ReservationGroup


class AdminPayrollCompletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = Client.objects.create(name='QA Payroll School', internal_code='qa-payroll-school')
        cls.campus = Campus.objects.create(client=cls.school, name='QA Campus', code='qa')
        cls.operator = User.objects.create_superuser('qa-payroll-platform')
        cls.hq = User.objects.create_user('qa-payroll-hq')
        TenantStaffMembership.objects.create(
            user=cls.hq, client=cls.school, role='hq_admin', is_manager=True, all_campuses=True,
            admin_permissions=['payroll_statements'],
        )
        cls.coach = Coach.objects.create(client=cls.school, name='QA Coach')
        cls.order = ReservationGroup.objects.create(client=cls.school, campus=cls.campus, name='QA Order')
        cls.course = Reservation.objects.create(group=cls.order, preferred_coach=cls.coach, status='completed')
        cls.other_course = Reservation.objects.create(group=cls.order, preferred_coach=cls.coach, status='manually_assigned')
        cls.day = timezone.localdate() - timedelta(days=2)
        cls.lesson = Booking.objects.create(
            reservation=cls.course, date=cls.day, course_type='ski', course_name='QA Lesson', start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        cls.second_lesson = Booking.objects.create(
            reservation=cls.course, date=cls.day, course_type='ski', course_name='QA Lesson', start_time=time(13), end_time=time(15), is_scheduled=True,
        )
        place = MemberDetail.objects.create(reservation=cls.course)
        cls.evaluation = CourseEvaluation.objects.create(
            booking=cls.second_lesson, member=place, coach=cls.coach, completed_at=timezone.now(),
        )
        cls.statement = PayrollStatement.objects.create(
            coach=cls.coach, campus=cls.campus, period_start=cls.day, period_end=cls.day,
            status='review', confirmation_deadline=timezone.localdate() + timedelta(days=3),
        )
        cls.line = PayrollLine.objects.create(
            statement=cls.statement, booking=cls.second_lesson, line_type='specified', total_amount=500,
        )

    def setUp(self):
        self.client.force_login(self.operator)
        self.course_url = reverse('admin:booking_reservation_change', args=[self.course.pk])
        self.group_url = reverse('admin:booking_reservationgroup_change', args=[self.order.pk])
        self.lesson_url = reverse('admin:booking_booking_change', args=[self.second_lesson.pk])

    def form_data(self, bound_form):
        data = {}
        for item in bound_form:
            value = item.value()
            if isinstance(item.field.widget, forms.FileInput) or value is None:
                continue
            data[item.html_name] = value
            if item.field.show_hidden_initial:
                data[item.html_initial_name] = value
        return data

    def change(self, url, **changes):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        data = self.form_data(response.context['adminform'].form)
        return self.client.post(url, {**data, **changes, '_save': '1'})

    def assert_reopen_blocked(self, response):
        self.assertContains(response, '請先退回這張薪資單')
        self.course.refresh_from_db()
        self.assertEqual(self.course.status, 'completed')
        self.assertEqual(PayrollLine.all_objects.filter(statement=self.statement, line_type='specified').count(), 1)

    def test_direct_change_rejects_all_locked_statement_states(self):
        for status, archived in (('review', False), ('confirmed', False), ('paid', False), ('draft', True)):
            with self.subTest(status=status, archived=archived):
                PayrollStatement.all_objects.filter(pk=self.statement.pk).update(status=status, is_deleted=archived)
                PayrollLine.all_objects.filter(pk=self.line.pk).update(is_deleted=archived)
                response = self.change(self.course_url, status='manually_assigned')
                self.assert_reopen_blocked(response)
                if archived:
                    self.assertContains(response, '若薪資單已封存，請先還原。')

    def test_form_opened_before_publication_rechecks_payroll_at_save(self):
        PayrollStatement.objects.filter(pk=self.statement.pk).update(status='draft')
        page = self.client.get(self.course_url)
        data = self.form_data(page.context['adminform'].form)
        PayrollStatement.objects.filter(pk=self.statement.pk).update(status='review')
        response = self.client.post(self.course_url, {**data, 'status': 'manually_assigned', '_save': '1'})
        self.assert_reopen_blocked(response)

    def test_group_inline_rejects_reopening_a_course_with_a_payroll_line(self):
        page = self.client.get(self.group_url)
        self.assertEqual(page.status_code, 200)
        data = self.form_data(page.context['adminform'].form)
        formset = page.context['inline_admin_formsets'][0].formset
        data.update(self.form_data(formset.management_form))
        for form in formset.forms:
            data.update(self.form_data(form))
            if form.instance.pk == self.course.pk:
                data[f'{form.prefix}-status'] = 'manually_assigned'
        self.assert_reopen_blocked(self.client.post(self.group_url, {**data, '_save': '1'}))

    def test_lesson_cannot_move_into_an_uncompleted_course(self):
        self.assert_reopen_blocked(self.change(self.lesson_url, reservation=self.other_course.pk))
        self.second_lesson.refresh_from_db()
        self.assertEqual(self.second_lesson.reservation_id, self.course.pk)

    def test_settled_lesson_cannot_move_into_another_completed_course(self):
        Reservation.objects.filter(pk=self.other_course.pk).update(status='completed')
        self.assert_reopen_blocked(self.change(self.lesson_url, reservation=self.other_course.pk))
        self.second_lesson.refresh_from_db()
        self.assertEqual(self.second_lesson.reservation_id, self.course.pk)

    def test_completion_recorded_after_the_row_was_read_is_not_overwritten(self):
        Reservation.objects.filter(pk=self.course.pk).update(status='manually_assigned')
        original_people = self.course.number_of_people

        def finish_then_lock(rows, extra_groups=()):
            Reservation.objects.filter(pk=self.course.pk).update(status='completed')
            return lock_reservations(rows, extra_groups)

        with patch('booking.admin.lock_reservations', side_effect=finish_then_lock):
            response = self.change(self.course_url, number_of_people=original_people + 1)

        self.assert_reopen_blocked(response)
        self.assertEqual(self.course.number_of_people, original_people)

    def test_lesson_without_a_payroll_line_can_use_the_existing_move_form(self):
        url = reverse('admin:booking_booking_change', args=[self.lesson.pk])
        response = self.change(url, reservation=self.other_course.pk)
        self.assertEqual(response.status_code, 302, response.context and response.context['errors'])
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.reservation_id, self.other_course.pk)

    def test_list_stays_view_only_and_completion_evidence_cannot_be_cleared(self):
        for model, pk in (('reservationgroup', self.order.pk), ('reservation', self.course.pk),
                          ('booking', self.second_lesson.pk), ('courseevaluation', self.evaluation.pk)):
            with self.subTest(model=model):
                listing = reverse(f'admin:booking_{model}_changelist')
                page = self.client.get(listing)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context['action_form'], None)
                self.assertFalse(page.context['cl'].list_editable)
                response = self.client.post(listing, {'action': 'delete_selected', '_selected_action': [pk]})
                self.assertIn(response.status_code, (200, 302))
                response = self.client.post(listing, {
                    '_save': '1', 'form-TOTAL_FORMS': '1', 'form-INITIAL_FORMS': '1',
                    'form-0-id': pk, 'form-0-status': 'manually_assigned', 'form-0-completed_at': '',
                })
                self.assertIn(response.status_code, (200, 302))

        evidence = reverse('admin:booking_courseevaluation_change', args=[self.evaluation.pk])
        self.assertEqual(self.client.get(evidence).status_code, 200)
        self.assertEqual(self.client.post(evidence, {'completed_at_0': '', 'completed_at_1': '', '_save': '1'}).status_code, 403)
        self.evaluation.refresh_from_db()
        self.assertIsNotNone(self.evaluation.completed_at)
        self.course.refresh_from_db()
        self.assertEqual(self.course.status, 'completed')

    def test_live_draft_allows_reopening(self):
        PayrollStatement.objects.filter(pk=self.statement.pk).update(status='draft')
        self.assertEqual(self.change(self.course_url, status='manually_assigned').status_code, 302)
        self.course.refresh_from_db()
        self.assertEqual(self.course.status, 'manually_assigned')

    def test_headquarters_withdrawal_unlocks_normal_correction(self):
        api = APIClient()
        api.force_authenticate(self.hq)
        url = f'/api/admin/{self.school.internal_code}/payroll-statements/{self.statement.pk}/withdraw/'
        response = api.post(url, {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.statement.refresh_from_db()
        self.assertEqual(self.statement.status, 'draft')
        self.assertEqual(self.change(self.course_url, status='manually_assigned').status_code, 302)
        self.course.refresh_from_db()
        self.assertEqual(self.course.status, 'manually_assigned')
