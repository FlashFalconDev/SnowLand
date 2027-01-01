from datetime import timedelta
from uuid import uuid4

from django import forms
from django.contrib.auth.models import User
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachPayRule, CoachResort, PayrollStatement
from Coach.payroll import calculate_payroll_statement
from Coach.payroll_review import publish_statement
from Coach.payroll_supplements import (
    DuplicateCourseSupplement, available_supplement_bookings, supplement_amounts, verify_course_supplement,
)
from Resorts.models import Campus, EquipmentAssistanceTimeSlot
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
        self.assertFalse(self.reservation.is_preferred_coach)

    def split_replacements(self):
        self.reservation.refresh_from_db()
        self.booking_1.refresh_from_db()
        self.booking_2.refresh_from_db()
        self.set_negotiated_price()
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='QA assistance',
                                                           day_type='previous_day')
        Reservation.objects.filter(pk=self.reservation.pk).update(
            equipment='purchaseAssistanceTime', need_equipment=True, equipment_rental_fee=1200,
            equipment_assistance_time_slot=slot, addon_fee=300, total_fee=11000,
        )
        first, second = self.alternative(), self.alternative()
        for coach, busy_day in [(first, self.booking_2.date), (second, self.booking_1.date)]:
            CoachPayRule.objects.create(coach=coach, discipline='snowboard', hourly_rate=1000,
                                        specified_fee=500, assistance_hour_factor='0.5')
            busy = Reservation.objects.create(
                group=ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus),
                preferred_coach=coach, resort=self.resort, status='manually_assigned',
            )
            Booking.objects.create(reservation=busy, date=busy_day, start_time='09:00', end_time='11:00', is_scheduled=True)
        Booking.objects.filter(pk=self.booking_1.pk).update(fee_snapshot={'course': 4250, 'coach': 500, 'equipment': 1200})
        Booking.objects.filter(pk=self.booking_2.pk).update(fee_snapshot={'course': 4250, 'coach': 500})
        return first, second

    def payroll(self, coach):
        return calculate_payroll_statement(coach=coach, campus=self.campus,
                                           period_start=self.booking_1.date, period_end=self.booking_2.date)

    def payroll_awards(self, coach):
        statement = self.payroll(coach)
        return statement.specified_fees, statement.assistance_pay

    def test_rejection_and_legacy_schedule_split_share_one_award_per_purchase(self):
        for route in ('api-reject', 'legacy-reject', 'legacy-schedule'):
            with self.subTest(route=route), transaction.atomic():
                first, second = self.split_replacements()
                payments = list(self.group.payments.values())
                if route == 'api-reject':
                    self.reject()
                elif route == 'legacy-reject':
                    self.coach_user.is_superuser = True
                    self.coach_user.save(update_fields=['is_superuser'])
                    self.client.force_login(self.coach_user)
                    response = self.client.post(reverse('control:coach_confirm_course'), {
                        'reservation_id': self.reservation.pk, 'action': 'reject',
                    }, content_type='application/json')
                    self.assertTrue(response.json()['success'], response.json())
                else:
                    Reservation.objects.filter(pk=self.reservation.pk).update(is_preferred_coach=False)
                    self.reservation.rejected_coaches.add(self.coach)
                    self.login_manager()
                    response = self.client.post(reverse('control:all_course_permission'), {
                        'id': self.group.pk, 'action': 'schedule',
                        'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': None}],
                    }, content_type='application/json')
                    self.assertEqual(response.json()['code'], 100, response.json())
                self.booking_1.refresh_from_db()
                self.booking_2.refresh_from_db()
                lead, later = self.booking_1.reservation, self.booking_2.reservation
                self.assertNotEqual(lead.pk, later.pk)
                self.assertEqual((lead.preferred_coach, later.preferred_coach), (first, second))
                self.assertEqual(sum(r.payment_amount for r in (lead, later)), 9000)
                self.assertEqual(sum(r.addon_fee or 0 for r in (lead, later)), 300)
                self.assertEqual(sum(r.equipment_rental_fee for r in (lead, later)), 1200)
                self.assertEqual(list(self.group.payments.values()), payments)

                Reservation.objects.filter(pk=later.pk).update(status='completed')
                self.assertEqual(self.payroll_awards(second), (0, 0))
                Reservation.objects.filter(pk=lead.pk).update(status='completed')
                self.assertEqual(self.payroll_awards(first), (500, 500))
                self.assertEqual(self.payroll_awards(second), (0, 0))
                transaction.set_rollback(True)

    def test_first_lesson_awards_follow_cancellation_or_new_coach_before_publication(self):
        first, second = self.split_replacements()
        self.reject()
        self.booking_1.refresh_from_db()
        lead = self.booking_1.reservation
        self.group.reservations.update(status='completed')

        with transaction.atomic():
            Reservation.objects.filter(pk=lead.pk).update(status='cancelled')
            statement = self.payroll(second)
            self.assertEqual((statement.specified_fees, statement.assistance_pay), (500, 500))
            service_day = self.booking_2.date - timedelta(days=1)
            self.assertEqual(statement.lines.get(line_type='assistance').metadata['service_date'], service_day.isoformat())
            transaction.set_rollback(True)

        replacement = self.alternative()
        CoachPayRule.objects.create(coach=replacement, discipline='snowboard', hourly_rate=1000,
                                    specified_fee=500, assistance_hour_factor='0.5')
        Reservation.objects.filter(pk=lead.pk).update(preferred_coach=replacement)
        self.assertEqual(self.payroll_awards(first), (0, 0))
        self.assertEqual(self.payroll_awards(second), (0, 0))
        self.assertEqual(self.payroll_awards(replacement), (500, 500))

    def test_published_split_awards_are_not_moved_when_the_first_group_is_cancelled(self):
        first, second = self.split_replacements()
        self.reject()
        self.group.reservations.update(status='completed')
        statement = self.payroll(first)
        PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot={
            'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
            'net_amount': statement.total_amount, 'rate': '1',
        })
        statement = publish_statement(statement, self.booking_2.date + timedelta(days=1))
        submitted = list(statement.lines.order_by('pk').values())
        self.booking_1.refresh_from_db()
        Reservation.objects.filter(pk=self.booking_1.reservation_id).update(status='cancelled')
        self.assertEqual(self.payroll_awards(second), (0, 0))
        self.assertEqual(list(statement.lines.order_by('pk').values()), submitted)


    def test_group_divided_after_rejection_keeps_the_completion_rule_it_started_under(self):
        from booking.lesson_completion import required_completion_evidence

        self.split_replacements()
        self.reject()
        later = Booking.objects.get(pk=self.booking_2.pk)
        self.assertNotEqual(later.reservation_id, self.reservation.pk)
        self.assertEqual(required_completion_evidence([later], later.date), set())
        self.assertEqual(required_completion_evidence([later], self.booking_1.date), {later.pk})
        later.date += timedelta(days=1)
        self.assertEqual(required_completion_evidence([later], later.date), {later.pk})

    def test_supplement_follows_the_first_reassigned_lesson_and_survives_another_coach_change(self):
        first, second = self.split_replacements()
        self.reject()
        self.group.reservations.update(status='completed')
        self.booking_1.refresh_from_db()
        self.booking_2.refresh_from_db()
        lead, later = self.booking_1.reservation, self.booking_2.reservation
        self.assertNotEqual(lead.pk, later.pk)
        self.assertEqual((lead.preferred_coach_id, later.preferred_coach_id), (first.pk, second.pk))

        locked_first, locked_second = [
            PayrollStatement.objects.create(coach=coach, campus=self.campus, status='confirmed',
                period_start=self.booking_1.date, period_end=self.booking_2.date)
            for coach in (first, second)
        ]
        before = supplement_amounts(locked_first, available_supplement_bookings(locked_first))
        option = before[self.booking_1.pk]
        self.assertEqual(option['hourly_amount'], 2000)
        self.assertEqual({item['kind']: item['amount'] for item in option['award_options']},
                         {'specified': 500, 'assistance': 500})
        keys = [item['key'] for item in option['award_options']]
        other = supplement_amounts(locked_second, available_supplement_bookings(locked_second))
        self.assertEqual(other[self.booking_2.pk], {'hourly_amount': 2000, 'award_options': []})
        with self.assertRaisesMessage(DuplicateCourseSupplement, '請重新載入並核對'):
            verify_course_supplement(source_statement=locked_second, booking_id=self.booking_2.pk,
                amount=3000, note='QA checked', actor=self.coach_user, award_keys=keys)
        recorded, created = verify_course_supplement(source_statement=locked_first, booking_id=self.booking_1.pk,
            amount=3000, note='QA checked', actor=self.coach_user, award_keys=keys)
        self.assertTrue(created)
        self.assertCountEqual([item['key'] for item in recorded.included_awards], keys)

        replacement = self.alternative()
        CoachPayRule.objects.create(coach=replacement, discipline='snowboard', hourly_rate=1200,
                                    specified_fee=600, assistance_hour_factor='0.5')
        reassigned_date = self.booking_2.date + timedelta(days=32)
        Reservation.objects.filter(pk=lead.pk).update(preferred_coach=replacement)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=reassigned_date)
        for coach in (replacement, second):
            with self.subTest(coach=coach.pk):
                statement = calculate_payroll_statement(coach=coach, campus=self.campus,
                    period_start=reassigned_date, period_end=reassigned_date)
                self.assertEqual((statement.course_pay, statement.specified_fees, statement.assistance_pay), (0, 0, 0))
        other = supplement_amounts(locked_second, available_supplement_bookings(locked_second))
        self.assertEqual(other[self.booking_2.pk], {'hourly_amount': 2000, 'award_options': []})

    def test_supplement_after_reassigned_first_lesson_is_cancelled_uses_the_original_service_slot(self):
        _, second = self.split_replacements()
        self.reject()
        self.booking_1.refresh_from_db()
        self.booking_2.refresh_from_db()
        Reservation.objects.filter(pk=self.booking_1.reservation_id).update(status='cancelled')
        Reservation.objects.filter(pk=self.booking_2.reservation_id).update(
            status='completed', equipment_assistance_time_slot=None,
        )
        CoachPayRule.objects.create(coach=second, discipline='snowboard', effective_from=self.booking_2.date,
                                    certification_level='lesson-day', hourly_rate=1600, specified_fee=500,
                                    assistance_hour_factor='0.5')
        locked = PayrollStatement.objects.create(coach=second, campus=self.campus, status='paid',
            period_start=self.booking_2.date, period_end=self.booking_2.date)
        preview = supplement_amounts(locked, available_supplement_bookings(locked))[self.booking_2.pk]
        self.assertEqual(preview['hourly_amount'], 3200)
        # This assistance belongs on the previous day at the former rate, even though only the
        # cancelled sibling retains the service slot.
        self.assertEqual({item['kind']: item['amount'] for item in preview['award_options']},
                         {'specified': 500, 'assistance': 500})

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

        data = self.admin_form_data(self.client.get(url).context['adminform'].form)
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

    def passive_coach(self, number):
        coach = self.alternative('passive')
        coach.auto_assignment_enabled = True
        coach.user = User.objects.create_user(f'qa-passive-{number}')
        coach.save(update_fields=['auto_assignment_enabled', 'user'])
        profile = coach.user.userprofile
        profile.is_coach = True
        profile.save(update_fields=['is_coach'])
        return coach

    def test_repeated_rejections_and_reassignments_keep_one_agreed_receivable(self):
        # 每一輪都走真實 API：拒接 -> 系統自動改派給被動教練 -> 進入待確認 -> 下一位再拒接
        self.set_negotiated_price()
        rejected = set()
        current = self.coach
        first = None
        for number in range(3):
            following = self.passive_coach(number)
            rejecter = APIClient()
            rejecter.force_authenticate(current.user)
            result = rejecter.post(self.url, {'action': 'reject'}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            rejected.add(current.pk)
            first = first or current
            self.reservation.refresh_from_db()
            self.assertEqual(self.reservation.preferred_coach_id, following.pk)
            self.assertEqual(self.reservation.status, 'pending_coach_confirmation')
            self.assert_single_receivable()
            self.assertEqual(set(self.reservation.rejected_coaches.values_list('pk', flat=True)), rejected)
            again = self.hq_assign(first)
            self.assertEqual(again.status_code, 400, again.data)
            self.assertIn('rejected', again.data['reason_codes'])
            self.assert_single_receivable()
            current = following
        fresh = self.alternative()
        fresh.auto_assignment_enabled = False
        fresh.save(update_fields=['auto_assignment_enabled'])
        self.assertEqual(self.hq_assign(fresh).status_code, 200)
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
        self.assertEqual(again.status_code, 404, again.data)
        self.assert_single_receivable()
        self.assertEqual(self.group.revisions.count(), revisions)

    def native_receivable(self):
        admin = APIClient()
        admin.force_authenticate(User.objects.get_or_create(
            username='native-hq', defaults={'is_superuser': True, 'is_staff': True})[0])
        response = admin.get(f'/api/admin/snowland/orders/{self.group.pk}/')
        self.assertEqual(response.status_code, 200, response.data)
        balance = response.data['amendment_balance'] if 'amendment_balance' in response.data else response.data['data']['amendment_balance']
        return balance['amount'], balance['settlement']

    def test_foreign_currency_receivable_survives_rejection_and_reassignment(self):
        self.set_negotiated_price()
        group_snapshot = {'currency': 'JPY', 'rate': '4.5'}
        amendment_snapshot = {'currency': 'JPY', 'rate': '4.5', 'balance_amount': 4500}
        type(self.group).objects.filter(pk=self.group.pk).update(currency_snapshot=group_snapshot)
        self.group.amendments.update(currency_snapshot=amendment_snapshot)
        expected = (1000, {'currency': 'JPY', 'amount': 4500})
        self.assertEqual(self.native_receivable(), expected)
        self.manually_reassigned_course()
        self.group.refresh_from_db()
        self.assertEqual(self.group.currency_snapshot, group_snapshot)
        self.assertEqual(list(self.group.amendments.values_list('currency_snapshot', flat=True)), [amendment_snapshot])
        self.assertEqual(self.native_receivable(), expected)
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

    # ---- 第 1 輪審查 ----
    def reservation_url(self):
        return reverse('admin:booking_reservation_change', args=[self.reservation.pk])

    def test_stale_admin_form_assignment_is_refused_when_amounts_changed_after_opening(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.login_manager()
        stale = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            course_fee=9000, coach_fee=1000, total_fee=10000, payment_amount=9500)
        stale['preferred_coach'] = replacement.pk
        self.assertEqual(self.client.post(self.reservation_url(), stale).status_code, 200)
        self.reservation.refresh_from_db()
        self.assertNotEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.total_fee,
                          self.reservation.payment_amount), (9000, 1000, 10000, 9500))

    def test_open_form_without_amount_snapshot_cannot_assign_coach_or_change_receivable(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.login_manager()
        old = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        old = {k: v for k, v in old.items() if not k.startswith('initial-')}
        old['preferred_coach'] = replacement.pk
        self.client.post(self.reservation_url(), old)
        self.assert_negotiated_price()
        self.assertNotEqual(self.reservation.preferred_coach_id, replacement.pk)

    def test_two_people_editing_coach_fee_and_course_fee_never_save_inconsistent_total(self):
        self.set_negotiated_price()
        self.login_manager()
        first = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        second = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        first['coach_fee'] = 1500
        self.assertEqual(self.client.post(self.reservation_url(), first).status_code, 302)
        second['course_fee'] = 9000
        self.assertEqual(self.client.post(self.reservation_url(), second).status_code, 200)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.coach_fee, self.reservation.course_fee, self.reservation.total_fee),
                         (1500, 8500, 10000))
        self.assertEqual(self.reservation.total_fee, self.reservation.coach_fee + self.reservation.course_fee)

    def test_stale_admin_form_fee_edit_is_refused_instead_of_overwriting(self):
        self.set_negotiated_price()
        self.login_manager()
        stale = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            course_fee=9000, total_fee=10000, payment_amount=9500)
        stale['course_fee'] = 8800
        response = self.client.post(self.reservation_url(), stale)
        self.assertEqual(response.status_code, 200)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.payment_amount), (9000, 9500))

    def test_admin_non_fee_edit_keeps_agreed_receivable(self):
        self.set_negotiated_price()
        self.login_manager()
        data = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        data['language'] = 'en'
        self.assertEqual(self.client.post(self.reservation_url(), data).status_code, 302)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.language, 'en')
        self.assert_negotiated_price()

    def test_admin_resubmitted_form_keeps_agreed_receivable(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.login_manager()
        data = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        data['preferred_coach'] = replacement.pk
        for _ in range(2):
            self.assertEqual(self.client.post(self.reservation_url(), data).status_code, 302)
            self.assert_negotiated_price()

    def test_admin_stale_form_does_not_erase_a_later_rejection(self):
        self.set_negotiated_price()
        self.alternative()
        self.login_manager()
        stale = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        self.reject()
        response = self.client.post(self.reservation_url(), stale)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.reservation.rejected_coaches.filter(pk=self.coach.pk).exists())
        self.assert_negotiated_price()

    def test_admin_current_form_can_edit_rejected_coaches(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        self.reservation.rejected_coaches.add(self.coach)
        self.login_manager()
        data = self.admin_form_data(self.client.get(self.reservation_url()).context['adminform'].form)
        data['rejected_coaches'] = [replacement.pk]
        self.assertEqual(self.client.post(self.reservation_url(), data).status_code, 302)
        self.assertEqual(list(self.reservation.rejected_coaches.values_list('pk', flat=True)), [replacement.pk])
        self.assert_negotiated_price()

    def test_admin_inline_non_assignment_edit_keeps_agreed_receivable(self):
        from Coursekit.models import CourseType
        self.set_negotiated_price()
        other_type = CourseType.objects.create(category=self.course_type.category, name='進階QA')
        self.login_manager()
        url = reverse('admin:booking_reservationgroup_change', args=[self.group.pk])
        response = self.client.get(url)
        formset = response.context['inline_admin_formsets'][0].formset
        data = self.admin_form_data(response.context['adminform'].form)
        for inline in [formset.management_form, *formset.forms]:
            data.update(self.admin_form_data(inline))
        data[f'{formset.forms[0].prefix}-course_type'] = other_type.pk
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.course_type_id, other_type.pk)
        self.assert_negotiated_price()

    def legacy_assign(self, user, group, coach, action='save'):
        self.client.force_login(user)
        return self.client.post(reverse('control:all_course_permission'), {
            'id': group.pk, 'action': action,
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': coach.pk}],
        }, content_type='application/json')

    def other_tenant_manager(self):
        from Client.models import Client
        other = Client.objects.create(name='其他學校QA', internal_code='other-school-qa')
        user = User.objects.create_user('other-tenant-manager')
        profile = user.userprofile
        profile.is_manager = True
        profile.manager_client = other
        profile.save()
        return other, user

    def test_legacy_backoffice_cannot_reassign_across_tenants(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        _, outsider = self.other_tenant_manager()
        response = self.legacy_assign(outsider, self.group, replacement)
        self.assertIn(response.status_code, (403, 404), response.content)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, self.coach.pk)
        self.assert_negotiated_price()

    def test_legacy_backoffice_refuses_non_manager_and_foreign_coach(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        plain = User.objects.create_user('plain-legacy-user')
        self.assertIn(self.legacy_assign(plain, self.group, replacement).status_code, (403, 404))
        other, _ = self.other_tenant_manager()
        foreign = Coach.objects.create(client=other, name='外校教練', languages=['zh'])
        self.login_manager()
        response = self.legacy_assign(User.objects.get(username='qa-reassign-manager'), self.group, foreign)
        self.assertEqual(response.status_code, 400, response.content)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, self.coach.pk)

    def test_legacy_rejection_then_new_admin_reassignment_succeeds(self):
        self.set_negotiated_price()
        replacement = self.alternative()
        replacement.auto_assignment_enabled = False
        replacement.save(update_fields=['auto_assignment_enabled'])
        self.coach_user.is_superuser = True
        self.coach_user.save(update_fields=['is_superuser'])
        self.client.force_login(self.coach_user)
        response = self.client.post(reverse('control:coach_confirm_course'), {
            'reservation_id': self.reservation.pk, 'action': 'reject',
        }, content_type='application/json')
        self.assertTrue(response.json()['success'], response.json())
        self.reservation.refresh_from_db()
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertTrue(self.reservation.rejected_coaches.filter(pk=self.coach.pk).exists())
        result = self.hq_assign(replacement)
        self.assertEqual(result.status_code, 200, result.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assert_single_receivable()
