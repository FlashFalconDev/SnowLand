from datetime import time, timedelta
from threading import Barrier, Thread
from unittest.mock import patch
from uuid import uuid4

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import close_old_connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_assignment_scope as fixtures
from API.order_group_split import confirm_group_split, preview_group_split
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachPayRule, PayrollLine, PayrollStatement
from Control.models import TenantStaffMembership
from Coursekit.models import CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot
from booking.group_split import SplitBlocked
from booking.lesson_member_origins import has_origin_day_coach_conflict, live_origins
from booking.models import (
    Booking, CancellationRequest, CourseEvaluation, MemberDetail, NotificationDelivery, NotificationTemplate,
    OrderAmendment, OrderDiscountUsage, OrderRevision, Payment, Reservation, ReservationGroup,
)
from booking.scheduler import assign_coachs


class SplitSetup:
    coach = fixtures.OrderAssignmentScopeTests.coach

    def setUp(self):
        fixtures.OrderAssignmentScopeTests.setUp(self)
        self.actor = User.objects.get(username='hq')
        self.alpha, self.beta = self.coach(), self.coach()
        self.alpha.name, self.beta.name = '虛構甲', '虛構乙'
        self.alpha.save(update_fields=['name'])
        self.beta.save(update_fields=['name'])
        for coach in (self.alpha, self.beta):
            CoachPayRule.objects.create(coach=coach, course_type=self.kind, discipline='snowboard', hourly_rate=100)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            number_of_people=2, preferred_coach=self.alpha, status='manually_assigned',
            course_fee=4200, total_fee=4200, payment_amount=4200,
        )
        self.reservation.refresh_from_db()
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True, fee_snapshot={'course': 1000, 'coach': 0})
        self.second = Booking.objects.create(
            reservation=self.reservation, date=self.booking.date + timedelta(days=1),
            start_time=time(9), end_time=time(13), course_template=self.template,
            is_scheduled=True, fee_snapshot={'course': 2000, 'coach': 0},
        )
        self.third = Booking.objects.create(
            reservation=self.reservation, date=self.booking.date + timedelta(days=2),
            start_time=time(9), end_time=time(13), course_template=self.template,
            is_scheduled=True, fee_snapshot={'course': 1200, 'coach': 0},
        )
        self.payment.expires_at = timezone.now() + timedelta(days=1)
        self.payment.save(update_fields=['expires_at'])
        template = NotificationTemplate.objects.create(client=self.tenant, event='pre_course', channel='email',
                                                       name='虛構提醒', body='虛構內容')
        NotificationDelivery.objects.create(template=template, group=self.group, recipient='fake@example.test',
                                            scheduled_at=timezone.now() + timedelta(days=1))
        self.split_url = f'/api/admin/snowland/orders/{self.group.pk}/group-split/'

    def preview_body(self, ids=None, coach_id=None):
        return {'action': 'preview', 'reservation_id': self.reservation.pk,
                'booking_ids': [self.second.pk] if ids is None else ids,
                'coach_id': self.beta.pk if coach_id is None else coach_id}

    def preview(self, body=None):
        response = self.api.post(self.split_url, body or self.preview_body(), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def confirm(self, token, **kwargs):
        return self.api.post(self.split_url, {'action': 'confirm', 'preview_token': token, 'confirmed': True, **kwargs},
                             format='json')

    def state(self):
        return (
            list(Reservation.objects.filter(group=self.group).order_by('pk').values()),
            list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values()),
            list(Payment.objects.filter(reservation_group=self.group).order_by('pk').values()),
            list(NotificationDelivery.objects.filter(group=self.group).order_by('pk').values()),
            list(OrderRevision.objects.filter(group=self.group).order_by('pk').values()),
            LogEntry.objects.count(),
        )

    def service_args(self):
        return {'tenant': self.tenant, 'user': self.actor, 'order_id': self.group.pk}


class GroupSplitTests(SplitSetup, TestCase):
    def test_ordinary_amendment_still_requires_financial_source_review(self):
        from uuid import uuid4
        from booking.models import OrderAmendment
        from booking.operations import record_order_revision

        revision = record_order_revision(self.group, user=self.actor, reason='QA ordinary amendment')
        OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid4(),
            request_fingerprint='qa', reason='QA ordinary amendment', previous_total=4200,
            new_total=4200, difference_amount=0, balance_amount=0, status='no_difference')
        preview = self.preview()
        self.assertFalse(preview['can_confirm'])
        self.assertIn('amendment_source_required', {row['code'] for row in preview['blockers']})

    def test_three_days_middle_only_substituted_and_original_slots_and_payment_kept(self):
        for payment_status in ('paid', 'pending', 'unpaid'):
            with self.subTest(payment=payment_status):
                # Each subcase uses an isolated savepoint so the same fixture is reusable.
                with transaction.atomic():
                    Payment.objects.filter(pk=self.payment.pk).update(status=payment_status)
                    before = self.state()
                    preview = self.preview()
                    self.assertTrue(preview['can_confirm'], preview)
                    self.assertEqual(self.state(), before, 'preview is read-only')
                    self.assertEqual([b['id'] for b in preview['retained']['lessons']], [self.booking.pk, self.third.pk])
                    self.assertEqual(preview['retained']['coach_id'], self.alpha.pk)
                    self.assertEqual(preview['moved']['coach_id'], self.beta.pk)
                    self.assertEqual(preview['moved']['fees']['payment_amount'], 2000)
                    with self.captureOnCommitCallbacks() as callbacks:
                        response = self.confirm(preview['preview_token'])
                    self.assertEqual(callbacks, [])
                    self.assertEqual(response.status_code, 200, response.data)
                    moved = Reservation.objects.get(pk=response.data['data']['new_reservation_id'])
                    self.assertEqual(moved.preferred_coach_id, self.beta.pk)
                    self.assertEqual(moved.bookings.get().pk, self.second.pk)
                    self.assertEqual(moved.status, 'manually_assigned')
                    self.reservation.refresh_from_db()
                    self.assertEqual(self.reservation.preferred_coach_id, self.alpha.pk)
                    self.assertEqual(self.reservation.payment_amount, 2200)
                    self.assertEqual(moved.payment_amount + self.reservation.payment_amount, 4200)
                    after = self.state()
                    self.assertEqual(after[2:4], before[2:4])
                    self.assertFalse(PayrollLine.objects.exists())
                    for old, new in zip(before[1], after[1]):
                        self.assertEqual({k: v for k, v in old.items() if k != 'reservation_id'},
                                         {k: v for k, v in new.items() if k != 'reservation_id'})
                    self.assertEqual(OrderRevision.objects.get(group=self.group).difference_amount, 0)
                    self.assertTrue(LogEntry.objects.filter(object_id=str(moved.pk), change_message__contains='拆組').exists())
                    self.assertEqual(self.confirm(preview['preview_token']).status_code, 409)
                    self.assertEqual(self.state(), after)
                    transaction.set_rollback(True)
                self.reservation.refresh_from_db()

    def test_same_day_partial_cannot_be_given_different_coaches_or_confirmed(self):
        Booking.objects.filter(pk=self.third.pk).update(date=self.second.date, start_time=time(14), end_time=time(17))
        preview = self.preview()
        self.assertIn('same_day_coach', {b['code'] for b in preview['blockers']})
        self.assertFalse(preview['can_confirm'])
        self.assertNotIn('preview_token', preview)
        keep = self.preview(self.preview_body(coach_id=self.alpha.pk))
        self.assertTrue(keep['can_confirm'], keep)
        with transaction.atomic():
            confirmed = self.confirm(keep['preview_token'])
            self.assertEqual(confirmed.status_code, 200, confirmed.data)
            from booking.scheduler import check_manual_assignment
            self.second.refresh_from_db()
            row = self.second
            slots = [(row.date, row.start_time, row.end_time)]
            checked, = check_manual_assignment(row.reservation, [row], [self.beta], {}, slots=slots)
            self.assertIn('same_origin_day', checked.reason_codes)
            manual = self.api.put(self.url, {'action': 'save', 'reservation_updates': [
                {'reservation_id': row.reservation_id, 'coach_id': self.beta.pk},
            ]}, format='json')
            self.assertEqual(manual.status_code, 400, manual.data)
            self.assertIn('same_origin_day', manual.data['reason_codes'])
            transaction.set_rollback(True)
        # Selecting both lessons on the same date may be committed.
        self.assertTrue(self.preview(self.preview_body([self.second.pk, self.third.pk]))['can_confirm'])

    def test_same_day_split_cannot_bypass_gate_in_batch_manual_assignment(self):
        Booking.objects.filter(pk=self.third.pk).update(date=self.second.date, start_time=time(14), end_time=time(17))
        preview = self.preview(self.preview_body(coach_id=self.alpha.pk))
        result = self.confirm(preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.data)
        ids = [self.reservation.pk, result.data['data']['new_reservation_id']]
        def assign(coaches):
            return self.api.put(self.url, {'action': 'save', 'reservation_updates': [
                {'reservation_id': reservation_id, 'coach_id': coach_id} for reservation_id, coach_id in zip(ids, coaches)
            ]}, format='json')
        self.assertEqual(assign([None, None]).status_code, 200)
        before = self.state()
        different = assign([self.alpha.pk, self.beta.pk])
        self.assertEqual(different.status_code, 400, different.data)
        self.assertIn('same_origin_day', different.data['reason_codes'])
        self.assertEqual(self.state(), before)
        self.assertEqual(assign([self.alpha.pk, self.alpha.pk]).status_code, 200)
        self.assertEqual(assign([self.beta.pk, self.beta.pk]).status_code, 200)

    def test_mixed_templates_and_legacy_fallback_keep_effective_lesson_templates(self):
        different = CourseTemplate.objects.create(course_type=self.kind, name='虛構另一模板', duration_hours=4)
        different.resorts.add(self.resort)
        Booking.objects.filter(pk=self.second.pk).update(course_template=different)
        Booking.objects.filter(pk=self.third.pk).update(course_template=None)
        preview = self.preview()
        self.assertEqual(preview['moved']['lessons'][0]['course_template_id'], different.pk)
        self.assertEqual(preview['retained']['lessons'][1]['course_template_id'], self.template.pk)
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        self.second.refresh_from_db()
        self.third.refresh_from_db()
        self.assertEqual(self.second.course_template_id, different.pk)
        self.assertEqual(self.second.reservation.course_template_id, different.pk)
        self.assertIsNone(self.third.course_template_id)
        self.assertEqual(self.third.reservation.course_template_id, self.template.pk)

    def test_passive_coach_rechecks_state_and_preserves_pending_payment(self):
        token = self.preview()['preview_token']
        Coach.objects.filter(pk=self.beta.pk).update(availability_status='passive')
        self.assertEqual(self.confirm(token).data['reason_code'], 'stale_preview')
        preview = self.preview()
        self.assertEqual(preview['moved']['status'], 'pending_coach_confirmation')
        self.assertTrue(preview['can_confirm'])
        before = self.state()
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Reservation.objects.get(pk=response.data['data']['new_reservation_id']).status,
                         'pending_coach_confirmation')
        self.assertEqual(self.state()[2:4], before[2:4])

    def test_existing_payroll_line_and_designated_coach_are_blocked(self):
        token = self.preview()['preview_token']
        statement = PayrollStatement.objects.create(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date, status='paid')
        line = PayrollLine.objects.create(statement=statement, booking=self.second, line_type='course',
                                           quantity=4, total_amount=400)
        before = list(PayrollLine.objects.values())
        self.assertEqual(self.confirm(token).data['reason_code'], 'payroll_source_required')
        Reservation.objects.filter(pk=self.reservation.pk).update(is_preferred_coach=True)
        self.assertIn('designated_coach', {b['code'] for b in self.preview()['blockers']})
        self.assertEqual(list(PayrollLine.objects.values()), before)
        self.assertEqual(PayrollLine.objects.get().pk, line.pk)

    def test_other_current_group_on_same_day_requires_verified_origin(self):
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind)
        Booking.objects.create(reservation=other, date=self.second.date, start_time=time(14), end_time=time(17))
        preview = self.preview()
        self.assertIn('sibling_source_required', {b['code'] for b in preview['blockers']})
        self.assertNotIn('preview_token', preview)

    def test_qualification_campus_resort_and_leave_are_checked_only_for_selected_lessons(self):
        for coach in (self.coach(campus=self.other_campus), self.coach(resort=self.other_resort)):
            with self.subTest(coach=coach.pk):
                self.assertFalse(self.preview(self.preview_body(coach_id=coach.pk))['can_confirm'])
        CoachCourseLevel.objects.filter(coach=self.beta).delete()
        self.assertIn('coach_qualification', {b['code'] for b in self.preview()['blockers']})
        CoachCourseLevel.objects.create(coach=self.beta, course_type=self.kind, ability_levels=['level6'], price_level='Lv1')
        leave = CoachLeaveRequest.objects.create(coach=self.beta, start_date=self.second.date,
                                                 end_date=self.second.date, status='approved')
        self.assertFalse(self.preview()['can_confirm'])
        leave.start_date = leave.end_date = self.third.date
        leave.save(update_fields=['start_date', 'end_date'])
        self.assertTrue(self.preview()['can_confirm'])

    def test_conflict_after_preview_does_not_displace_other_order(self):
        preview = self.preview()
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        Payment.objects.create(reservation_group=other, status='paid')
        res = Reservation.objects.create(group=other, resort=self.resort, course_type=self.kind,
                                         preferred_coach=self.beta, status='manually_assigned')
        occupied = Booking.objects.create(reservation=res, date=self.second.date, start_time=time(10),
                                            end_time=time(12), is_scheduled=True)
        before = self.state()
        result = self.confirm(preview['preview_token'])
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['reason_code'], 'coach_qualification')
        occupied.refresh_from_db()
        self.assertEqual(occupied.reservation_id, res.pk)
        self.assertTrue(occupied.is_scheduled)
        self.assertEqual(self.state(), before)

    def test_stale_and_expired_preview_and_explicit_confirmation(self):
        token = self.preview()['preview_token']
        self.assertEqual(self.confirm(token, confirmed=False).status_code, 400)
        self.assertEqual(self.confirm(token + 'x').status_code, 409)
        with patch('django.core.signing.time.time', return_value=timezone.now().timestamp() + 601):
            self.assertEqual(self.confirm(token).data['reason_code'], 'stale_preview')
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        before = self.state()
        self.assertEqual(self.confirm(token).data['reason_code'], 'stale_preview')
        self.assertEqual(self.state(), before)

    def test_permission_order_campus_and_actor_isolation(self):
        token = self.preview()['preview_token']
        before = self.state()
        unauthorized = APIClient()
        unauthorized.force_authenticate(User.objects.create_user('ordinary'))
        self.assertEqual(unauthorized.post(self.split_url, self.preview_body(), format='json').status_code, 403)
        staff = User.objects.create_user('office-staff')
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=staff, is_manager=True,
            role='assistant', all_campuses=False, admin_permissions=['order_view'])
        membership.campuses.set([self.campus])
        unauthorized.force_authenticate(staff)
        self.assertEqual(unauthorized.post(self.split_url, self.preview_body(), format='json').status_code, 403)
        membership.admin_permissions = ['order_view', 'order_edit']
        membership.save(update_fields=['admin_permissions'])
        self.assertEqual(unauthorized.post(self.split_url, self.preview_body(), format='json').status_code, 200)
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        url = f'/api/admin/snowland/orders/{other.pk}/group-split/'
        self.assertEqual(self.api.post(url, self.preview_body(), format='json').status_code, 404)
        other_reservation = Reservation.objects.create(group=other)
        other_booking = Booking.objects.create(reservation=other_reservation, date=self.second.date,
                                                start_time=time(9), end_time=time(13))
        self.assertEqual(self.api.post(self.split_url, self.preview_body([other_booking.pk]), format='json').status_code, 400)
        foreign_group = ReservationGroup.objects.create(client=self.other_tenant)
        foreign_url = f'/api/admin/snowland/orders/{foreign_group.pk}/group-split/'
        self.assertEqual(self.api.post(foreign_url, self.preview_body(), format='json').status_code, 404)
        self.assertEqual(self.api.post(url, {'action': 'confirm', 'confirmed': True, 'preview_token': token}, format='json').status_code, 409)
        response = self.api.post(self.split_url, self.preview_body(), format='json', HTTP_X_CAMPUS_ID=str(self.other_campus.pk))
        self.assertEqual(response.status_code, 404, response.data)
        different_actor = APIClient()
        different_actor.force_authenticate(User.objects.create_superuser('other-hq', 'other@example.test', 'test'))
        self.assertEqual(different_actor.post(self.split_url, {'action': 'confirm', 'confirmed': True, 'preview_token': token},
                                             format='json').status_code, 409)
        self.assertEqual(self.state(), before)

    def test_invalid_selection_is_rejected(self):
        for ids in ([], [self.second.pk, self.second.pk], [True], [999999],
                    [self.booking.pk, self.second.pk, self.third.pk]):
            with self.subTest(ids=ids):
                self.assertEqual(self.api.post(self.split_url, self.preview_body(ids), format='json').status_code, 400)

    def test_source_records_appearing_after_preview_block_without_copying(self):
        token = self.preview()['preview_token']
        member = MemberDetail.objects.create(reservation=self.reservation, insurance_data={'full_name': '虛構學員'})
        evaluation = CourseEvaluation.objects.create(booking=self.second, member=member)
        before = self.state()
        self.assertEqual(self.confirm(token).status_code, 409)
        preview = self.preview()
        self.assertIn('participant_source_required', {b['code'] for b in preview['blockers']})
        self.assertIn('document_source_required', {b['code'] for b in preview['blockers']})
        self.assertEqual(self.state(), before)
        self.assertEqual(MemberDetail.all_objects.get().pk, member.pk)
        evaluation.refresh_from_db()
        self.assertEqual(evaluation.member_id, member.pk)
        self.assertEqual(evaluation.booking_id, self.second.pk)

    def test_archived_group_member_does_not_become_an_inferred_current_source(self):
        archived = Reservation.objects.create(group=self.group, is_deleted=True)
        member = MemberDetail.all_objects.create(reservation=archived, insurance_data={'full_name': '虛構歷史'})
        before = self.state()
        preview = self.preview()
        self.assertIn('participant_source_required', {b['code'] for b in preview['blockers']})
        self.assertEqual(self.state(), before)
        self.assertEqual(MemberDetail.all_objects.get(pk=member.pk).reservation_id, archived.pk)

    def test_unknown_or_nonzero_additional_charges_are_blocked(self):
        for updates in ({'coach_fee': 300}, {'discount_amount': 100}, {'payment_amount': 4100},
                        {'equipment_rental_fee': 10}, {'addon_fee': 20}):
            with self.subTest(updates=updates):
                with transaction.atomic():
                    Reservation.objects.filter(pk=self.reservation.pk).update(**updates)
                    before = self.state()
                    preview = self.preview()
                    self.assertIn('fee_source_required', {b['code'] for b in preview['blockers']})
                    self.assertNotIn('preview_token', preview)
                    self.assertEqual(self.state(), before)
                    transaction.set_rollback(True)
        Booking.objects.filter(pk=self.second.pk).update(fee_snapshot=None)
        self.assertIn('fee_source_required', {b['code'] for b in self.preview()['blockers']})

    def test_split_profile_roster_keeps_original_documents_and_can_reconcile(self):
        from booking.lesson_member_origins import members_for_booking, evidence_dates, evidence_members
        from booking.models import LearnerProfile, LessonMemberOrigin
        from API.order_group_merge import reconciliation_preview, merge_reservations
        members = []
        for _ in range(2):
            profile = LearnerProfile.objects.create(client=self.tenant, owner=self.actor, name='Synthetic same name')
            members.append(MemberDetail.objects.create(reservation=self.reservation, user=self.actor, learner=profile,
                insurance_completed_at=timezone.now(), waiver_completed_at=timezone.now()))
        member_state = list(MemberDetail.all_objects.filter(pk__in=[row.pk for row in members]).order_by('pk').values())
        preview = self.preview()
        self.assertTrue(preview['can_confirm'], preview)
        result = self.confirm(preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.data)
        new_id = result.data['data']['new_reservation_id']
        self.second.refresh_from_db()
        self.assertEqual(set(members_for_booking(self.second)), set(members))
        self.assertEqual(evidence_dates(members[0]), sorted([self.booking.date, self.second.date, self.third.date]))
        self.assertEqual(list(MemberDetail.all_objects.filter(pk__in=[row.pk for row in members]).order_by('pk').values()), member_state)
        self.assertEqual(set(evidence_members().filter(reservation__group=self.group)), set(members))
        kwargs = dict(tenant=self.tenant, user=self.actor, group_id=self.group.pk, source_id=new_id, target_id=self.reservation.pk)
        plan = reconciliation_preview(**kwargs)
        pairs = [{key: row[key] for key in ('source_member_id', 'target_member_id')} for row in plan['pairs']]
        merge_reservations(**kwargs, reconciliation={'token': plan['token'], 'pairs': pairs})
        self.second.refresh_from_db()
        self.assertEqual(self.second.reservation_id, self.reservation.pk)
        self.assertEqual(set(members_for_booking(self.second)), set(members))
        self.assertEqual(LessonMemberOrigin.objects.count(), 12)

    def test_locked_jpy_rate_and_received_settlement_survive_split(self):
        from Resorts.models import PaymentAccount, PaymentCurrencySettings
        from booking.currency import initialize_order_currency, received_settlement_summary, settlement_summary
        config = PaymentCurrencySettings.objects.create(client=self.tenant, jpy_enabled=True, jpy_per_twd='4.5')
        PaymentAccount.objects.create(client=self.tenant, name='Synthetic JPY', currency='JPY', bank_name='QA bank',
            bank_branch='QA branch', account_number='QA-ONLY', account_holder='QA holder')
        initialize_order_currency(self.group, 'JPY', expected_rate='4.5')
        before_currency = self.group.currency_snapshot.copy()
        before_due = settlement_summary(self.group)
        receipt = {**before_due, 'confirmed_at': timezone.now().isoformat()}
        Payment.objects.filter(pk=self.payment.pk).update(status='paid', DataJSON={'settlement': receipt})
        before_payment = Payment.objects.filter(pk=self.payment.pk).values().get()
        config.jpy_per_twd = '9'
        config.save(update_fields=['jpy_per_twd'])
        preview = self.preview()
        self.assertTrue(preview['can_confirm'], preview)
        self.assertEqual(self.confirm(preview['preview_token']).status_code, 200)
        self.group.refresh_from_db()
        self.assertEqual(self.group.currency_snapshot, before_currency)
        self.assertEqual(settlement_summary(self.group), before_due)
        self.assertEqual(received_settlement_summary(self.group), before_due)
        self.assertEqual(before_due['amount'], 18900)
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), before_payment)

    def test_verified_designation_and_referral_preserve_actual_payroll(self):
        from Coach.payroll import calculate_payroll_statement
        Coach.objects.filter(pk=self.alpha.pk).update(user=self.actor)
        CoachPayRule.objects.filter(coach=self.alpha, course_type=self.kind).update(specified_fee=75, referral_percent=10)
        ReservationGroup.objects.filter(pk=self.group.pk).update(referral_user=self.actor)
        Reservation.objects.filter(pk=self.reservation.pk).update(is_preferred_coach=True,
            coach_fee=300, payment_amount=4500, total_fee=4500)
        Booking.objects.filter(pk=self.booking.pk).update(fee_snapshot={'course': 1000, 'coach': 300})
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        preview = self.preview(self.preview_body(coach_id=self.alpha.pk))
        self.assertTrue(preview['can_confirm'], preview)
        self.assertEqual(preview['retained']['fees']['coach_fee'], 300)
        self.assertEqual(preview['moved']['fees']['coach_fee'], 0)
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        Reservation.objects.filter(group=self.group).update(status='completed')
        self.alpha.refresh_from_db()
        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        self.assertEqual(statement.specified_fees, 75)
        self.assertEqual(statement.referral_commission, 420)
        self.assertEqual(statement.course_pay, 1200)
        self.assertEqual(PayrollLine.objects.filter(statement=statement, line_type='specified').count(), 1)

    def test_zero_cost_assistance_defaults_to_earliest_lesson_without_extra_input(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(equipment='assistDuringCourse', need_equipment=True)
        body = self.preview_body(ids=[self.booking.pk], coach_id=self.alpha.pk)
        before = self.state()
        preview = self.preview(body)
        self.assertTrue(preview['can_confirm'], preview)
        self.assertEqual(preview['allocation_requirements']['equipment']['default_booking_id'], self.booking.pk)
        self.assertEqual(preview['allocation']['equipment_booking_id'], self.booking.pk)
        self.assertEqual(self.state(), before)
        result = self.confirm(preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.data)
        moved = Reservation.objects.get(pk=result.data['data']['new_reservation_id'])
        self.reservation.refresh_from_db()
        self.assertEqual((moved.equipment, moved.need_equipment), ('assistDuringCourse', True))
        self.assertFalse(self.reservation.need_equipment)
        self.assertIsNone(self.reservation.equipment)
        self.assertEqual(self.state()[2:4], before[2:4])
        self.assertEqual(moved.payment_amount + self.reservation.payment_amount, 4200)

    def test_paid_assistance_addon_and_backfilled_coach_fee_preserve_receipt_and_payroll(self):
        from Coach.payroll import calculate_payroll_statement
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='虛構協助')
        Reservation.objects.filter(pk=self.reservation.pk).update(
            equipment='purchaseAssistanceTime', need_equipment=True, equipment_assistance_time_slot=slot,
            equipment_assistance_time_label=slot.label, equipment_rental_fee=350, addon_fee=1200,
            total_fee=5750, payment_amount=5750,
        )
        Payment.objects.filter(pk=self.payment.pk).update(status='paid', DataJSON={'amount': 5750})
        Booking.objects.filter(pk=self.second.pk).update(fee_snapshot={'course': 2000, 'coach': 0, 'coach_fee_known': False})
        body = self.preview_body(coach_id=self.alpha.pk)
        preview = self.preview(body)
        self.assertEqual({row['code'] for row in preview['blockers']}, {
            'equipment_allocation_required', 'addon_allocation_required', 'coach_fee_source_required', 'allocation_reference_required',
        })
        body['allocation'] = {
            'equipment_booking_id': self.second.pk, 'addon_booking_id': self.booking.pk,
            'coach_fees': {str(self.second.pk): 450}, 'reference': 'QA-source',
        }
        before = self.state()
        preview = self.preview(body)
        self.assertTrue(preview['can_confirm'], preview)
        self.assertEqual(preview['original_coach_fees'], [0, 450])
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.confirm(preview['preview_token']).status_code, 409)
        self.assertEqual(self.state()[2:4], before[2:4])
        self.reservation.refresh_from_db()
        self.second.refresh_from_db()
        moved = self.second.reservation
        self.assertEqual((self.reservation.addon_fee, self.reservation.equipment_rental_fee), (1200, 0))
        self.assertEqual((moved.addon_fee, moved.equipment_rental_fee, moved.equipment_assistance_time_slot_id), (None, 350, slot.pk))
        self.assertEqual(self.second.fee_snapshot['original_coach_fee_shift'], 450)
        self.assertTrue(self.second.fee_snapshot['coach_fee_known'])
        self.assertEqual(OrderRevision.objects.get(group=self.group).difference_amount, 0)
        self.assertTrue(LogEntry.objects.filter(change_message__contains='QA-source').exists())
        Reservation.objects.filter(group=self.group).update(status='completed')
        statement = calculate_payroll_statement(
            coach=self.alpha, campus=self.campus, period_start=self.booking.date, period_end=self.third.date,
        )
        self.assertEqual((statement.course_pay, statement.assistance_pay, statement.specified_fees), (1200, 50, 0))
        self.assertEqual(statement.lines.filter(line_type='assistance').count(), 1)

    def test_split_positive_designated_fees_preserve_one_award_and_stale_payroll_is_rejected(self):
        from Coach.payroll import calculate_payroll_statement
        rule = CoachPayRule.objects.get(coach=self.alpha)
        rule.specified_fee = 75
        rule.save(update_fields=['specified_fee'])
        Reservation.objects.filter(pk=self.reservation.pk).update(
            coach_fee=300, is_preferred_coach=True, total_fee=4500, payment_amount=4500,
        )
        Booking.objects.filter(pk=self.booking.pk).update(fee_snapshot={'course': 1000, 'coach': 100})
        Booking.objects.filter(pk=self.second.pk).update(fee_snapshot={'course': 2000, 'coach': 200})
        body = self.preview_body(coach_id=self.alpha.pk)
        token = self.preview(body)['preview_token']
        rule.specified_fee = 80
        rule.save(update_fields=['specified_fee'])
        self.assertEqual(self.confirm(token).data['reason_code'], 'stale_preview')
        preview = self.preview(body)
        self.assertEqual(preview['original_coach_fees'], [100, 200])
        self.assertEqual(self.confirm(preview['preview_token']).status_code, 200)
        Reservation.objects.filter(group=self.group).update(status='completed')
        statement = calculate_payroll_statement(
            coach=self.alpha, campus=self.campus, period_start=self.booking.date, period_end=self.third.date,
        )
        self.assertEqual(statement.specified_fees, 80)
        self.assertEqual(statement.lines.filter(line_type='specified').count(), 1)

    def test_all_separate_financial_blockers_and_changed_coach_pay_are_reported(self):
        from booking.operations import record_order_revision
        revision = record_order_revision(self.group, user=self.actor, reason='QA ordinary amendment')
        OrderAmendment.objects.create(
            group=self.group, revision=revision, request_key=uuid4(), request_fingerprint='qa',
            previous_total=4200, new_total=4200, difference_amount=0, balance_amount=0, status='no_difference',
        )
        OrderDiscountUsage.objects.create(reservation=self.reservation, rule_id=7, checkout_key=uuid4())
        CancellationRequest.objects.create(group=self.group, reason='other')
        CoachPayRule.objects.filter(coach=self.beta).update(hourly_rate=123)
        preview = self.preview()
        self.assertEqual({row['code'] for row in preview['blockers']}, {
            'amendment_source_required', 'discount_usage_required', 'cancellation_source_required', 'payroll_source_required',
        })
        self.assertNotIn('preview_token', preview)

    def test_fault_after_booking_move_rolls_back_new_group_fees_and_audit(self):
        token = self.preview()['preview_token']
        before = self.state()
        with patch('API.order_group_split.LogEntry.objects.create', side_effect=RuntimeError('injected failure')):
            with self.assertRaisesMessage(RuntimeError, 'injected failure'):
                confirm_group_split(**self.service_args(), token=token)
        self.assertEqual(self.state(), before)


class GlobalSplitAssignmentTests(TestCase):
    coach = fixtures.OrderAssignmentScopeTests.coach

    def setUp(self):
        fixtures.OrderAssignmentScopeTests.setUp(self)
        self.alpha, self.beta = self.coach(), self.coach()
        self.afternoon_template = CourseTemplate.objects.create(
            course_type=self.kind, name='QA afternoon', duration_hours=4,
        )
        self.afternoon_template.resorts.add(self.resort)
        self.afternoon = self.prepare_lessons(self.reservation, self.booking, self.afternoon_template)
        self.booking_ids = [self.booking.pk, self.afternoon.pk]

    def prepare_lessons(self, reservation, morning, afternoon_template):
        Booking.objects.filter(pk=morning.pk).update(
            start_time=time(8), end_time=time(12), is_scheduled=False,
            fee_snapshot={'course': 1000, 'coach': 0},
        )
        Reservation.objects.filter(pk=reservation.pk).update(
            number_of_people=1, course_fee=3000, total_fee=3000, payment_amount=3000,
        )
        return Booking.objects.create(
            reservation=reservation, date=morning.date, start_time=time(12), end_time=time(16),
            course_template=afternoon_template,
            is_scheduled=False, fee_snapshot={'course': 2000, 'coach': 0},
        )

    def rows(self, ids=None):
        return list(Booking.objects.live().filter(pk__in=ids or self.booking_ids).order_by('pk').values_list(
            'reservation__preferred_coach_id', 'reservation__status', 'is_scheduled',
        ))

    def split(self, source, morning, afternoon):
        args = {'tenant': self.tenant, 'user': User.objects.get(username='hq'), 'order_id': self.group.pk}
        preview = preview_group_split(**args, reservation_id=source.pk, selected_ids=[afternoon.pk])
        self.assertTrue(preview['can_confirm'], preview['blockers'])
        audit = confirm_group_split(**args, token=preview['preview_token'])
        afternoon.refresh_from_db()
        self.assertEqual(afternoon.reservation_id, audit['new_reservation_id'])
        self.assertNotEqual(afternoon.reservation_id, source.pk)
        self.assertEqual(list(live_origins().filter(booking_id__in=[morning.pk, afternoon.pk]).order_by('booking_id')
                              .values_list('booking_id', 'original_reservation_id')),
                         [(morning.pk, source.pk), (afternoon.pk, source.pk)])
        self.assertEqual(self.rows([morning.pk, afternoon.pk]), [(None, 'created', False)] * 2)

    def test_disjoint_same_day_candidates_restore_both_split_lessons(self):
        self.template.allowed_coaches.set([self.alpha])
        self.afternoon_template.allowed_coaches.set([self.beta])
        self.split(self.reservation, self.booking, self.afternoon)
        before = self.rows()
        success, report = assign_coachs()
        self.assertFalse(success, report)
        self.assertEqual(self.rows(), before)
        self.assertFalse(has_origin_day_coach_conflict(self.group))

    def test_common_candidate_can_be_found_after_backtracking(self):
        common = self.coach()
        self.template.allowed_coaches.set([self.alpha, common])
        self.afternoon_template.allowed_coaches.set([self.beta, common])
        self.split(self.reservation, self.booking, self.afternoon)
        success, report = assign_coachs()
        self.assertTrue(success, report)
        self.assertEqual(self.rows(), [(common.pk, 'auto_assigned', True)] * 2)
        self.assertFalse(has_origin_day_coach_conflict(self.group))

    def test_existing_manual_coach_constrains_same_day_auto_assignment(self):
        self.split(self.reservation, self.booking, self.afternoon)
        response = self.api.put(self.url, {'action': 'save', 'reservation_updates': [
            {'reservation_id': self.reservation.pk, 'coach_id': self.alpha.pk},
        ]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        success, report = assign_coachs()
        self.assertTrue(success, report)
        self.assertEqual(self.rows(), [(self.alpha.pk, 'manually_assigned', True),
                                       (self.alpha.pk, 'auto_assigned', True)])

    def test_existing_designated_coach_is_preserved_when_sibling_cannot_use_coach(self):
        self.template.allowed_coaches.set([self.alpha])
        self.afternoon_template.allowed_coaches.set([self.beta])
        self.split(self.reservation, self.booking, self.afternoon)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            preferred_coach=self.alpha, is_preferred_coach=True, status='auto_assigned',
        )
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True)
        before = self.rows()
        success, report = assign_coachs()
        self.assertFalse(success, report)
        self.assertEqual(self.rows(), before)
        self.reservation.refresh_from_db()
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertFalse(has_origin_day_coach_conflict(self.group))

    def test_common_coach_on_leave_cannot_be_used(self):
        common = self.coach()
        self.template.allowed_coaches.set([self.alpha, common])
        self.afternoon_template.allowed_coaches.set([self.beta, common])
        self.split(self.reservation, self.booking, self.afternoon)
        CoachLeaveRequest.objects.create(coach=common, start_date=self.booking.date, end_date=self.booking.date,
                                         status='approved')
        before = self.rows()
        success, report = assign_coachs()
        self.assertFalse(success, report)
        self.assertEqual(self.rows(), before)

    def test_common_coach_with_occupied_slot_cannot_be_used(self):
        common = self.coach()
        self.template.allowed_coaches.set([self.alpha, common])
        self.afternoon_template.allowed_coaches.set([self.beta, common])
        self.split(self.reservation, self.booking, self.afternoon)
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        occupied = Reservation.objects.create(group=other_group, resort=self.resort, course_type=self.kind,
                                              course_template=self.afternoon_template, preferred_coach=common,
                                              status='manually_assigned', max_ability_level='no_exp')
        lesson = Booking.objects.create(reservation=occupied, date=self.booking.date, start_time=time(12), end_time=time(16),
                                        course_template=self.afternoon_template, is_scheduled=True)
        before = self.rows()
        success, report = assign_coachs()
        self.assertFalse(success, report)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.rows([lesson.pk]), [(common.pk, 'manually_assigned', True)])

    def test_distinct_original_groups_in_same_order_can_use_different_coaches(self):
        self.template.allowed_coaches.set([self.alpha])
        self.afternoon_template.allowed_coaches.set([self.alpha])
        other_template = CourseTemplate.objects.create(course_type=self.kind, name='QA other group', duration_hours=4)
        other_template.resorts.add(self.resort)
        other_template.allowed_coaches.set([self.beta])
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                           course_template=other_template, max_ability_level='no_exp')
        morning = Booking.objects.create(reservation=other, date=self.booking.date, start_time=time(8), end_time=time(12),
                                         course_template=other_template)
        afternoon = self.prepare_lessons(other, morning, other_template)
        self.split(self.reservation, self.booking, self.afternoon)
        self.split(other, morning, afternoon)
        success, report = assign_coachs()
        self.assertTrue(success, report)
        self.assertEqual(self.rows(), [(self.alpha.pk, 'auto_assigned', True)] * 2)
        self.assertEqual(self.rows([morning.pk, afternoon.pk]), [(self.beta.pk, 'auto_assigned', True)] * 2)
        self.assertFalse(has_origin_day_coach_conflict(self.group))

    def test_same_origin_different_days_can_use_different_coaches(self):
        self.template.allowed_coaches.set([self.alpha])
        self.afternoon_template.allowed_coaches.set([self.beta])
        Booking.objects.filter(pk=self.afternoon.pk).update(date=self.booking.date + timedelta(days=1))
        self.split(self.reservation, self.booking, self.afternoon)
        success, report = assign_coachs()
        self.assertTrue(success, report)
        self.assertEqual(self.rows(), [(self.alpha.pk, 'auto_assigned', True), (self.beta.pk, 'auto_assigned', True)])


class GlobalManualSplitAssignmentTests(SplitSetup, TestCase):
    def test_global_assignment_preserves_cross_day_manual_substitution(self):
        preview = self.preview()
        self.assertTrue(preview['can_confirm'], preview)
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                           course_template=self.template, max_ability_level='no_exp')
        extra = Booking.objects.create(reservation=other, date=self.booking.date, start_time=time(9), end_time=time(13),
                                        course_template=self.template, is_scheduled=False)
        success, report = assign_coachs()
        self.assertTrue(success, report)
        self.assertEqual(list(Booking.objects.live().filter(pk__in=[self.booking.pk, self.second.pk, self.third.pk])
                              .order_by('date').values_list('reservation__preferred_coach_id', 'reservation__status', 'is_scheduled')),
                         [(self.alpha.pk, 'manually_assigned', True), (self.beta.pk, 'manually_assigned', True),
                          (self.alpha.pk, 'manually_assigned', True)])
        extra.refresh_from_db()
        self.assertTrue(extra.is_scheduled)
        self.assertEqual(extra.reservation.preferred_coach_id, self.beta.pk)
        self.assertEqual(extra.reservation.status, 'auto_assigned')
        self.assertFalse(has_origin_day_coach_conflict(self.group))


class ConcurrentGroupSplitTests(SplitSetup, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_confirmation_token_creates_at_most_one_group(self):
        token = preview_group_split(**self.service_args(), reservation_id=self.reservation.pk,
                                    selected_ids=[self.second.pk], coach_id=self.beta.pk)['preview_token']
        barrier = Barrier(2)
        results = []

        def worker():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                confirm_group_split(**self.service_args(), token=token)
                results.append('success')
            except SplitBlocked as exc:
                results.append(exc.code)
            except Exception as exc:
                results.append(type(exc).__name__)
            finally:
                close_old_connections()

        workers = [Thread(target=worker) for _ in range(2)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=20)
        self.assertCountEqual(results, ['success', 'stale_preview'])
        self.assertEqual(Reservation.objects.live().filter(group=self.group).count(), 2)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 1)
        print(f'[221 MySQL] {self.id()} assertions passed')

    @skipUnlessDBFeature('has_select_for_update')
    def test_independent_previews_of_same_booking_only_one_commits(self):
        first = self.preview()['preview_token']
        second_actor = User.objects.create_superuser('independent-hq', 'independent@example.test', 'synthetic')
        second = preview_group_split(tenant=self.tenant, user=second_actor, order_id=self.group.pk,
                                     reservation_id=self.reservation.pk, selected_ids=[self.second.pk], coach_id=self.beta.pk)['preview_token']
        self.assertNotEqual(first, second)
        barrier = Barrier(2)
        results = []
        def worker(actor, token):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                confirm_group_split(tenant=self.tenant, user=actor, order_id=self.group.pk, token=token)
                results.append('success')
            except SplitBlocked as exc:
                results.append(exc.code)
            finally:
                close_old_connections()
        workers = [Thread(target=worker, args=(actor, token)) for actor, token in ((self.actor, first), (second_actor, second))]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=30)
        self.assertCountEqual(results, ['success', 'stale_preview'])
        self.assertEqual(Reservation.objects.live().filter(group=self.group).count(), 2)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 1)
        print(f'[221 MySQL] {self.id()} assertions passed')
