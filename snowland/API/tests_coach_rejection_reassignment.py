from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Resorts.models import Campus
from booking.models import Booking, OrderAmendment, Payment, Reservation, ReservationGroup
from booking.operations import record_order_revision


class CoachRejectionReassignmentTests(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.reservation.status = 'pending_coach_confirmation'
        self.reservation.save()
        self.coach.availability_status = 'passive'
        self.coach.save()
        profile = self.coach_user.userprofile
        profile.is_coach = True
        profile.save()
        self.day = timezone.localdate() + timedelta(days=2)
        self.booking_1.date = self.day
        self.booking_1.save()
        self.booking_2.date = self.day + timedelta(days=1)
        self.booking_2.save()
        Payment.objects.create(reservation_group=self.group, status='paid')
        self.api = APIClient()
        self.api.force_authenticate(self.coach_user)
        self.url = f'/api/admin/snowland/coach/confirm/{self.reservation.pk}/'

    def alternative(self, status='active'):
        coach = Coach.objects.create(client=self.client_tenant, name='QA替代教練', languages=['zh'], availability_status=status)
        coach.campuses.add(self.campus)
        CoachResort.objects.create(coach=coach, resort=self.resort)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.course_type,
            ability_levels=['level6'], price_level='Lv1')
        return coach

    def reject(self):
        result = self.api.post(self.url, {'action': 'reject'}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.reservation.refresh_from_db()
        self.assertTrue(self.reservation.rejected_coaches.filter(pk=self.coach.pk).exists())
        self.assertNotIn('True', result.data['msg'])
        self.assertNotIn('False', result.data['msg'])
        return result

    def set_negotiated_price(self, *, paid=True):
        self.reservation.is_preferred_coach = True
        self.reservation.course_fee = 8500
        self.reservation.coach_fee = 1000
        self.reservation.discount_amount = 0
        self.reservation.total_fee = 9500
        self.reservation.payment_amount = 9000
        self.reservation.save(recalculate_fees=False)
        self.payment = self.group.payments.get()
        self.payment.status = 'paid' if paid else 'unpaid'
        self.payment.DataJSON = {'amount': 8000} if paid else {}
        self.payment.save(update_fields=['status', 'DataJSON'])
        if paid:
            revision = record_order_revision(self.group, reason='QA 議價', previous_total=8000)
            OrderAmendment.objects.create(
                group=self.group, revision=revision, request_key=uuid4(), request_fingerprint='qa-agreed-price',
                reason='QA 議價', previous_total=8000, new_total=9000, difference_amount=1000,
                balance_amount=1000, status='topup_due',
            )

    def assert_negotiated_price(self, *, paid=True):
        self.reservation.refresh_from_db()
        self.assertEqual(
            (self.reservation.course_fee, self.reservation.coach_fee, self.reservation.total_fee,
             self.reservation.payment_amount),
            (8500, 1000, 9500, 9000),
        )
        payment = self.group.payments.get()
        self.assertEqual(payment.pk, self.payment.pk)
        self.assertEqual((payment.status, payment.DataJSON), ('paid', {'amount': 8000}) if paid else ('unpaid', {}))
        self.assertEqual(
            list(self.group.amendments.values_list('new_total', 'difference_amount', 'balance_amount', 'status')),
            [(9000, 1000, 1000, 'topup_due')] if paid else [],
        )

    def test_unpaid_negotiated_price_survives_rejection_and_automatic_reassignment(self):
        self.set_negotiated_price(paid=False)
        replacement = self.alternative('passive')
        replacement.user = User.objects.create_user('qa-passive-replacement')
        replacement.save(update_fields=['user'])
        profile = replacement.user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        self.reject()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assertEqual(self.reservation.status, 'pending_coach_confirmation')
        self.assert_negotiated_price(paid=False)

        self.api.force_authenticate(replacement.user)
        self.assertEqual(self.api.post(self.url, {'action': 'accept'}, format='json').status_code, 200)
        self.assert_negotiated_price(paid=False)
        self.assertEqual(self.reservation.status, 'manually_assigned')

    def test_paid_negotiated_price_survives_rejection_and_manual_reassignment(self):
        self.set_negotiated_price()
        self.manually_reassigned_course()
        self.assert_negotiated_price()
        self.assertEqual(self.group.revisions.latest('version').difference_amount, 0)

    def test_paid_negotiated_price_survives_legacy_leave_approval_and_reassignment(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        leave = CoachLeaveRequest.objects.create(coach=self.coach, start_date=self.day, end_date=self.day, reason='QA')
        leave.affected_reservations.add(self.reservation)
        self.login_manager()
        response = self.client.post(reverse('control:leave_review'), {
            'request_id': leave.pk, 'action': 'approve',
        }, content_type='application/json')
        self.assertTrue(response.json()['success'], response.json())
        leave.refresh_from_db()
        self.assertEqual(leave.status, 'approved')
        self.assert_negotiated_price()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)

    def login_manager(self):
        manager = User.objects.create_superuser('qa-reassign-manager', 'qa-reassign@example.test', 'QA-only')
        profile = manager.userprofile
        profile.is_manager = True
        profile.save(update_fields=['is_manager'])
        self.client.force_login(manager)

    def test_paid_negotiated_price_survives_legacy_rejection(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.coach_user.is_superuser = True
        self.coach_user.save(update_fields=['is_superuser'])
        self.client.force_login(self.coach_user)
        response = self.client.post(reverse('control:coach_confirm_course'), {
            'reservation_id': self.reservation.pk, 'action': 'reject',
        }, content_type='application/json')
        self.assertTrue(response.json()['success'], response.json())
        self.assert_negotiated_price()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)

    def test_paid_negotiated_price_survives_legacy_manual_assignment(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.login_manager()
        response = self.client.post(reverse('control:all_course_permission'), {
            'id': self.group.pk, 'action': 'save',
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': replacement.pk}],
        }, content_type='application/json')
        self.assertEqual(response.json()['code'], 100, response.json())
        self.assert_negotiated_price()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)

    def admin_form_data(self, form):
        data = {}
        for item in form:
            value = item.value()
            if isinstance(item.field.widget, forms.FileInput) or value is None:
                continue
            data[item.html_name] = value
            if item.field.show_hidden_initial:
                data[item.html_initial_name] = value
        return data

    def test_paid_negotiated_price_survives_django_admin_inline_assignment(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.login_manager()
        url = reverse('admin:booking_reservationgroup_change', args=[self.group.pk])
        response = self.client.get(url)
        formset = response.context['inline_admin_formsets'][0].formset
        data = self.admin_form_data(response.context['adminform'].form)
        for inline in [formset.management_form, *formset.forms]:
            data.update(self.admin_form_data(inline))
        data[f'{formset.forms[0].prefix}-preferred_coach'] = replacement.pk
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assert_negotiated_price()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)

    def test_django_admin_assignment_preserves_price_and_fee_edit_recalculates(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.login_manager()
        url = reverse('admin:booking_reservation_change', args=[self.reservation.pk])
        form = self.client.get(url).context['adminform'].form
        data = self.admin_form_data(form)
        data['preferred_coach'] = replacement.pk
        self.assertEqual(type(form)(data=data, instance=self.reservation).changed_data, ['preferred_coach'])
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assert_negotiated_price()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)

        data['course_fee'] = 9000
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.payment_amount, 10000)

    def test_real_reject_reassigns_all_lessons_to_available_alternative(self):
        coach = self.alternative()
        result = self.reject()
        self.assertEqual(self.reservation.preferred_coach_id, coach.pk)
        self.assertEqual(self.reservation.status, 'auto_assigned')
        self.assertEqual(self.reservation.payment_amount, 10000)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=False).exists())
        self.assertIn('重新安排', result.data['msg'])
        self.assertEqual(self.api.get('/api/admin/snowland/coach/pending/').data['data']['list'], [])

    def test_passive_alternative_gets_pending_confirmation_not_false_acceptance(self):
        coach = self.alternative('passive')
        result = self.reject()
        self.assertEqual(self.reservation.preferred_coach_id, coach.pk)
        self.assertEqual(self.reservation.status, 'pending_coach_confirmation')
        self.assertIn('等待', result.data['msg'])

    def test_no_alternative_leaves_rejection_saved_and_requires_admin(self):
        result = self.reject()
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())
        self.assertIn('行政', result.data['msg'])

    def test_approved_leave_on_one_day_does_not_partially_assign_other_day(self):
        coach = self.alternative()
        CoachLeaveRequest.objects.create(coach=coach, start_date=self.day + timedelta(days=1),
            end_date=self.day + timedelta(days=1), status='approved', reason='QA')
        result = self.reject()
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())
        self.assertIn('行政', result.data['msg'])

    def test_completed_or_form_filled_occupancy_is_not_double_booked(self):
        coach = self.alternative()
        other = Reservation.objects.create(group=ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus),
            preferred_coach=coach, resort=self.resort, status='completed')
        Booking.objects.create(reservation=other, date=self.day, start_time='09:00', end_time='11:00', is_scheduled=True)
        for status in ('completed', 'form_filled'):
            with self.subTest(status=status):
                other.status = status
                other.save()
                self.reservation.preferred_coach = self.coach
                self.reservation.status = 'pending_coach_confirmation'
                self.reservation.save()
                self.reservation.bookings.update(is_scheduled=True)
                self.reject()
                self.assertIsNone(self.reservation.preferred_coach_id)
                self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())

    def test_cancelled_old_preference_does_not_reserve_alternative_forever(self):
        coach = self.alternative()
        other = Reservation.objects.create(group=ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus),
            preferred_coach=coach, is_preferred_coach=True, resort=self.resort, status='cancelled')
        Booking.objects.create(reservation=other, date=self.day, start_time='09:00', end_time='11:00', is_scheduled=True)
        self.reject()
        self.assertEqual(self.reservation.preferred_coach_id, coach.pk)
        other.refresh_from_db()
        self.assertEqual(other.status, 'cancelled')

    def test_coach_opted_out_of_automatic_assignment_is_not_used(self):
        coach = self.alternative()
        coach.auto_assignment_enabled = False
        coach.save()
        self.reject()
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())

    def test_resort_permission_does_not_grant_another_campus_assignment(self):
        coach = self.alternative()
        coach.campuses.clear()
        self.reject()
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())

    def manually_reassigned_course(self):
        replacement = self.alternative()
        replacement.auto_assignment_enabled = False
        replacement.user = User.objects.create_user('replacement-coach', email='replacement@example.test')
        replacement.save(update_fields=['auto_assignment_enabled', 'user'])
        profile = replacement.user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        self.reservation.language = 'zh'
        self.reservation.max_ability_level = 'level3'
        self.reservation.save(update_fields=['language', 'max_ability_level'])
        original_times = list(self.reservation.bookings.order_by('pk').values_list(
            'id', 'date', 'start_time', 'end_time', 'course_type', 'course_name'))
        original_prices = (self.reservation.course_fee, self.reservation.coach_fee, self.reservation.discount_amount)
        rejected = self.reject()
        self.assertIn('行政', rejected.data['msg'])
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())
        admin = APIClient()
        admin.force_authenticate(User.objects.create_superuser('reassign-hq', 'reassign-hq@example.test', 'QA-only'))
        result = admin.put(f'/api/admin/snowland/orders/{self.group.pk}/', {
            'action': 'save', 'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': replacement.pk}],
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assertEqual(self.reservation.status, 'manually_assigned')
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=False).exists())
        self.assertEqual(list(self.reservation.bookings.order_by('pk').values_list(
            'id', 'date', 'start_time', 'end_time', 'course_type', 'course_name')), original_times)
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.discount_amount), original_prices)
        self.assertEqual(list(self.group.payments.values_list('status', flat=True)), ['paid'])
        self.assertTrue(self.reservation.rejected_coaches.filter(pk=self.coach.pk).exists())
        return replacement

    def hq_assign(self, coach):
        admin = APIClient()
        admin.force_authenticate(User.objects.get_or_create(
            username='reassign-hq2', defaults={'is_superuser': True, 'is_staff': True})[0])
        return admin.put(f'/api/admin/snowland/orders/{self.group.pk}/', {
            'action': 'save', 'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': coach.pk}],
        }, format='json')

    def assert_single_receivable(self, *, paid=True):
        self.assert_negotiated_price(paid=paid)
        self.assertEqual(self.group.payments.count(), 1)
        self.assertEqual(self.group.amendments.count(), 1 if paid else 0)

    def test_repeated_rejections_and_reassignments_keep_one_agreed_receivable(self):
        self.set_negotiated_price()
        first = self.manually_reassigned_course()
        self.assert_single_receivable()
        second = self.alternative()
        second.auto_assignment_enabled = False
        second.user = User.objects.create_user('qa-second-replacement')
        second.save(update_fields=['auto_assignment_enabled', 'user'])
        profile = second.user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        for _ in range(2):
            for coach in (second, first):
                self.reservation.refresh_from_db()
                self.reservation.status = 'pending_coach_confirmation'
                self.reservation.preferred_coach = coach
                self.reservation.save(update_fields=['status', 'preferred_coach'])
                rejecter = APIClient()
                rejecter.force_authenticate(coach.user)
                result = rejecter.post(self.url, {'action': 'reject'}, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                self.assert_single_receivable()
                other = first if coach == second else second
                self.reservation.rejected_coaches.clear()
                self.assertEqual(self.hq_assign(other).status_code, 200)
                self.assert_single_receivable()
        self.assertEqual(self.group.revisions.latest('version').difference_amount, 0)

    def test_resent_rejection_and_assignment_do_not_add_receivable(self):
        self.set_negotiated_price()
        replacement = self.manually_reassigned_course()
        self.assert_single_receivable()
        revisions = self.group.revisions.count()
        for _ in range(2):
            self.assertEqual(self.hq_assign(replacement).status_code, 200)
            self.assert_single_receivable()
        again = self.api.post(self.url, {'action': 'reject'}, format='json')
        self.assertGreaterEqual(again.status_code, 200)
        self.assert_single_receivable()
        self.assertEqual(self.group.revisions.count(), revisions)

    def test_foreign_currency_snapshots_survive_rejection_and_reassignment(self):
        self.set_negotiated_price()
        group_snapshot = {'currency': 'JPY', 'rate': '4.5', 'original_total': '40500'}
        amendment_snapshot = {'currency': 'JPY', 'rate': '4.5', 'original_balance': '4500'}
        type(self.group).objects.filter(pk=self.group.pk).update(currency_snapshot=group_snapshot)
        self.group.amendments.update(currency_snapshot=amendment_snapshot)
        self.manually_reassigned_course()
        self.group.refresh_from_db()
        self.assertEqual(self.group.currency_snapshot, group_snapshot)
        self.assertEqual(list(self.group.amendments.values_list('currency_snapshot', flat=True)), [amendment_snapshot])
        self.assert_single_receivable()
    def test_reject_then_hq_manual_assignment_moves_all_lessons_between_coach_views(self):
        replacement = self.manually_reassigned_course()
        for path in ('my-courses/', 'my-calendar/', 'pending/'):
            response = self.api.get('/api/admin/snowland/coach/' + path)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['list'], [])
        other = APIClient()
        other.force_authenticate(replacement.user)
        courses = other.get('/api/admin/snowland/coach/my-courses/')
        self.assertEqual(courses.status_code, 200, courses.data)
        self.assertEqual([row['id'] for row in courses.data['data']['list']], [self.reservation.pk])
        self.assertEqual(courses.data['data']['list'][0]['status'], 'manually_assigned')
        self.assertEqual(len(courses.data['data']['list'][0]['bookings']), 2)
        calendar = other.get('/api/admin/snowland/coach/my-calendar/')
        self.assertEqual(calendar.status_code, 200, calendar.data)
        self.assertEqual({row['id'] for row in calendar.data['data']['list']}, {self.booking_1.pk, self.booking_2.pk})
        self.assertEqual(other.get('/api/admin/snowland/coach/pending/').data['data']['list'], [])

    def test_previous_coach_cannot_use_old_confirmation_or_admin_save_to_undo_reassignment(self):
        replacement = self.manually_reassigned_course()
        for action in ('accept', 'reject'):
            response = self.api.post(self.url, {'action': action}, format='json')
            self.assertEqual(response.status_code, 404, response.data)
        response = self.api.put(f'/api/admin/snowland/orders/{self.group.pk}/', {
            'action': 'save', 'payment_status': 'pending',
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': self.coach.pk}],
        }, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assertEqual(list(self.group.payments.values_list('status', flat=True)), ['paid'])

    def test_wrong_campus_manager_cannot_manually_reassign_rejected_course_or_change_payment(self):
        replacement = self.alternative()
        replacement.auto_assignment_enabled = False
        replacement.save(update_fields=['auto_assignment_enabled'])
        self.reject()
        other_campus = Campus.objects.create(client=self.client_tenant, code='other-campus', name='其他校區')
        user = User.objects.create_user('wrong-campus-manager')
        profile = user.userprofile
        profile.is_manager = True
        profile.manager_client = self.client_tenant
        profile.role = 'campus_manager'
        profile.save()
        profile.campuses.add(other_campus)
        manager = APIClient()
        manager.force_authenticate(user)
        self.assertEqual(manager.get(f'/api/admin/snowland/orders/{self.group.pk}/').status_code, 404)
        response = manager.put(f'/api/admin/snowland/orders/{self.group.pk}/', {
            'action': 'save', 'payment_status': 'pending',
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': replacement.pk}],
        }, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        self.reservation.refresh_from_db()
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())
        self.assertEqual(list(self.group.payments.values_list('status', flat=True)), ['paid'])
