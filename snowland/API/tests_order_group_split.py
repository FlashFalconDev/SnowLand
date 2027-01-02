import csv
from datetime import date, datetime, time, timedelta
from io import StringIO
from random import Random
from threading import Barrier, Thread
from unittest.mock import patch
from uuid import uuid4

from django import forms
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import close_old_connections, connection, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_assignment_scope as fixtures
from API.order_group_split import confirm_group_split, preview_group_split
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachPayRule, PayrollLine, PayrollStatement
from Control.models import TenantStaffMembership
from Coursekit.models import CoursePricing, CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot, PaymentAccount, ResortFee
from booking.group_split import SplitBlocked
from booking.lesson_member_origins import has_origin_day_coach_conflict, live_origins
from booking.models import (
    Booking, CancellationRequest, CourseEvaluation, LearnerProfile, MemberDetail, NotificationDelivery, NotificationTemplate,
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
    def test_pre_cutover_lessons_keep_completion_after_split_and_merge(self):
        from API.order_group_merge import merge_reservations, reconciliation_preview
        from Client.models import ModuleInfo, ModuleSetting
        from booking.course_timing import TOKYO

        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA Booking')
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={
            'lesson_completion_first_lesson_date': self.second.date.isoformat(),
        })
        for n in range(2):
            profile = LearnerProfile.objects.create(client=self.tenant, owner=self.actor, name=f'QA Student {n}')
            MemberDetail.objects.create(reservation=self.reservation, user=self.actor, learner=profile,
                insurance_completed_at=timezone.now(), waiver_completed_at=timezone.now())
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        moved_ids = [self.second.pk, self.third.pk]
        preview = self.preview(self.preview_body(ids=moved_ids, coach_id=self.alpha.pk))
        result = self.confirm(preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.data)
        new_id = result.data['data']['new_reservation_id']
        url = f'/api/admin/snowland/orders/{self.group.pk}/'

        def completion_modes():
            rows = self.api.get(url).data['data']['reservations']
            return {row['id']: row['completion_evidence_mode'] for row in rows}

        self.assertEqual(completion_modes(), {self.reservation.pk: 'legacy', new_id: 'legacy'})
        kwargs = dict(tenant=self.tenant, user=self.actor, group_id=self.group.pk,
                      source_id=self.reservation.pk, target_id=new_id)
        plan = reconciliation_preview(**kwargs)
        pairs = [{key: row[key] for key in ('source_member_id', 'target_member_id')} for row in plan['pairs']]
        merge_reservations(**kwargs, reconciliation={'token': plan['token'], 'pairs': pairs})
        self.assertEqual(completion_modes(), {new_id: 'legacy'})

        end = datetime.combine(self.third.date, time(14), tzinfo=TOKYO)
        with patch('django.utils.timezone.now', return_value=end):
            completed = self.api.post(url + 'complete-course/', {'reservation_id': new_id}, format='json')
        self.assertEqual(completed.status_code, 200, completed.data)
        self.assertEqual(Reservation.objects.get(pk=new_id).status, 'completed')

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
                        moved_fields = {'reservation_id', 'one_time_charge_allocations'}
                        self.assertEqual({k: v for k, v in old.items() if k not in moved_fields},
                                         {k: v for k, v in new.items() if k not in moved_fields})
                        self.assertEqual(new['one_time_charge_allocations'], [])
                    self.assertEqual(OrderRevision.objects.get(group=self.group).difference_amount, 0)
                    self.assertTrue(LogEntry.objects.filter(object_id=str(moved.pk), change_message__contains='拆組').exists())
                    self.assertEqual(self.confirm(preview['preview_token']).status_code, 409)
                    self.assertEqual(self.state(), after)
                    transaction.set_rollback(True)
                self.reservation.refresh_from_db()

    def test_split_of_corrected_resort_keeps_billing_origin_in_both_groups(self):
        actual_resort = self.reservation.resort
        for billing_resort in (None, self.other_resort):
            with self.subTest(billing_resort=billing_resort), transaction.atomic():
                Reservation.objects.filter(pk=self.reservation.pk).update(
                    billing_resort=billing_resort, billing_resort_fixed=True,
                )
                preview = self.preview()
                self.assertTrue(preview['can_confirm'], preview)
                response = self.confirm(preview['preview_token'])
                self.assertEqual(response.status_code, 200, response.data)
                rows = self.group.reservations.live().order_by('pk')
                self.assertEqual(rows.count(), 2)
                for row in rows:
                    self.assertEqual(row.resort, actual_resort)
                    self.assertTrue(row.billing_resort_fixed)
                    self.assertEqual(row.billing_resort, billing_resort)
                transaction.set_rollback(True)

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
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                   hourly_rate=100, specified_fee=75, referral_percent=10)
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

    def test_regular_substitution_uses_each_coachs_rule_or_no_rule(self):
        for rates in ((100, 120), (100, None), (None, None)):
            with self.subTest(rates=rates), transaction.atomic():
                for coach, rate in zip((self.alpha, self.beta), rates):
                    if rate is not None:
                        CoachPayRule.objects.create(coach=coach, course_type=self.kind, discipline='snowboard', hourly_rate=rate)
                preview = self.preview()
                self.assertTrue(preview['can_confirm'], preview)
                self.assertEqual(self.confirm(preview['preview_token']).status_code, 200)
                transaction.set_rollback(True)

    def test_free_equipment_selection_and_rental_remain_visible_on_both_days(self):
        for option, needs_equipment in (('assistDuringCourse', True), ('rentWithoutyourself', False)):
            with self.subTest(option=option), transaction.atomic():
                Reservation.objects.filter(pk=self.reservation.pk).update(equipment=option, need_equipment=needs_equipment)
                before = self.state()
                preview = self.preview(self.preview_body(ids=[self.booking.pk], coach_id=self.alpha.pk))
                self.assertTrue(preview['can_confirm'], preview)
                self.assertIsNone(preview['allocation_requirements']['equipment'])
                self.assertEqual(self.state(), before)
                result = self.confirm(preview['preview_token'])
                self.assertEqual(result.status_code, 200, result.data)
                groups = Reservation.objects.filter(group=self.group)
                self.assertEqual(set(groups.values_list('equipment', 'need_equipment')), {(option, needs_equipment)})
                self.assertEqual(self.state()[2:4], before[2:4])
                self.assertEqual(sum(groups.values_list('payment_amount', flat=True)), 4200)
                transaction.set_rollback(True)

    def test_paid_assistance_addon_and_backfilled_coach_fee_preserve_receipt_and_payroll(self):
        from Coach.payroll import calculate_payroll_statement
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard', hourly_rate=100)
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
        rule = CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                          hourly_rate=100, specified_fee=75)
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

    def test_all_separate_financial_blockers_are_reported(self):
        from booking.operations import record_order_revision
        revision = record_order_revision(self.group, user=self.actor, reason='QA ordinary amendment')
        OrderAmendment.objects.create(
            group=self.group, revision=revision, request_key=uuid4(), request_fingerprint='qa',
            previous_total=4200, new_total=4200, difference_amount=0, balance_amount=0, status='no_difference',
        )
        OrderDiscountUsage.objects.create(reservation=self.reservation, rule_id=7, checkout_key=uuid4())
        CancellationRequest.objects.create(group=self.group, reason='other')
        preview = self.preview()
        self.assertEqual({row['code'] for row in preview['blockers']}, {
            'amendment_source_required', 'discount_usage_required', 'cancellation_source_required',
        })
        self.assertIsNone(preview['allocation_requirements'])
        self.assertNotIn('preview_token', preview)

    def test_backfill_permission_rechecked_on_confirm_and_history_masks_amount(self):
        staff = User.objects.create_user('qa-split-staff')
        membership = TenantStaffMembership.objects.create(
            user=staff, client=self.tenant, role='assistant', is_manager=True,
            admin_permissions=['order_view', 'order_edit', 'order_payments'],
        )
        membership.campuses.add(self.campus)
        self.api.force_authenticate(staff)
        Booking.objects.filter(pk=self.second.pk).update(fee_snapshot={'course': 2000, 'coach': 0, 'coach_fee_known': False})
        body = self.preview_body(coach_id=self.alpha.pk)
        body['allocation'] = {'coach_fees': {str(self.second.pk): 350}, 'reference': 'QA-ref'}
        preview = self.preview(body)
        membership.admin_permissions = ['order_view', 'order_edit']
        membership.save(update_fields=['admin_permissions'])
        self.assertEqual(self.api.post(self.split_url, body, format='json').status_code, 403)
        self.assertEqual(self.confirm(preview['preview_token']).status_code, 403)
        self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())
        self.api.force_authenticate(self.actor)
        self.assertEqual(self.confirm(self.preview(body)['preview_token']).status_code, 200)
        self.api.force_authenticate(staff)
        detail = self.api.get(self.url)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertNotIn('original_coach_fee_shift', str(detail.data))
        self.assertNotIn('QA-ref', str(detail.data))
        self.assertNotIn('coach_fees', str(detail.data))

    def test_fault_after_booking_move_rolls_back_new_group_fees_and_audit(self):
        token = self.preview()['preview_token']
        before = self.state()
        with patch('API.order_group_split.LogEntry.objects.create', side_effect=RuntimeError('injected failure')):
            with self.assertRaisesMessage(RuntimeError, 'injected failure'):
                confirm_group_split(**self.service_args(), token=token)
        self.assertEqual(self.state(), before)


class SplitAwardLifecycleTests(SplitSetup, TestCase):
    def setUp(self):
        super().setUp()
        self.template.max_capacity = 4
        self.template.save(update_fields=['max_capacity'])
        pricing = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=10000, peak_season_surcharge=0,
            additional_person_fee=1000, max_capacity=4,
        )
        pricing.templates.add(self.template)
        PaymentAccount.objects.create(client=self.tenant, name='QA', bank_name='QA',
                                      account_number='QA-only', account_holder='QA', is_default=True)
        for kind, amount in [('coach_general', 1000), ('coach_lv2', 1000), ('coach_director', 1000), ('equipment_1to3', 1200)]:
            ResortFee.objects.create(resort=self.resort, fee_type=kind, price=amount)
        self.slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='QA assistance')
        for coach in (self.alpha, self.beta):
            CoachPayRule.objects.create(coach=coach, course_type=self.kind, discipline='snowboard',
                                       hourly_rate=1000, specified_fee=500, assistance_hour_factor='0.5')
        from booking.tests_pricing_modes import add_pool_coaches
        for coach in add_pool_coaches(self.tenant, self.resort, self.kind):
            coach.campuses.add(self.campus)
        self.profiles = [
            LearnerProfile.objects.create(client=self.tenant, owner=self.actor, name=f'QA learner {index}')
            for index in range(2)
        ]
        self.add_roster(self.reservation)

    def add_roster(self, reservation):
        for profile in self.profiles:
            MemberDetail.objects.create(reservation=reservation, user=self.actor, learner=profile,
                                        insurance_data={'full_name': profile.name})

    def set_fees(self, course_coach=(0, 0, 0), *, designated=False, assistance=False):
        for row, fee in zip((self.booking, self.second, self.third), course_coach):
            Booking.objects.filter(pk=row.pk).update(fee_snapshot={'course': 10000, 'coach': fee})
        total = 30000 + sum(course_coach) + (1200 if assistance else 0)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            course_fee=30000, coach_fee=sum(course_coach), is_preferred_coach=designated,
            equipment='purchaseAssistanceTime' if assistance else None, need_equipment=assistance,
            equipment_assistance_time_slot=self.slot if assistance else None, equipment_rental_fee=1200 if assistance else 0,
            total_fee=total, payment_amount=total,
        )
        Payment.objects.filter(pk=self.payment.pk).update(status='paid', DataJSON={'amount': total})

    def split(self, booking, *additional_bookings, equipment=None, reservation=None, coach=None):
        body = self.preview_body([row.pk for row in (booking, *additional_bookings)], (coach or self.alpha).pk)
        if reservation:
            body['reservation_id'] = reservation.pk
        if equipment:
            body['allocation'] = {'equipment_booking_id': equipment.pk}
        preview = self.preview(body)
        self.assertTrue(preview['can_confirm'], preview)
        result = self.confirm(preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.data)
        return Reservation.objects.get(pk=result.data['data']['new_reservation_id'])

    def amendment_confirmation(self, reservation, *, add_lesson=False, remove=(), notify_customer=False, **changes):
        reservation.refresh_from_db()
        lessons = list(reservation.bookings.live().order_by('date', 'start_time'))
        courses = [{'booking_id': row.pk, 'template_id': row.course_template_id or reservation.course_template_id,
                    'date': str(row.date), 'start_time': '09:00', 'end_time': '13:00'} for row in lessons if row.pk not in remove]
        change = {
            'reservation_id': reservation.pk, 'number_of_people': reservation.number_of_people, 'language': reservation.language,
            'equipment': reservation.equipment, 'is_preferred_coach': reservation.is_preferred_coach,
            'preferred_coach_id': reservation.preferred_coach_id if reservation.is_preferred_coach else None, 'courses': courses,
        }
        if reservation.equipment_assistance_time_slot_id:
            change['equipment_assistance_time_slot_id'] = reservation.equipment_assistance_time_slot_id
        if remove:
            change['removed_booking_ids'] = list(remove)
        if add_lesson:
            options = self.api.get(self.url + 'amendment-options/').data['data']['items']
            item = next(row for row in options if row['reservation_id'] == reservation.pk)
            added = {**courses[0], 'booking_id': None, 'date': str(self.third.date + timedelta(days=3))}
            if item.get('lesson_sources'):
                added['source_origin_ids'] = [member['options'][0]['id'] for member in item['lesson_sources']]
                change['lesson_source_token'] = item['lesson_source_token']
            courses.append(added)
        draft = {'changes': [{**change, **changes}]}
        preview = self.api.post(self.url + 'amendment-quote/', draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        return {
            **draft, 'quote_token': preview.data['data']['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA change', 'confirmed': True, 'notify_customer': notify_customer,
        }

    def amend(self, reservation, *, expected_status=201, **changes):
        result = self.api.post(self.url + 'amendment-confirm/', self.amendment_confirmation(reservation, **changes),
                               format='json')
        self.assertEqual(result.status_code, expected_status, result.data)
        return result

    def assert_purchase_change_blocked(self, reservation, **changes):
        from booking.split_history import SPLIT_AMENDMENT_MESSAGE

        reservation.refresh_from_db()
        draft = {'changes': [{
            'reservation_id': reservation.pk,
            'courses': [{'booking_id': row.pk, 'template_id': row.course_template_id,
                         'date': str(row.date), 'start_time': str(row.start_time), 'end_time': str(row.end_time)}
                        for row in reservation.bookings.live()],
            **changes,
        }]}
        before = self.state()
        preview = self.api.post(self.url + 'amendment-quote/', draft, format='json')
        confirm = self.api.post(self.url + 'amendment-confirm/', {
            **draft, 'quote_token': 'stale-preview', 'request_key': str(uuid4()),
            'reason': 'QA purchase change', 'confirmed': True, 'notify_customer': False,
        }, format='json')
        for response in (preview, confirm):
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(str(response.data['detail']), SPLIT_AMENDMENT_MESSAGE)
        self.assertEqual(self.state(), before)

    def test_split_blocks_per_lesson_designation_fee_changes(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        lesson = moved.bookings.live().get()
        for mode in ('charge', 'waive'):
            with self.subTest(mode=mode):
                self.assert_purchase_change_blocked(moved, courses=[{
                    'booking_id': lesson.pk, 'template_id': lesson.course_template_id,
                    'date': str(lesson.date), 'start_time': str(lesson.start_time), 'end_time': str(lesson.end_time),
                    'coach_fee_override': {'mode': mode, 'reason': 'QA 逐堂指定費'},
                }])

    def merge(self, source, target):
        from API.order_group_merge import merge_reservations, reconciliation_preview
        params = dict(tenant=self.tenant, user=self.actor, group_id=self.group.pk,
                      source_id=source.pk, target_id=target.pk)
        plan = reconciliation_preview(**params)
        pairs = [{key: row[key] for key in ('source_member_id', 'target_member_id')} for row in plan['pairs']]
        merge_reservations(**params, reconciliation={'token': plan['token'], 'pairs': pairs})

    def pay(self, coach):
        from Coach.payroll import calculate_payroll_statement
        with transaction.atomic():
            self.group.reservations.live().exclude(status='cancelled').update(status='completed')
            statement = calculate_payroll_statement(coach=coach, campus=self.campus,
                period_start=self.booking.date, period_end=self.third.date + timedelta(days=8))
            result = statement.specified_fees, statement.assistance_pay
            transaction.set_rollback(True)
        return result

    def test_correct_completed_split_resort_preserves_designation_and_sent_payroll(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement

        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.group.reservations.live().update(status='completed')
        target = type(self.resort).objects.create(client=self.tenant, name='QA corrected resort')
        self.campus.resorts.add(target)
        period_end = self.third.date + timedelta(days=1)
        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                                period_start=self.booking.date, period_end=period_end)
        self.assertEqual(statement.specified_fees, 500)
        PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot={
            'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
            'net_amount': statement.total_amount, 'rate': '1',
        })
        statement = publish_statement(statement, period_end + timedelta(days=1))
        self.assertEqual(statement.status, 'review')
        payroll_lines = list(statement.lines.order_by('pk').values())
        lessons = list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values())
        payments = list(self.group.payments.order_by('pk').values())
        notices = list(NotificationDelivery.objects.filter(group=self.group).order_by('pk').values())
        balances = list(self.group.reservations.order_by('pk').values_list('coach_fee', 'total_fee', 'payment_amount'))

        response = self.api.post(self.url + 'correct-course-resort/', {
            'reservation_id': moved.pk, 'resort_id': target.pk, 'reason': 'QA 實際上課地點',
        }, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        moved.refresh_from_db()
        self.assertEqual((self.reservation.resort_id, moved.resort_id, moved.billing_resort_key),
                         (self.resort.pk, target.pk, self.resort.pk))
        self.assertEqual(moved.status, 'completed')
        self.assertEqual(list(Booking.objects.filter(reservation__group=self.group).order_by('pk').values()), lessons)
        self.assertEqual(list(self.group.reservations.order_by('pk').values_list('coach_fee', 'total_fee', 'payment_amount')),
                         balances)
        self.assertEqual(list(self.group.payments.order_by('pk').values()), payments)
        self.assertEqual(list(NotificationDelivery.objects.filter(group=self.group).order_by('pk').values()), notices)
        statement.refresh_from_db()
        self.assertEqual((statement.status, statement.specified_fees), ('review', 500))
        self.assertEqual(list(statement.lines.order_by('pk').values()), payroll_lines)

    def test_adding_a_lesson_increases_the_price_without_duplicating_payroll(self):
        for specified, assistance in ((True, False), (False, True)):
            with self.subTest(specified=specified), transaction.atomic():
                self.set_fees((0, 0, 1000) if specified else (0, 0, 0), designated=specified, assistance=assistance)
                moved = self.split(self.third, equipment=self.third if assistance else None)
                original_fee = moved.coach_fee
                self.amend(moved, add_lesson=True)
                moved.refresh_from_db()
                self.assertEqual(moved.coach_fee - original_fee, 1000 if specified else 0)
                self.assertEqual(self.pay(self.alpha), (500, 0) if specified else (0, 500))
                transaction.set_rollback(True)

    def test_merging_back_then_adding_a_lesson_keeps_each_existing_award_once(self):
        self.set_fees((1000, 0, 0), designated=True, assistance=True)
        moved = self.split(self.third, equipment=self.booking)
        self.merge(moved, self.reservation)
        self.amend(self.reservation, add_lesson=True)
        self.assertEqual(self.pay(self.alpha), (500, 500))

    def mark_imported_assistance(self, anchor):
        self.set_fees()
        Reservation.objects.filter(pk=self.reservation.pk).update(addon_fee=1200, total_fee=31200, payment_amount=31200)
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'import_fingerprint': 'qa-bundle', 'amount': 31200})
        Booking.objects.filter(reservation=self.reservation).update(
            fee_snapshot={'course': 10000, 'coach': 0, 'coach_fee_known': True},
        )
        self.amend(self.reservation, equipment='purchaseAssistanceTime', equipment_assistance_time_slot_id=self.slot.pk,
                   original_equipment_coverage={'booking_id': anchor.pk, 'slot_id': self.slot.pk,
                                                'reference': 'QA fixture', 'reason': 'QA original coverage'})

    def test_verified_bundle_stays_with_its_lesson_and_pays_assistance_once(self):
        self.mark_imported_assistance(self.second)
        self.assertEqual(self.pay(self.alpha), (0, 500))
        moved = self.split(self.second)
        self.reservation.refresh_from_db()
        self.assertEqual((moved.addon_fee, moved.equipment_rental_fee, moved.equipment_assistance_time_slot_id),
                         (1200, 0, self.slot.pk))
        self.assertEqual((self.reservation.addon_fee, self.reservation.equipment_assistance_time_slot_id), (None, None))
        self.assertEqual(self.pay(self.alpha), (0, 500))
        self.assert_purchase_change_blocked(moved, original_equipment_coverage={
            'booking_id': self.second.pk, 'slot_id': self.slot.pk, 'reference': 'QA receipt', 'reason': 'QA review',
        })

    def test_verified_bundle_across_months_pays_once_with_original_service_date(self):
        from API.payroll_display import PayrollConsoleStatementSerializer
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement

        december = (date(2026, 12, 1), date(2026, 12, 31))
        january = (date(2027, 1, 1), date(2027, 1, 31))
        for completed_in_december in (True, False):
            with self.subTest(completed_in_december=completed_in_december), transaction.atomic():
                self.mark_imported_assistance(self.booking)
                moved = self.split(self.third)
                for booking, day in ((self.third, date(2026, 12, 29)), (self.booking, december[1]),
                                     (self.second, january[0])):
                    Booking.objects.filter(pk=booking.pk).update(date=day)
                Reservation.objects.filter(pk=moved.pk).update(status='completed')
                if completed_in_december:
                    Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
                first = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                    period_start=december[0], period_end=december[1])
                PayrollStatement.objects.filter(pk=first.pk).update(settlement_snapshot={
                    'base_amount': first.total_amount, 'base_net_amount': first.total_amount,
                    'net_amount': first.total_amount, 'rate': '1',
                })
                publish_statement(first, max(timezone.localdate(), december[1]) + timedelta(days=1))
                earlier_lines = list(first.lines.filter(line_type='assistance').values())

                Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
                second = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                    period_start=january[0], period_end=january[1])
                self.assertEqual((first.assistance_pay, second.assistance_pay),
                                 (500, 0) if completed_in_december else (0, 500))
                self.assertEqual(earlier_lines, list(first.lines.filter(line_type='assistance').values()))
                if completed_in_december:
                    self.assertFalse(second.lines.filter(line_type='assistance').exists())
                else:
                    line = second.lines.get(line_type='assistance')
                    display = next(row['display_context'] for row in PayrollConsoleStatementSerializer(second).data['lines']
                                   if row['id'] == line.pk)
                    self.assertEqual((display['lesson_date'], display['service_date']), ('2027-01-01', '2026-12-31'))
                    PayrollStatement.objects.filter(pk=second.pk).update(settlement_snapshot={
                        'base_amount': second.total_amount, 'base_net_amount': second.total_amount,
                        'net_amount': second.total_amount, 'rate': '1',
                    })
                    self.assertEqual(publish_statement(second, max(timezone.localdate(), january[1]) + timedelta(days=1)).status,
                                     'review')
                transaction.set_rollback(True)

    def test_split_blocks_designation_changes_including_after_merge(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.second.refresh_from_db()
        records = self.second.one_time_charge_allocations
        self.assert_purchase_change_blocked(moved, is_preferred_coach=True, preferred_coach_id=self.beta.pk,
                                            reprice_coach_fee=True)
        self.assert_purchase_change_blocked(self.reservation, is_preferred_coach=False, preferred_coach_id=None)
        self.assert_purchase_change_blocked(self.reservation, replacement_coach_id=self.beta.pk)
        self.second.refresh_from_db()
        self.assertEqual(self.pay(self.alpha), (500, 0))
        self.assertEqual(self.pay(self.beta), (0, 0))
        self.amend(moved, is_preferred_coach=True, preferred_coach_id=self.alpha.pk, reprice_coach_fee=True)
        self.second.refresh_from_db()
        self.assertEqual(self.second.one_time_charge_allocations, records)
        self.assertEqual(self.pay(self.alpha), (500, 0))
        self.merge(moved, self.reservation)
        self.assert_purchase_change_blocked(self.reservation, preferred_coach_id=self.beta.pk)
        self.assertIn('split_purchase_blocked_reason', self.api.get(self.url + 'amendment-options/').data['data'])
        prices = self.api.get(self.url + 'amendment-option-prices/', {
            'reservation_id': self.reservation.pk, 'field': 'coaches',
        })
        self.assertEqual(prices.status_code, 200, prices.data)
        self.assertEqual(prices.data['data']['coaches'], {})

    def set_imported_designation(self, fees, *, addon=0):
        self.set_fees(fees, designated=True)
        total = 30000 + sum(fees) + addon
        Reservation.objects.filter(pk=self.reservation.pk).update(addon_fee=addon, total_fee=total, payment_amount=total)
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'amount': total, 'import_fingerprint': 'QA-coverage'})
        for row, fee in zip((self.booking, self.second, self.third), fees):
            Booking.objects.filter(pk=row.pk).update(fee_snapshot={
                'course': 10000, 'coach': fee, 'coach_fee_known': True, 'addon': addon if row == self.booking else None,
            })

    def original_addon_coverage(self):
        return {
            'equipment': 'purchaseAssistanceTime', 'equipment_assistance_time_slot_id': self.slot.pk,
            'original_equipment_coverage': {
                'booking_id': self.booking.pk, 'slot_id': self.slot.pk,
                'reference': 'QA service receipt', 'reason': 'QA original addon covers this lesson',
            },
        }

    def assert_coverage_and_designation(self, fees, designation_change, *, fee, difference, coach, award, reassign=False):
        coverage = self.original_addon_coverage()
        for edits in (({**coverage, **designation_change},), (coverage, designation_change),
                      (designation_change, coverage)):
            with self.subTest(edits=len(edits), starts_with_coverage='original_equipment_coverage' in edits[0]), \
                    transaction.atomic():
                self.set_imported_designation(fees, addon=1200)
                for edit in edits:
                    self.amend(self.reservation, **edit)
                self.reservation.refresh_from_db()
                self.assertEqual((self.reservation.addon_fee, self.reservation.equipment_rental_fee, self.reservation.coach_fee),
                                 (1200, 0, fee))
                self.assertEqual(sum(self.group.amendments.values_list('difference_amount', flat=True)), difference)
                if reassign:
                    Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=coach)
                self.assertEqual(self.pay(coach)[0], award)
                self.assertEqual(self.pay(self.alpha if coach == self.beta else self.beta)[0], 0)
                transaction.set_rollback(True)

    def test_marking_addon_and_charging_original_zero_designation_pay_the_new_award(self):
        self.assert_coverage_and_designation((0, 0, 0), {'charge_original_zero_coach_fee': True},
                                             fee=3000, difference=3000, coach=self.alpha, award=500)

    def test_marking_addon_and_repricing_designation_to_a_different_coach_pay_the_new_award(self):
        self.assert_coverage_and_designation((0, 0, 0), {
            'preferred_coach_id': self.beta.pk, 'reprice_coach_fee': True,
        }, fee=3000, difference=3000, coach=self.beta, award=500)

    def test_marking_addon_and_refunding_designation_do_not_pay_a_refunded_award(self):
        self.assert_coverage_and_designation((1000, 1000, 1000), {
            'is_preferred_coach': False, 'preferred_coach_id': None, 'reprice_coach_fee': True,
        }, fee=0, difference=-3000, coach=self.beta, award=0, reassign=True)

    def test_marking_addon_and_removing_designation_without_refund_pay_the_assigned_coach(self):
        self.assert_coverage_and_designation((1000, 1000, 1000), {
            'is_preferred_coach': False, 'preferred_coach_id': None,
        }, fee=3000, difference=0, coach=self.beta, award=500, reassign=True)

    def test_adding_lesson_uses_order_designation_fee_after_split_or_merge(self):
        for fees, expected_designation in (((3000, 0, 0), 1000), ((1000, 1000, 0), 1000), ((0, 0, 0), 0)):
            for shape in ('original', 'split', 'merged'):
                with self.subTest(fees=fees, shape=shape), transaction.atomic():
                    self.set_imported_designation(fees)
                    target = self.reservation
                    if shape != 'original':
                        target = self.split(self.third)
                        if shape == 'merged':
                            self.merge(target, self.reservation)
                            target = self.reservation
                    self.amend(target, add_lesson=True)
                    amendment = self.group.amendments.latest('pk')
                    added = target.bookings.live().get(date=self.third.date + timedelta(days=3))
                    self.assertEqual(amendment.difference_amount, 11000 + expected_designation)
                    self.assertEqual(added.fee_snapshot['coach'], expected_designation)
                    transaction.set_rollback(True)

    def set_independently_purchased_designations(self, first_fees, second_fee, *, waived=False):
        self.set_fees(first_fees, designated=True)
        from booking.lesson_coach_fees import SNAPSHOT_KEY, fee_decision

        for row, fee in zip((self.booking, self.second, self.third), first_fees):
            snapshot = {'course': 11000, 'coach': fee, 'coach_fee_known': True}
            if waived:
                snapshot[SNAPSHOT_KEY] = fee_decision('waive', source='template')
            Booking.objects.filter(pk=row.pk).update(fee_snapshot=snapshot)
        total = 33000 + sum(first_fees)
        Reservation.objects.filter(pk=self.reservation.pk).update(course_fee=33000, total_fee=total, payment_amount=total)
        self.add_independent_charge(day_offsets=(1,), designation_fee=second_fee)

    def test_independent_paid_group_does_not_reprice_zero_or_waived_designation_after_split(self):
        for operation in ('add', 'redate', 'redate_waived'):
            for shape in ('original', 'split', 'merged_back'):
                with self.subTest(operation=operation, shape=shape), transaction.atomic():
                    self.set_independently_purchased_designations((0, 0, 0), 1000, waived=operation == 'redate_waived')
                    target = self.reservation
                    if shape != 'original':
                        child = self.split(self.third)
                        if shape == 'merged_back':
                            self.merge(child, self.reservation)
                        elif operation == 'add':
                            target = child
                    if operation == 'add':
                        self.amend(target, add_lesson=True)
                        added = target.bookings.live().latest('date')
                        self.assertEqual(added.fee_snapshot['coach'], 0)
                    else:
                        courses = [
                            {'booking_id': row.pk, 'template_id': row.course_template_id,
                             'date': str(self.third.date + timedelta(days=5) if row.pk == self.booking.pk else row.date),
                             'start_time': str(row.start_time), 'end_time': str(row.end_time)}
                            for row in self.reservation.bookings.live()
                        ]
                        self.amend(self.reservation, courses=courses)
                    self.assertEqual(self.group.amendments.latest('pk').difference_amount, 11000 if operation == 'add' else 0)
                    self.assertEqual(sum(self.group.reservations.live().values_list('coach_fee', flat=True)), 1000)
                    transaction.set_rollback(True)

    def test_adding_after_two_splits_or_merging_back_uses_only_the_original_purchase(self):
        for first_fees, second_fee, added_fee in (((3000, 0, 0), 0, 1000), ((0, 0, 0), 1000, 0)):
            for shape in ('original', 'split_twice', 'partially_merged_back', 'fully_merged_back'):
                with self.subTest(first_fees=first_fees, second_fee=second_fee, shape=shape), transaction.atomic():
                    self.set_independently_purchased_designations(first_fees, second_fee)
                    target = self.reservation
                    if shape != 'original':
                        child = self.split(self.second, self.third)
                        target = self.split(self.third, reservation=child)
                        if shape in ('partially_merged_back', 'fully_merged_back'):
                            self.merge(target, child)
                            target = child
                        if shape == 'fully_merged_back':
                            self.merge(child, self.reservation)
                            target = self.reservation
                    self.amend(target, add_lesson=True)
                    self.assertEqual(self.group.amendments.latest('pk').difference_amount, 11000 + added_fee)
                    self.assertEqual(target.bookings.live().latest('date').fee_snapshot['coach'], added_fee)
                    self.assertEqual(sum(self.group.reservations.live().values_list('coach_fee', flat=True)),
                                     sum(first_fees) + second_fee + added_fee)
                    transaction.set_rollback(True)

    def test_marked_addon_keeps_original_zero_designation_before_and_after_splitting(self):
        self.set_imported_designation((0, 0, 0), addon=1200)
        self.amend(self.reservation, **self.original_addon_coverage())
        options = self.api.get(self.url + 'amendment-options/').data['data']['items']
        self.assertTrue(options[0]['can_charge_original_zero_coach_fee'])
        draft = {'changes': [{'reservation_id': self.reservation.pk, 'courses': [
            {'booking_id': row.pk, 'template_id': self.template.pk, 'date': str(row.date),
             'start_time': '09:00', 'end_time': '13:00'}
            for row in (self.booking, self.second, self.third)
        ]}]}
        ordinary = self.api.post(self.url + 'amendment-quote/', draft, format='json')
        self.assertEqual(ordinary.status_code, 200, ordinary.data)
        quote = ordinary.data['data']
        self.assertEqual((quote['items'][0]['coach_fee'], quote['items'][0]['equipment_fee'],
                          quote['difference_amount']), (0, 0, 0))
        draft['changes'][0]['charge_original_zero_coach_fee'] = True
        requested = self.api.post(self.url + 'amendment-quote/', draft, format='json')
        self.assertEqual(requested.status_code, 200, requested.data)
        quote = requested.data['data']
        self.assertGreater(quote['items'][0]['coach_fee'], 0)
        self.assertEqual(quote['items'][0]['equipment_fee'], 0)

        self.split(self.second, equipment=self.booking)
        options = self.api.get(self.url + 'amendment-options/').data['data']['items']
        self.assertTrue(all(not item['can_charge_original_zero_coach_fee'] for item in options))
        self.assert_purchase_change_blocked(self.reservation, charge_original_zero_coach_fee=True)
        self.amend(self.reservation)
        self.assertEqual(sum(self.group.reservations.live().values_list('coach_fee', flat=True)), 0)
        self.assertEqual(sum(self.group.reservations.live().values_list('equipment_rental_fee', flat=True)), 0)
        self.assertEqual(sum(self.group.reservations.live().values_list('payment_amount', flat=True)), 31200)

    def substitute_split_coach(self, reservation, original, replacement, reason='QA 原教練無法接課'):
        return self.api.put(self.url, {'action': 'save', 'reservation_updates': [{
            'reservation_id': reservation.pk, 'coach_id': replacement.pk,
            'substitution': {'expected_coach_id': original.pk, 'reason': reason},
        }]}, format='json')

    def test_substitute_keeps_already_published_award_and_pays_new_coach_hours_and_assistance(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement
        from booking.operations import record_order_revision

        self.set_fees((1000, 1000, 0), designated=True, assistance=True)
        moved = self.split(self.second, equipment=self.second)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        record_order_revision(self.group, user=self.actor, reason='QA 原組完課',
                              completed_reservation_id=self.reservation.pk)
        first = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        PayrollStatement.objects.filter(pk=first.pk).update(settlement_snapshot={
            'base_amount': first.total_amount, 'base_net_amount': first.total_amount,
            'net_amount': first.total_amount, 'rate': '1',
        })
        publish_statement(first, self.third.date + timedelta(days=1))
        self.assertEqual((first.course_pay, first.specified_fees, first.assistance_pay), (8000, 500, 0))

        self.alpha.employment_end = self.booking.date
        self.alpha.save(update_fields=['employment_end'])
        CoachPayRule.objects.filter(coach=self.beta).update(hourly_rate=1600)
        moved.refresh_from_db()
        self.second.refresh_from_db()
        price = (moved.coach_fee, moved.equipment_rental_fee, moved.payment_amount)
        allocations = self.second.one_time_charge_allocations
        received = list(self.group.payments.values())
        response = self.substitute_split_coach(moved, self.alpha, self.beta)

        self.assertEqual(response.status_code, 200, response.data)
        moved.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual((moved.preferred_coach_id, moved.is_preferred_coach), (self.beta.pk, True))
        self.assertEqual((moved.coach_fee, moved.equipment_rental_fee, moved.payment_amount), price)
        self.assertEqual(self.second.one_time_charge_allocations, allocations)
        self.assertEqual(list(self.group.payments.values()), received)
        Reservation.objects.filter(pk=moved.pk).update(status='completed')
        record_order_revision(self.group, user=self.actor, reason='QA 代班完課', completed_reservation_id=moved.pk)
        second = calculate_payroll_statement(coach=self.beta, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        self.assertEqual((second.course_pay, second.specified_fees, second.assistance_pay), (6400, 0, 800))

    def test_substitute_who_finishes_first_gets_the_original_designation_award(self):
        from Coach.payroll import calculate_payroll_statement
        from booking.operations import record_order_revision

        self.set_fees((1000, 1000, 0), designated=True, assistance=True)
        moved = self.split(self.second, equipment=self.second)
        self.alpha.availability_status = 'unavailable'
        self.alpha.save(update_fields=['availability_status'])
        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 200, response.data)
        for reservation in (moved, self.reservation):
            Reservation.objects.filter(pk=reservation.pk).update(status='completed')
            record_order_revision(self.group, user=self.actor, reason='QA 完課', completed_reservation_id=reservation.pk)

        first = calculate_payroll_statement(coach=self.beta, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        later = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        self.assertEqual((first.course_pay, first.specified_fees, first.assistance_pay), (4000, 500, 500))
        self.assertEqual((later.course_pay, later.specified_fees, later.assistance_pay), (8000, 0, 0))

    def test_amending_substitute_group_keeps_one_published_designation(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement
        from booking.operations import record_order_revision

        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        record_order_revision(self.group, user=self.actor, reason='QA 原組完課',
                              completed_reservation_id=self.reservation.pk)
        original = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        self.assertEqual(original.specified_fees, 500)
        PayrollStatement.objects.filter(pk=original.pk).update(settlement_snapshot={
            'base_amount': original.total_amount, 'base_net_amount': original.total_amount,
            'net_amount': original.total_amount, 'rate': '1',
        })
        publish_statement(original, self.third.date + timedelta(days=1))

        Coach.objects.filter(pk=self.alpha.pk).update(availability_status='unavailable')
        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 200, response.data)
        self.amend(moved, courses=[{'booking_id': self.second.pk, 'template_id': self.template.pk,
            'date': str(self.third.date + timedelta(days=2)), 'start_time': '09:00', 'end_time': '13:00'}])

        follow_up = self.pay(self.beta)
        original.refresh_from_db()
        self.assertEqual((original.specified_fees, follow_up[0]), (500, 0))

    def assert_waiting_for_staff_after_substitute_rejects(self, *, legacy=False):
        self.set_fees((1000, 1000, 0), designated=True, assistance=True)
        moved = self.split(self.second, equipment=self.second)
        self.alpha.user = User.objects.create_user('qa-reject-disabled-original', is_active=False)
        self.alpha.save(update_fields=['user'])
        substitute_user = User.objects.create_user('qa-reject-substitute', is_superuser=legacy)
        substitute_user.userprofile.is_coach = True
        substitute_user.userprofile.save(update_fields=['is_coach'])
        self.beta.user = substitute_user
        self.beta.availability_status = 'passive'
        self.beta.save(update_fields=['user', 'availability_status'])
        replacement = self.coach()
        moved.refresh_from_db()
        before = (moved.coach_fee, moved.equipment_rental_fee, moved.payment_amount, list(self.group.payments.values()))

        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 200, response.data)
        with patch('booking.scheduler.reassign_single_reservation', return_value=False) as auto_schedule:
            if legacy:
                self.client.force_login(substitute_user)
                rejected = self.client.post(reverse('control:coach_confirm_course'),
                    {'reservation_id': moved.pk, 'action': 'reject'}, content_type='application/json')
                self.assertTrue(rejected.json()['success'], rejected.json())
                message = rejected.json()['message']
            else:
                coach_api = APIClient()
                coach_api.force_authenticate(substitute_user)
                rejected = coach_api.post(f'/api/admin/snowland/coach/confirm/{moved.pk}/',
                                          {'action': 'reject'}, format='json')
                self.assertEqual(rejected.status_code, 200, rejected.data)
                message = rejected.data['msg']
        moved.refresh_from_db()
        self.assertEqual((moved.preferred_coach_id, moved.status, moved.is_preferred_coach),
                         (self.alpha.pk, 'manual_assignment_needed', True))
        self.assertIn('請由行政改派', message)
        auto_schedule.assert_not_called()
        self.assertFalse(moved.bookings.live().filter(is_scheduled=True).exists())
        self.assertTrue(moved.rejected_coaches.filter(pk=self.beta.pk).exists())
        self.assertEqual((moved.coach_fee, moved.equipment_rental_fee, moved.payment_amount,
                          list(self.group.payments.values())), before)
        next_assignment = self.substitute_split_coach(moved, self.alpha, replacement)
        self.assertEqual(next_assignment.status_code, 200, next_assignment.data)

    def test_substitute_rejection_returns_to_staff_without_automatic_scheduling(self):
        self.assert_waiting_for_staff_after_substitute_rejects()

    def test_legacy_substitute_rejection_returns_to_staff_without_automatic_scheduling(self):
        self.assert_waiting_for_staff_after_substitute_rejects(legacy=True)

    def coach_confirmation_api(self, coach, *, legacy=False):
        user = User.objects.create_user(f'qa-confirm-coach-{coach.pk}', email=f'coach-{coach.pk}@example.test',
                                        is_superuser=legacy)
        user.userprofile.is_coach = True
        user.userprofile.save(update_fields=['is_coach'])
        Coach.objects.filter(pk=coach.pk).update(user=user, availability_status='passive')
        client = APIClient()
        client.force_authenticate(user)
        return client

    def confirm_substitution(self, client, reservation, action):
        response = client.post(f'/api/admin/snowland/coach/confirm/{reservation.pk}/', {'action': action}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def substitute_group(self, reservations, coach, **notices):
        detail = self.api.get(self.url).data['data']
        rows = {row['id']: row for row in detail['reservations']}
        return self.api.put(self.url, {
            'action': 'save', 'substitution_version': max(row['version'] for row in detail['revisions']),
            'reservation_updates': [{
                'reservation_id': row.pk, 'coach_id': coach.pk,
                'substitution': {'expected_coach_id': rows[row.pk]['preferred_coach_id'], 'reason': 'QA 改派確認'},
            } for row in reservations], **notices,
        }, format='json')

    def test_unassigned_split_group_can_reselect_previous_coach_after_decline(self):
        self.set_fees(assistance=True)
        moved = self.split(self.second, equipment=self.second)
        confirm = self.coach_confirmation_api(self.beta)
        before = self.state()[2]
        self.assertEqual(self.substitute_group([moved], self.beta).status_code, 200)
        self.confirm_substitution(confirm, moved, 'reject')
        detail = self.api.get(self.url).data['data']['reservations']
        row = next(row for row in detail if row['id'] == moved.pk)
        self.assertIn(self.alpha.pk, [coach['id'] for coach in row['available_coaches']])
        response = self.substitute_group([moved], self.alpha)
        self.assertEqual(response.status_code, 200, response.data)
        moved.refresh_from_db()
        self.assertEqual((moved.preferred_coach_id, moved.status), (self.alpha.pk, 'manually_assigned'))
        self.assertFalse(moved.is_preferred_coach)
        self.assertTrue(moved.bookings.live().get().is_scheduled)
        self.assertEqual(self.state()[2], before)
        self.assertEqual(self.pay(self.alpha), (0, 500))

    def test_same_day_split_can_return_both_groups_after_one_accepts_and_one_declines(self):
        for designated in (True, False):
            with self.subTest(designated=designated), transaction.atomic():
                self.set_fees((1000, 1000, 0) if designated else (0, 0, 0), designated=designated, assistance=True)
                Booking.objects.filter(pk=self.second.pk).update(date=self.booking.date, start_time=time(14), end_time=time(18))
                moved = self.split(self.second, equipment=self.second)
                confirm = self.coach_confirmation_api(self.beta)
                before = self.state()[2]
                self.assertEqual(self.substitute_group([self.reservation, moved], self.beta).status_code, 200)
                self.confirm_substitution(confirm, moved, 'accept')
                self.confirm_substitution(confirm, self.reservation, 'reject')
                detail = self.api.get(self.url).data['data']['reservations']
                for row in detail:
                    self.assertIn(self.alpha.pk, [coach['id'] for coach in row['available_coaches']])
                if designated:
                    response = self.api.post(self.url + f'reservations/{self.reservation.pk}/restore-designated-coach/',
                                             {'coach_id': self.alpha.pk}, format='json')
                else:
                    response = self.substitute_group([self.reservation, moved], self.alpha)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(set(self.group.reservations.live().values_list('preferred_coach_id', 'status')),
                                 {(self.alpha.pk, 'manually_assigned')})
                self.assertFalse(Booking.objects.live().filter(reservation__group=self.group, is_scheduled=False).exists())
                self.assertEqual(self.state()[2], before)
                self.assertEqual(self.pay(self.alpha), (500 if designated else 0, 500))
                self.assertEqual(self.pay(self.beta), (0, 0))
                transaction.set_rollback(True)

    def test_declined_second_substitute_keeps_first_customer_designation(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        third = self.coach()
        confirm = self.coach_confirmation_api(third)
        self.assertEqual(self.substitute_group([moved], self.beta).status_code, 200)
        self.assertEqual(self.substitute_group([moved], third).status_code, 200)
        self.confirm_substitution(confirm, moved, 'reject')
        detail = self.api.get(self.url).data['data']['reservations']
        row = next(row for row in detail if row['id'] == moved.pk)
        self.assertEqual(row['preferred_coach_id'], self.beta.pk)
        substitution = row['split_coach_substitution']
        self.assertTrue(substitution['is_substitute'])
        self.assertEqual((substitution['original_designated_coach_id'], substitution['original_designated_coach_name']),
                         (self.alpha.pk, self.alpha.name))
        self.assertEqual(row['designated_coach_check']['coach_id'], self.alpha.pk)
        self.assertTrue(row['can_restore_designated_coach'])
        route = self.url + f'reservations/{moved.pk}/restore-designated-coach/'
        wrong = self.api.post(route, {'coach_id': self.beta.pk}, format='json')
        self.assertEqual(wrong.status_code, 409, wrong.data)
        restored = self.api.post(route, {'coach_id': self.alpha.pk}, format='json')
        self.assertEqual(restored.status_code, 200, restored.data)
        row = next(row for row in restored.data['data']['reservations'] if row['id'] == moved.pk)
        self.assertEqual(row['preferred_coach_id'], self.alpha.pk)
        self.assertFalse(row['split_coach_substitution']['is_substitute'])

    def test_unspecified_split_group_can_clear_declined_assignment_and_use_ai_scheduling(self):
        for action in ('save', 'schedule'):
            with self.subTest(action=action), transaction.atomic():
                moved = self.split(self.second)
                confirm = self.coach_confirmation_api(self.beta)
                self.assertEqual(self.substitute_group([moved], self.beta).status_code, 200)
                self.confirm_substitution(confirm, moved, 'reject')
                payload = {'action': action, 'reservation_updates': [{'reservation_id': moved.pk, 'coach_id': None}]}
                response = self.api.put(self.url, payload, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                moved.refresh_from_db()
                if action == 'save':
                    self.assertEqual((moved.preferred_coach_id, moved.status), (None, 'created'))
                    self.assertTrue(self.api.get(self.url).data['data']['can_schedule_unassigned'])
                    response = self.api.put(self.url, {'action': 'schedule'}, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                    moved.refresh_from_db()
                self.assertIsNotNone(moved.preferred_coach_id)
                self.assertTrue(moved.bookings.live().get().is_scheduled)
                self.assertFalse(moved.is_preferred_coach)
                transaction.set_rollback(True)

    def assert_resplit_retains_designation(self, *, added_lesson=False):
        self.set_fees((1000, 1000, 0), designated=True)
        if added_lesson:
            Payment.objects.filter(pk=self.payment.pk).update(status='unpaid')
        self.split(self.third)
        Coach.objects.filter(pk=self.alpha.pk).update(availability_status='unavailable')
        first = self.substitute_split_coach(self.reservation, self.alpha, self.beta)
        self.assertEqual(first.status_code, 200, first.data)
        lesson = self.second
        if added_lesson:
            self.amend(self.reservation, add_lesson=True)
            lesson = self.reservation.bookings.live().latest('date')
        resplit = self.split(lesson, coach=self.beta)
        detail = self.api.get(self.url).data['data']['reservations']
        new_group = next(row for row in detail if row['id'] == resplit.pk)

        Coach.objects.filter(pk=self.alpha.pk).update(availability_status='active')
        Coach.objects.filter(pk=self.beta.pk).update(availability_status='unavailable')
        returned = self.substitute_split_coach(resplit, self.beta, self.alpha)
        self.assertEqual(returned.status_code, 200, returned.data)
        audit = OrderRevision.objects.filter(group=self.group, snapshot__has_key='coach_substitution').latest(
            'version').snapshot['coach_substitution']
        self.assertEqual((audit['original_designated_coach_id'], audit['original_designated_coach_name'],
                          audit['previous_coach_id'], audit['replacement_coach_id']),
                         (self.alpha.pk, self.alpha.name, self.beta.pk, self.alpha.pk))
        self.assertTrue(new_group['split_coach_substitution']['is_substitute'])
        detail = self.api.get(self.url).data['data']['reservations']
        new_group = next(row for row in detail if row['id'] == resplit.pk)
        self.assertFalse(new_group['split_coach_substitution']['is_substitute'])

    def test_resplit_substitute_keeps_original_designation_and_original_label(self):
        self.assert_resplit_retains_designation()

    def test_resplit_lesson_added_after_substitution_keeps_original_designation(self):
        self.assert_resplit_retains_designation(added_lesson=True)

    def test_same_day_split_is_reassigned_together_without_moving_unrelated_group(self):
        self.set_fees((1000, 1000, 0), designated=True)
        Booking.objects.filter(pk=self.second.pk).update(date=self.booking.date,
                                                          start_time=time(14), end_time=time(18))
        unrelated = self.split(self.third)
        moved = self.split(self.second)
        Coach.objects.filter(pk=self.alpha.pk).update(availability_status='unavailable')
        before = self.state()
        updates = [{
            'reservation_id': reservation.pk, 'coach_id': self.beta.pk,
            'substitution': {'expected_coach_id': self.alpha.pk, 'reason': 'QA 同日代班'},
        } for reservation in (self.reservation, moved)]
        detail = self.api.get(self.url).data['data']
        version = max(row['version'] for row in detail['revisions'])
        payload = {'action': 'save', 'substitution_version': version, 'reservation_updates': updates}
        refused = self.api.put(self.url, {**payload, 'reservation_updates': updates[:1]}, format='json')
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertEqual(self.state(), before)
        stale = self.api.put(self.url, {**payload, 'substitution_version': version - 1}, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(self.state(), before)
        extra = {**updates[0], 'reservation_id': unrelated.pk}
        refused = self.api.put(self.url, {**payload, 'reservation_updates': [*updates, extra]}, format='json')
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertEqual(self.state(), before)
        response = self.api.put(self.url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(dict(self.group.reservations.live().values_list('pk', 'preferred_coach_id')), {
            self.reservation.pk: self.beta.pk, moved.pk: self.beta.pk, unrelated.pk: self.alpha.pk,
        })
        for row in detail['reservations']:
            if row['id'] in (self.reservation.pk, moved.pk):
                self.assertEqual(row['split_coach_substitution']['reservation_ids'], [self.reservation.pk, moved.pk])
                self.assertIn(self.beta.pk, [coach['id'] for coach in row['available_coaches']])
        self.assertEqual(self.state()[2:4], before[2:4])
        self.assertEqual(sum(self.group.reservations.live().values_list('payment_amount', flat=True)), 32000)
        self.assertEqual((self.pay(self.beta)[0], self.pay(self.alpha)[0]), (500, 0))

    def test_substitution_from_not_yet_employed_coach_checks_replacement_on_lesson_date(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        Coach.objects.filter(pk__in=(self.alpha.pk, self.beta.pk)).update(
            employment_start=self.second.date + timedelta(days=1),
        )
        detail = self.api.get(self.url)
        self.assertEqual(detail.status_code, 200, detail.data)
        row = next(item for item in detail.data['data']['reservations'] if item['id'] == moved.pk)
        self.assertTrue(row['split_coach_substitution']['allowed'])
        self.assertEqual(row['split_coach_substitution']['reason'], '')
        rejected = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn('outside_employment', rejected.data['reason_codes'])
        self.assertIn('教練在上課日期不在職', rejected.data['msg'])

        Coach.objects.filter(pk=self.beta.pk).update(employment_start=self.second.date)
        payments = self.state()[2]
        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 200, response.data)
        moved.refresh_from_db()
        self.assertEqual(moved.preferred_coach_id, self.beta.pk)
        self.assertEqual(self.state()[2], payments)

    def test_substitution_requires_reason_and_blocks_started_lesson_and_scheduling_lock(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        before = self.state()
        response = self.substitute_split_coach(moved, self.alpha, self.beta, ' ')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.state(), before)
        Reservation.objects.filter(pk=moved.pk).update(scheduling_locked=True)
        before = self.state()
        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('已鎖定排課', str(response.data['detail']))
        self.assertEqual(self.state(), before)

        Reservation.objects.filter(pk=moved.pk).update(scheduling_locked=False)
        Booking.objects.filter(pk=self.second.pk).update(date=timezone.localdate() - timedelta(days=2))
        before = self.state()
        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('已有堂次開始上課', str(response.data['detail']))
        self.assertEqual(self.state(), before)

    def test_active_original_coach_can_be_replaced_for_one_group_without_stopping_intake(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        before_payments = list(self.group.payments.values())
        notified = NotificationDelivery.objects.count()
        with self.captureOnCommitCallbacks() as callbacks:
            response = self.substitute_split_coach(moved, self.alpha, self.beta, 'QA 臨時無法授課')
        self.assertEqual(response.status_code, 200, response.data)
        self.alpha.refresh_from_db()
        self.reservation.refresh_from_db()
        moved.refresh_from_db()
        self.assertEqual((self.alpha.availability_status, self.reservation.preferred_coach_id,
                          moved.preferred_coach_id, moved.is_preferred_coach),
                         ('active', self.alpha.pk, self.beta.pk, True))
        self.assertEqual(list(self.group.payments.values()), before_payments)
        self.assertEqual(NotificationDelivery.objects.count(), notified)
        self.assertEqual(callbacks, [])

    def test_active_or_unanswered_substitute_can_be_reselected_and_original_designation_survives(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        Coach.objects.filter(pk=self.alpha.pk).update(availability_status='unavailable')
        third_coach = self.coach()
        for available, status in (('active', 'manually_assigned'), ('passive', 'pending_coach_confirmation')):
            with self.subTest(available=available), transaction.atomic():
                Coach.objects.filter(pk=self.beta.pk).update(availability_status=available)
                first = self.substitute_split_coach(moved, self.alpha, self.beta)
                self.assertEqual(first.status_code, 200, first.data)
                moved.refresh_from_db()
                self.assertEqual(moved.status, status)
                second = self.substitute_split_coach(moved, self.beta, third_coach, 'QA 選擇另一位代班')
                self.assertEqual(second.status_code, 200, second.data)
                moved.refresh_from_db()
                self.assertEqual((moved.preferred_coach_id, moved.is_preferred_coach), (third_coach.pk, True))
                transaction.set_rollback(True)

    def test_substitution_history_exposes_original_previous_replacement_reason_and_actor(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        replacement = self.coach()
        for before, after in ((self.alpha, self.beta), (self.beta, replacement)):
            response = self.substitute_split_coach(moved, before, after, 'QA 教練臨時無法授課')
            self.assertEqual(response.status_code, 200, response.data)
        detail = self.api.get(self.url)
        versions = self.api.get(self.url + 'revisions/')
        self.assertEqual((detail.status_code, versions.status_code), (200, 200))
        for rows in (detail.data['data']['revisions'], versions.data['data']['list']):
            audit = next(row['snapshot']['coach_substitution'] for row in rows
                         if row['snapshot'].get('coach_substitution'))
            self.assertEqual((audit['original_designated_coach_name'], audit['previous_coach_name'],
                              audit['replacement_coach_name'], audit['reason'], audit.get('actor_name')),
                             (self.alpha.name, self.beta.name, replacement.name, 'QA 教練臨時無法授課', 'hq'))

    def test_substitution_emails_only_selected_recipients_after_commit(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.group.user = self.actor
        self.group.save(update_fields=['user'])
        self.beta.user = User.objects.create_user('qa-substitute-mail', email='coach-qa@example.test')
        self.beta.save(update_fields=['user'])
        payload = {'action': 'save', 'notify_customer': True, 'notify_coach': True, 'reservation_updates': [{
            'reservation_id': moved.pk, 'coach_id': self.beta.pk,
            'substitution': {'expected_coach_id': self.alpha.pk, 'reason': 'QA 內部原因'},
        }]}
        with patch('API.order_email_notifications.deliver_order_email') as deliver:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.api.put(self.url, payload, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                deliver.assert_not_called()
        notices = NotificationDelivery.objects.filter(group=self.group, template__event='manual',
                                                      template__channel='email').select_related('template')
        self.assertEqual({notice.recipient for notice in notices}, {'hq@example.test', 'coach-qa@example.test'})
        self.assertEqual({call.args[0] for call in deliver.call_args_list}, {notice.pk for notice in notices})
        self.assertTrue(all('QA 內部原因' not in notice.template.body for notice in notices))

    def test_reselecting_substitute_cancels_unreleased_notice_for_previous_assignment(self):
        from API.order_email_notifications import deliver_order_email

        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.group.user = self.actor
        self.group.save(update_fields=['user'])
        with self.captureOnCommitCallbacks():
            response = self.api.put(self.url, {'action': 'save', 'notify_customer': True, 'reservation_updates': [{
                'reservation_id': moved.pk, 'coach_id': self.beta.pk,
                'substitution': {'expected_coach_id': self.alpha.pk, 'reason': 'QA 等代班確認'},
            }]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        delivery = NotificationDelivery.objects.get(group=self.group, template__event='manual')
        response = self.substitute_split_coach(moved, self.beta, self.coach())
        self.assertEqual(response.status_code, 200, response.data)
        with patch('booking.scheduler.send_gmail') as transport:
            code, _ = deliver_order_email(delivery.pk)
        self.assertEqual(code, 409)
        transport.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'cancelled')

    def test_customer_email_and_inbox_wait_until_both_same_day_groups_are_accepted(self):
        self.group.user = self.actor
        self.group.save(update_fields=['user'])
        Booking.objects.filter(pk=self.second.pk).update(date=self.booking.date, start_time=time(14), end_time=time(18))
        moved = self.split(self.second)
        confirm = self.coach_confirmation_api(self.beta)
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.substitute_group([self.reservation, moved], self.beta, notify_customer=True, notify_coach=True)
                self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual([call.args[2] for call in transport.call_args_list], [f'coach-{self.beta.pk}@example.test'])
            customer = NotificationDelivery.objects.get(group=self.group, recipient=self.actor.email, template__event='manual')
            mirrors = NotificationDelivery.objects.filter(payload__in_app_mirror_of=customer.pk)
            self.assertFalse(mirrors.exists())
            with self.captureOnCommitCallbacks(execute=True):
                self.confirm_substitution(confirm, moved, 'accept')
            self.assertEqual(transport.call_count, 1)
            self.assertFalse(mirrors.exists())
            with self.captureOnCommitCallbacks(execute=True):
                self.confirm_substitution(confirm, self.reservation, 'accept')
            self.assertEqual([call.args[2] for call in transport.call_args_list],
                             [f'coach-{self.beta.pk}@example.test', self.actor.email])
            self.assertEqual(mirrors.count(), 1)
            customer.refresh_from_db()
            self.assertEqual(customer.status, 'sent')

    def test_customer_notice_after_substitute_decline_is_cancelled(self):
        self.group.user = self.actor
        self.group.save(update_fields=['user'])
        moved = self.split(self.second)
        confirm = self.coach_confirmation_api(self.beta)
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.substitute_group([moved], self.beta, notify_customer=True)
                self.assertEqual(response.status_code, 200, response.data)
            with self.captureOnCommitCallbacks(execute=True):
                self.confirm_substitution(confirm, moved, 'reject')
            transport.assert_not_called()
        customer = NotificationDelivery.objects.get(group=self.group, recipient=self.actor.email, template__event='manual')
        self.assertEqual(customer.status, 'cancelled')
        self.assertFalse(NotificationDelivery.objects.filter(payload__in_app_mirror_of=customer.pk).exists())

    def test_legacy_substitute_acceptance_releases_customer_notice_once(self):
        from API.order_email_notifications import deliver_order_email

        self.group.user = self.actor
        self.group.save(update_fields=['user'])
        moved = self.split(self.second)
        self.coach_confirmation_api(self.beta, legacy=True)
        self.beta.refresh_from_db()
        self.client.force_login(self.beta.user)
        route = reverse('control:coach_confirm_course')
        reply = {'reservation_id': moved.pk, 'action': 'accept'}
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.substitute_group([moved], self.beta, notify_customer=True)
                self.assertEqual(response.status_code, 200, response.data)
            customer = NotificationDelivery.objects.get(group=self.group, recipient=self.actor.email, template__event='manual')
            self.assertEqual(deliver_order_email(customer.pk)[0], 202)
            transport.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                accepted = self.client.post(route, reply, content_type='application/json')
                self.assertTrue(accepted.json()['success'], accepted.json())
                repeated = self.client.post(route, reply, content_type='application/json')
                self.assertFalse(repeated.json()['success'], repeated.json())
            transport.assert_called_once()
            self.assertEqual(transport.call_args.args[2], self.actor.email)
            self.assertEqual(NotificationDelivery.objects.filter(payload__in_app_mirror_of=customer.pk).count(), 1)

    def test_reopened_confirmation_invalidates_customer_notice_before_delivery(self):
        self.group.user = self.actor
        self.group.save(update_fields=['user'])
        moved = self.split(self.second)
        confirm = self.coach_confirmation_api(self.beta)
        self.assertEqual(self.substitute_group([moved], self.beta, notify_customer=True).status_code, 200)
        with self.captureOnCommitCallbacks() as callbacks:
            self.confirm_substitution(confirm, moved, 'accept')
        Reservation.objects.filter(pk=moved.pk).update(status='pending_coach_confirmation')
        self.assertEqual(len(callbacks), 1)
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            callbacks[0]()
            transport.assert_not_called()
        customer = NotificationDelivery.objects.get(group=self.group, recipient=self.actor.email, template__event='manual')
        self.assertEqual(customer.status, 'cancelled')
        self.assertFalse(NotificationDelivery.objects.filter(payload__in_app_mirror_of=customer.pk).exists())

    def hold_customer_substitution_notice(self, reservations, *, owner=None):
        self.group.user = owner or self.actor
        self.group.save(update_fields=['user'])
        confirm = self.coach_confirmation_api(self.beta)
        response = self.substitute_group(reservations, self.beta, notify_customer=True)
        self.assertEqual(response.status_code, 200, response.data)
        delivery = NotificationDelivery.objects.get(group=self.group, template__event='manual', recipient=self.group.user.email)
        return confirm, delivery

    def split_same_day_for_notice(self):
        Booking.objects.filter(pk=self.second.pk).update(date=self.booking.date, start_time=time(14), end_time=time(18))
        return self.split(self.second)

    def test_held_customer_notice_renders_current_local_schedule_in_email_and_inbox(self):
        self.set_fees()
        moved = self.split(self.second)
        day = self.second.date + timedelta(days=8)
        with patch('API.order_email_notifications.customer_email_signature', return_value='QA 客服'):
            confirm, delivery = self.hold_customer_substitution_notice([moved])
            self.amend(moved, courses=[{
                'booking_id': self.second.pk, 'template_id': self.template.pk, 'date': str(day),
                'start_time': '10:30', 'end_time': '14:30',
            }])
            with self.captureOnCommitCallbacks() as callbacks:
                self.confirm_substitution(confirm, moved, 'accept')
            # Changes between acceptance and the send callback must also be reflected.
            self.resort.display_name = 'QA 更新後的雪場'
            self.resort.save(update_fields=['display_name'])
            Coach.objects.filter(pk=self.beta.pk).update(name='QA 更新後的教練')
            self.assertEqual(len(callbacks), 1)
            with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
                callbacks[0]()
            email_body = transport.call_args.args[1]
        inbox = NotificationDelivery.objects.get(payload__in_app_mirror_of=delivery.pk).payload['in_app_body']
        for body in (email_body, inbox):
            self.assertIn(f'{day} 10:30–14:30', body)
            self.assertNotIn(str(self.second.date), body)
            self.assertIn('QA 更新後的雪場', body)
            self.assertIn('QA 更新後的教練', body)
        self.assertIn('QA 客服', email_body)
        self.assertNotIn('QA 客服', inbox)

    def test_amendment_releases_held_notice_when_substitute_accepts_directly(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        _, delivery = self.hold_customer_substitution_notice([moved])
        moved.refresh_from_db()
        self.assertEqual(moved.status, 'pending_coach_confirmation')
        self.assertTrue(delivery.payload['substitution_notice']['waiting_for_acceptance'])
        Coach.objects.filter(pk=self.beta.pk).update(availability_status='active')
        day = self.second.date + timedelta(days=8)

        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            with self.captureOnCommitCallbacks(execute=True):
                self.amend(moved, courses=[{
                    'booking_id': self.second.pk, 'template_id': self.template.pk, 'date': str(day),
                    'start_time': '10:30', 'end_time': '14:30',
                }])
        moved.refresh_from_db()
        self.assertEqual((moved.preferred_coach_id, moved.status), (self.beta.pk, 'manually_assigned'))
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        transport.assert_called_once()
        inbox = NotificationDelivery.objects.get(payload__in_app_mirror_of=delivery.pk)
        for body in (transport.call_args.args[1], inbox.payload['in_app_body']):
            self.assertIn(f'{day} 10:30–14:30', body)
            self.assertNotIn(str(self.second.date), body)
        if connection.vendor == 'mysql':
            print(f'[release MySQL] {self.id()} assertions passed')

    def save_substitute_in_django_admin(self, reservation, *, inline, **changes):
        def form_data(form):
            data = {}
            for field in form:
                value = field.value()
                if isinstance(field.field.widget, forms.FileInput) or value is None:
                    continue
                data[field.html_name] = value
                if field.field.show_hidden_initial:
                    data[field.html_initial_name] = value
            return data

        route = 'booking_reservationgroup' if inline else 'booking_reservation'
        url = reverse(f'admin:{route}_change', args=[self.group.pk if inline else reservation.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        data = form_data(page.context['adminform'].form)
        if inline:
            formset = page.context['inline_admin_formsets'][0].formset
            for form in [formset.management_form, *formset.forms]:
                data.update(form_data(form))
            target = next(form for form in formset.forms if form.instance.pk == reservation.pk)
            changes = {target.add_prefix(field): value for field, value in changes.items()}
        response = self.client.post(url, {**data, **changes, '_save': '1'})
        self.assertEqual(response.status_code, 302, response.context and response.context['errors'])

    def test_django_admin_scheduling_releases_held_notice(self):
        self.client.force_login(User.objects.create_superuser('qa-schedule-substitute'))
        for inline in (False, True):
            with self.subTest(inline=inline), transaction.atomic():
                self.set_fees()
                moved = self.split(self.second)
                _, delivery = self.hold_customer_substitution_notice([moved])
                moved.refresh_from_db()
                self.assertEqual(moved.status, 'pending_coach_confirmation')
                self.assertTrue(delivery.payload['substitution_notice']['waiting_for_acceptance'])

                with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
                    with self.captureOnCommitCallbacks(execute=True):
                        self.save_substitute_in_django_admin(moved, inline=inline, status='manually_assigned')
                moved.refresh_from_db()
                self.assertEqual((moved.preferred_coach_id, moved.status), (self.beta.pk, 'manually_assigned'))
                delivery.refresh_from_db()
                self.assertEqual(delivery.status, 'sent')
                transport.assert_called_once()
                self.assertEqual(transport.call_args.args[2], self.actor.email)
                self.assertEqual(NotificationDelivery.objects.filter(payload__in_app_mirror_of=delivery.pk).count(), 1)
                transaction.set_rollback(True)
        if connection.vendor == 'mysql':
            print(f'[release MySQL] {self.id()} assertions passed')

    def test_django_admin_cancels_held_notice_after_status_or_coach_changes(self):
        self.client.force_login(User.objects.create_superuser('qa-cancel-substitute'))
        for inline in (False, True):
            for changes in ({'status': 'cancelled'}, {'status': 'manual_assignment_needed'},
                            {'preferred_coach': self.alpha.pk}):
                with self.subTest(inline=inline, changes=changes), transaction.atomic():
                    self.set_fees()
                    moved = self.split(self.second)
                    _, delivery = self.hold_customer_substitution_notice([moved])
                    with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
                        with self.captureOnCommitCallbacks(execute=True):
                            self.save_substitute_in_django_admin(moved, inline=inline, **changes)
                        transport.assert_not_called()
                    self.assert_replaced_coach_notice_cancelled(moved, delivery)
                    transaction.set_rollback(True)

    def test_substitute_notice_does_not_claim_amendment_payment_is_unchanged(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        Reservation.objects.filter(pk=moved.pk).update(
            discount_amount=1000, total_fee=moved.total_fee - 1000,
            payment_amount=moved.payment_amount - 1000,
        )
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'amount': 31000})
        _, delivery = self.hold_customer_substitution_notice([moved])
        Coach.objects.filter(pk=self.beta.pk).update(availability_status='active')

        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            with self.captureOnCommitCallbacks(execute=True):
                result = self.amend(moved, discount_amount=0, notify_customer=True, courses=[{
                    'booking_id': self.second.pk, 'template_id': self.template.pk,
                    'date': str(self.second.date + timedelta(days=8)), 'start_time': '09:00', 'end_time': '13:00',
                }])
        self.assertEqual(result.data['data']['balance_amount'], 2000)
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(transport.call_count, 2)
        email_body = next(call.args[1] for call in transport.call_args_list if call.args[0] == delivery.template.subject)
        inbox = NotificationDelivery.objects.get(payload__in_app_mirror_of=delivery.pk)
        for body in (email_body, inbox.payload['in_app_body']):
            self.assertIn('更換代班教練不影響費用；訂單金額與付款狀態請登入訂單查看。', body)
            self.assertNotIn('應付與付款不變', body)

    def test_amendment_reports_cancelling_held_notice_to_staff(self):
        self.set_fees()
        moved = self.split(self.second)
        _, delivery = self.hold_customer_substitution_notice([moved])
        changes = {'replacement_coach_id': self.alpha.pk, 'courses': [{
            'booking_id': self.second.pk, 'template_id': self.template.pk,
            'date': str(self.second.date + timedelta(days=8)), 'start_time': '09:00', 'end_time': '13:00',
        }]}
        warning = '原本的代班通知已取消，需要的話請自行通知客人'
        payload = self.amendment_confirmation(moved, **changes)
        url = self.url + 'amendment-confirm/'

        result = self.api.post(url, payload, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        self.assert_replaced_coach_notice_cancelled(moved, delivery)
        self.assertIn(warning, result.data['data']['notice'])
        repeated = self.api.post(url, payload, format='json')
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertIn(warning, repeated.data['data']['notice'])
        next_course = {**changes['courses'][0], 'date': str(self.second.date + timedelta(days=9))}
        self.assertNotIn(warning, self.amend(moved, courses=[next_course]).data['data']['notice'])

    def test_held_customer_notice_is_reported_in_order_and_delivery_views(self):
        moved = self.split(self.second)
        _, delivery = self.hold_customer_substitution_notice([moved])
        detail = self.api.get(self.url).data['data']['reservations']
        by_id = {row['id']: row for row in detail}
        self.assertTrue(by_id[moved.pk]['customer_notice_waiting'])
        self.assertFalse(by_id[self.reservation.pk]['customer_notice_waiting'])
        status = self.api.get(f'/api/admin/snowland/notification-deliveries/{delivery.pk}/')
        self.assertEqual(status.status_code, 200, status.data)
        self.assertTrue(status.data['waiting_for_coach'])

    def test_order_detail_shows_split_substitution_and_local_completion_time(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        confirm, _ = self.hold_customer_substitution_notice([moved])

        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                if accepted:
                    self.confirm_substitution(confirm, moved, 'accept')
                detail = self.api.get(self.url)
                self.assertEqual(detail.status_code, 200, detail.data)
                by_id = {row['id']: row for row in detail.data['data']['reservations']}
                row = by_id[moved.pk]
                substitution = row['split_coach_substitution']
                self.assertTrue(substitution['is_substitute'])
                self.assertEqual(substitution['original_designated_coach_id'], self.alpha.pk)
                self.assertEqual(row['preferred_coach_id'], self.beta.pk)
                self.assertEqual(row['customer_notice_waiting'], not accepted)
                # The 13:00 lesson end in Tokyo is 04:00 UTC.
                self.assertEqual(
                    row['completion_available_at'],
                    f'{self.second.date}T04:00:00+00:00' if accepted else None,
                )
                self.assertEqual(
                    by_id[self.reservation.pk]['completion_available_at'],
                    f'{self.third.date}T04:00:00+00:00',
                )

    def assert_replaced_coach_notice_cancelled(self, reservation, delivery):
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'cancelled')
        detail = self.api.get(self.url)
        self.assertEqual(detail.status_code, 200, detail.data)
        row = next(row for row in detail.data['data']['reservations'] if row['id'] == reservation.pk)
        self.assertFalse(row['customer_notice_waiting'])
        self.assertFalse(NotificationDelivery.objects.filter(payload__in_app_mirror_of=delivery.pk).exists())

    def test_manual_coach_save_cancels_notice_for_replaced_unconfirmed_coach(self):
        self.set_fees()
        moved = self.split(self.second)
        _, delivery = self.hold_customer_substitution_notice([moved])
        for coach_id in (None, self.alpha.pk):
            response = self.api.put(self.url, {
                'action': 'save', 'reservation_updates': [{'reservation_id': moved.pk, 'coach_id': coach_id}],
            }, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            moved.refresh_from_db()
            self.assertEqual(moved.preferred_coach_id, coach_id)
            self.assert_replaced_coach_notice_cancelled(moved, delivery)

    def test_ai_reschedule_settles_notice_against_the_new_assignment(self):
        for keep_coach in (False, True):
            with self.subTest(keep_coach=keep_coach), transaction.atomic():
                self.set_fees()
                moved = self.split(self.second)
                _, delivery = self.hold_customer_substitution_notice([moved])
                coach = self.beta if keep_coach else self.alpha
                if keep_coach:
                    response = self.api.put(self.url, {'action': 'save', 'reservation_updates': [{
                        'reservation_id': self.reservation.pk, 'coach_id': coach.pk,
                    }]}, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                Coach.objects.filter(client=self.tenant).exclude(pk=coach.pk).update(availability_status='unavailable')
                Coach.objects.filter(pk=coach.pk).update(availability_status='active')
                with self.captureOnCommitCallbacks() as callbacks:
                    response = self.api.put(self.url, {'action': 'schedule', 'booking_updates': [{
                        'booking_id': self.second.pk, 'start_time': '10:00', 'end_time': '14:00',
                    }]}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                moved.refresh_from_db()
                self.assertEqual((moved.preferred_coach_id, moved.status), (coach.pk, 'auto_assigned'))
                if keep_coach:
                    self.assertEqual(len(callbacks), 1)
                    with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
                        callbacks[0]()
                        transport.assert_called_once()
                        self.assertIn(f'{self.second.date} 10:00–14:00', transport.call_args.args[1])
                    delivery.refresh_from_db()
                    self.assertEqual(delivery.status, 'sent')
                else:
                    self.assert_replaced_coach_notice_cancelled(moved, delivery)
                transaction.set_rollback(True)

    def test_same_coach_action_cancels_notice_for_replaced_unconfirmed_coach(self):
        self.set_fees()
        moved = self.split(self.second)
        _, delivery = self.hold_customer_substitution_notice([moved])
        response = self.api.post(self.url + 'group-merge/', {
            'source_reservation_id': moved.pk, 'target_reservation_id': self.reservation.pk, 'mode': 'same_coach',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        moved.refresh_from_db()
        self.assertEqual((moved.preferred_coach_id, moved.status), (self.alpha.pk, 'manually_assigned'))
        self.assert_replaced_coach_notice_cancelled(moved, delivery)

    def test_schedule_retries_saved_designation_without_switching_coach_or_losing_notice(self):
        self.set_fees((1000, 1000, 0), designated=True)
        preview = self.preview(self.preview_body([self.second.pk, self.third.pk], self.alpha.pk))
        split = self.confirm(preview['preview_token'])
        self.assertEqual(split.status_code, 200, split.data)
        moved = Reservation.objects.get(pk=split.data['data']['new_reservation_id'])
        confirm, delivery = self.hold_customer_substitution_notice([moved])
        paid = self.state()[2]
        saved = self.api.put(self.url, {'action': 'save', 'booking_updates': [{
            'booking_id': self.second.pk, 'start_time': '10:00', 'end_time': '14:00',
        }]}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        detail = self.api.get(self.url)
        self.assertTrue(detail.data['data']['can_schedule_unassigned'])
        moved.refresh_from_db()
        self.assertEqual((moved.status, moved.preferred_coach_id), ('created', self.beta.pk))
        self.assertTrue(moved.bookings.live().filter(is_scheduled=True).exists())

        Coach.objects.filter(pk=self.beta.pk).update(availability_status='unavailable')
        failed = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(failed.status_code, 400, failed.data)
        moved.refresh_from_db()
        self.assertEqual((moved.status, moved.preferred_coach_id), ('created', self.beta.pk))
        Coach.objects.filter(pk=self.beta.pk).update(availability_status='passive')
        scheduled = self.api.put(self.url, {'action': 'schedule'}, format='json')
        self.assertEqual(scheduled.status_code, 200, scheduled.data)
        moved.refresh_from_db()
        self.assertEqual((moved.status, moved.preferred_coach_id), ('pending_coach_confirmation', self.beta.pk))
        self.assertTrue(moved.is_preferred_coach)
        self.assertFalse(moved.bookings.live().filter(is_scheduled=False).exists())
        self.assertEqual(self.state()[2], paid)
        delivery.refresh_from_db()
        self.assertTrue(delivery.payload['substitution_notice']['waiting_for_acceptance'])
        with self.captureOnCommitCallbacks() as callbacks:
            self.confirm_substitution(confirm, moved, 'accept')
        self.assertEqual(len(callbacks), 1)
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            callbacks[0]()
            transport.assert_called_once()
            self.assertIn(f'{self.second.date} 10:00–14:00', transport.call_args.args[1])

    def test_save_time_change_explains_when_the_held_customer_notice_was_cancelled(self):
        self.set_fees()
        moved = self.split(self.second)
        _, delivery = self.hold_customer_substitution_notice([moved])
        payload = {'action': 'save', 'booking_updates': [{
            'booking_id': self.second.pk, 'start_time': '10:00', 'end_time': '14:00',
        }]}
        saved = self.api.put(self.url, payload, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertIn('原本的代班通知已取消，需要的話請自行通知客人', saved.data['msg'])
        self.assert_replaced_coach_notice_cancelled(moved, delivery)
        payload['booking_updates'][0].update(start_time='11:00', end_time='15:00')
        saved_again = self.api.put(self.url, payload, format='json')
        self.assertEqual(saved_again.status_code, 200, saved_again.data)
        self.assertNotIn('代班通知已取消', saved_again.data['msg'])

    def cancel_insurance_test_group(self, reservation):
        draft = {'reservation_id': reservation.pk}
        quote = self.api.post(self.url + 'partial-cancellation-quote/', draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        cancelled = self.api.post(self.url + 'partial-cancellation-confirm/', {
            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA 取消課程',
        }, format='json')
        self.assertEqual(cancelled.status_code, 201, cancelled.data)

    def test_insurance_roster_and_dates_agree_across_split_cancel_and_merge(self):
        url = '/api/admin/snowland/insurance-records/'
        self.set_fees()
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid')
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=self.actor)
        independent = Reservation.objects.create(group=self.group, number_of_people=2, payment_amount=1000)
        independent_lesson = Booking.objects.create(
            reservation=independent, date=self.third.date + timedelta(days=3), start_time=time(9), end_time=time(13),
        )
        siblings = [
            MemberDetail.objects.create(reservation=independent, user=self.actor, insurance_data={'full_name': f'QA independent {i}'})
            for i in range(2)
        ]
        original_members = list(self.reservation.members.live())
        cases = (
            ('unsplit', (self.booking, self.second, self.third)),
            ('split', (self.booking, self.second, self.third)),
            ('cancel-original', (self.second,)),
            ('cancel-later', (self.booking, self.third)),
            ('cancel-both', ()),
            ('cancel-both-reversed', ()),
            ('merge', (self.booking, self.second, self.third)),
        )
        for scenario, remaining in cases:
            with self.subTest(scenario=scenario), transaction.atomic():
                if scenario != 'unsplit':
                    moved = self.split(self.second)
                    if scenario == 'merge':
                        self.merge(moved, self.reservation)
                    if scenario in ('cancel-original', 'cancel-both'):
                        self.cancel_insurance_test_group(self.reservation)
                    if scenario in ('cancel-later', 'cancel-both', 'cancel-both-reversed'):
                        self.cancel_insurance_test_group(moved)
                    if scenario == 'cancel-both-reversed':
                        self.cancel_insurance_test_group(self.reservation)

                expected = {person.pk: (str(independent_lesson.date),) for person in siblings}
                if remaining:
                    expected.update({person.pk: tuple(str(row.date) for row in remaining) for person in original_members})
                people = {person.pk: person.display_name for person in siblings + original_members}
                for status in ('all', 'missing'):
                    with self.subTest(surface=f'list-{status}'):
                        listed = self.api.get(url, {'status': status, 'page_size': 100})
                        self.assertEqual(listed.status_code, 200, listed.data)
                        rows = listed.data['data']['list']
                        self.assertCountEqual(
                            [(row['id'], tuple(str(day) for day in row['course_dates'])) for row in rows],
                            expected.items(),
                        )
                        self.assertEqual(
                            {day: counts['total'] for day, counts in listed.data['data']['calendar'].items()},
                            {str(row.date): 2 for row in (*remaining, independent_lesson)},
                        )
                with self.subTest(surface='csv'):
                    exported = self.api.get(url, {'status': 'all', 'export': 'csv'})
                    self.assertEqual(exported.status_code, 200)
                    rows = csv.DictReader(StringIO(exported.content.decode('utf-8-sig')))
                    self.assertCountEqual(
                        [(row['學員'], row['課程日期']) for row in rows],
                        [(people[pk], '、'.join(days)) for pk, days in expected.items()],
                    )
                with self.subTest(surface='member'):
                    member_page = self.api.get('/booking/snowland/api/member-center/')
                    self.assertEqual(member_page.status_code, 200, member_page.data)
                    self.assertCountEqual(
                        [(row['id'], tuple(row['course_dates'])) for row in member_page.data['pre_course_forms']],
                        expected.items(),
                    )
                transaction.set_rollback(True)

    @override_settings(SNOWLAND_PUBLIC_PAYMENT_URL='https://qa.example.test/snowland/payment')
    @patch('booking.scheduler.send_gmail', return_value='ok')
    def test_cancelled_original_with_live_split_lesson_allows_correction_and_reminder(self, send):
        from booking.insurance_identity import identity_version

        self.set_fees()
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid')
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=self.actor)
        moved = self.split(self.second)
        Booking.objects.filter(pk=self.second.pk).update(date=timezone.localdate() + timedelta(days=30))
        self.cancel_insurance_test_group(self.reservation)
        TenantStaffMembership.objects.update_or_create(client=self.tenant, user=self.actor, defaults={
            'role': 'hq_admin', 'is_manager': True, 'all_campuses': True,
            'admin_permissions': ['insurance_records', 'insurance_id_correct'],
        })
        member = self.reservation.members.live().first()
        member.insurance_data = {'id_type': 'national_id', 'id_number': 'A123456789'}
        member.save(update_fields=['insurance_data'])
        url = f'/api/admin/snowland/insurance-records/{member.pk}/'
        corrected = self.api.post(url + 'correct-document/', {
            'id_type': 'national_id', 'id_number': 'B123456780', 'reason': 'QA 證件更正',
            'expected_version': identity_version(member.insurance_data),
        }, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        member.refresh_from_db()
        self.assertEqual(member.insurance_data['id_number'], 'B123456780')
        self.assertTrue(self.api.get(url).data['can_remind'])
        preview = self.api.get(url + 'reminder/', {'field': 'insurance'})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertTrue(preview.data['data']['action_url'].endswith(f'?reservation={moved.pk}'))
        sent = self.api.post(url + 'reminder/', {
            'field': 'insurance', 'recipient_email': self.actor.email, 'request_key': str(uuid4()),
        }, format='json')
        self.assertEqual(sent.status_code, 200, sent.data)
        send.assert_called_once()
        inbox = self.api.get('/booking/snowland/api/member-notifications/')
        self.assertEqual(inbox.status_code, 200, inbox.data)
        notice, = [row for row in inbox.data['results'] if row['subject'] == preview.data['data']['subject']]
        self.assertTrue(notice['active'])
        self.assertEqual(notice['action_path'], f'/membership/pre-course-forms?reservation={moved.pk}')

    def test_scheduling_an_edited_group_does_not_retry_an_unedited_saved_designation(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        saved = self.api.put(self.url, {'action': 'save', 'booking_updates': [{
            'booking_id': self.second.pk, 'start_time': '10:00', 'end_time': '14:00',
        }]}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        Coach.objects.filter(pk=self.alpha.pk).update(availability_status='unavailable')
        Reservation.objects.filter(pk=self.reservation.pk).update(
            preferred_coach=None, is_preferred_coach=False, status='created',
        )
        self.reservation.bookings.live().update(is_scheduled=False)
        response = self.api.put(self.url, {'action': 'schedule', 'booking_updates': [{
            'booking_id': self.third.pk, 'start_time': '10:00', 'end_time': '14:00',
        }]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.reservation.refresh_from_db()
        moved.refresh_from_db()
        self.assertIsNotNone(self.reservation.preferred_coach_id)
        self.assertTrue(self.reservation.bookings.live().get(pk=self.third.pk).is_scheduled)
        self.assertEqual((moved.status, moved.preferred_coach_id), ('created', self.alpha.pk))
        self.assertTrue(moved.is_preferred_coach)
        self.assertFalse(moved.bookings.live().get(pk=self.second.pk).is_scheduled)

    def test_whole_order_cancellation_clears_waiting_notice_and_member_merge_blocker(self):
        from Client.models import ClientMemberProfile

        for paid in (True, False):
            with self.subTest(paid=paid), transaction.atomic():
                self.set_fees()
                moved = self.split(self.second)
                source = User.objects.create_user('qa-notice-merge-source', email='qa-merge-source@example.test')
                target = User.objects.create_user('qa-notice-merge-target', email='qa-merge-target@example.test')
                for user in (source, target):
                    ClientMemberProfile.objects.create(client=self.tenant, user=user, referral_code=user.username)
                _, delivery = self.hold_customer_substitution_notice([moved], owner=source)
                operator = User.objects.create_user('qa-notice-merge-operator')
                TenantStaffMembership.objects.create(client=self.tenant, user=operator, role='hq_admin',
                    is_manager=True, all_campuses=True, admin_permissions=['member_directory', 'member_merge'])
                merge_api = APIClient()
                merge_api.force_authenticate(operator)
                route = '/api/admin/snowland/customers/merge/preview/'
                accounts = {'source_id': source.pk, 'target_id': target.pk}
                before = merge_api.post(route, accounts, format='json')
                self.assertEqual(before.status_code, 200, before.data)
                self.assertTrue(any('發送中的通知' in reason for reason in before.data['data']['conflicts']))
                Payment.objects.filter(pk=self.payment.pk).update(
                    status='paid' if paid else 'unpaid', payment_method='credit_card',
                )
                response = self.api.post(self.url + 'cancel/', {
                    'reason': 'schedule', 'cancellation_mode': 'refund' if paid else 'direct',
                }, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                if paid:
                    response = self.api.post(f"/api/admin/snowland/cancellations/{response.data['data']['id']}/process/",
                                             {'status': 'approved'}, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                delivery.refresh_from_db()
                self.assertEqual(delivery.status, 'cancelled')
                after = merge_api.post(route, accounts, format='json')
                self.assertEqual(after.status_code, 200, after.data)
                self.assertFalse(any('發送中的通知' in reason for reason in after.data['data']['conflicts']))
                transaction.set_rollback(True)

    def test_partial_cancellation_sends_only_the_remaining_same_day_group(self):
        for acceptance in ('none', 'remaining', 'both_before_send'):
            with self.subTest(acceptance=acceptance), transaction.atomic():
                self.set_fees()
                Payment.objects.filter(pk=self.payment.pk).update(payment_method='credit_card', DataJSON={
                    'gateway_response': {'Result': {'Amt': 30000}},
                })
                moved = self.split_same_day_for_notice()
                confirm, delivery = self.hold_customer_substitution_notice([self.reservation, moved])
                draft = {'reservation_id': moved.pk}
                with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
                    callbacks = []
                    if acceptance == 'remaining':
                        with self.captureOnCommitCallbacks(execute=True):
                            self.confirm_substitution(confirm, self.reservation, 'accept')
                        transport.assert_not_called()
                    elif acceptance == 'both_before_send':
                        with self.captureOnCommitCallbacks() as callbacks:
                            self.confirm_substitution(confirm, self.reservation, 'accept')
                            self.confirm_substitution(confirm, moved, 'accept')
                    quote = self.api.post(self.url + 'partial-cancellation-quote/', draft, format='json')
                    self.assertEqual(quote.status_code, 200, quote.data)
                    with self.captureOnCommitCallbacks(execute=True):
                        cancelled = self.api.post(self.url + 'partial-cancellation-confirm/', {
                            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
                            'reason': 'QA 部分取消', 'notify_customer': False,
                        }, format='json')
                        self.assertEqual(cancelled.status_code, 201, cancelled.data)
                    if acceptance == 'none':
                        transport.assert_not_called()
                        with self.captureOnCommitCallbacks(execute=True):
                            self.confirm_substitution(confirm, self.reservation, 'accept')
                    for callback in callbacks:
                        callback()
                    transport.assert_called_once()
                    email_body = transport.call_args.args[1]
                inbox = NotificationDelivery.objects.get(payload__in_app_mirror_of=delivery.pk).payload['in_app_body']
                for body in (email_body, inbox):
                    self.assertIn('09:00–13:00', body)
                    self.assertNotIn('14:00–18:00', body)
                delivery.refresh_from_db()
                self.assertEqual(delivery.status, 'sent')
                transaction.set_rollback(True)

    def test_reconciling_groups_cancels_waiting_notice_and_explains_it(self):
        moved = self.split_same_day_for_notice()
        _, delivery = self.hold_customer_substitution_notice([self.reservation, moved])
        route = self.url + 'group-merge/'
        ids = {'source_reservation_id': moved.pk, 'target_reservation_id': self.reservation.pk}
        response = self.api.get(route, {'source': moved.pk, 'reconcile_target': self.reservation.pk})
        self.assertEqual(response.status_code, 200, response.data)
        plan = response.data['data']
        pairs = [{key: row[key] for key in ('source_member_id', 'target_member_id')} for row in plan['pairs']]
        response = self.api.post(route, {**ids, 'mode': 'reconcile', 'preview_token': plan['token'], 'pairs': pairs}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('原本的通知不會寄，需要的話請重新勾選或自行通知', response.data['msg'])
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'cancelled')

    def test_restore_designation_explains_how_to_keep_the_other_same_day_assignment(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split_same_day_for_notice()
        confirm = self.coach_confirmation_api(self.beta)
        self.assertEqual(self.substitute_group([self.reservation, moved], self.beta).status_code, 200)
        for reservation in (self.reservation, moved):
            self.confirm_substitution(confirm, reservation, 'reject')
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        self.reservation.bookings.live().update(is_scheduled=True)
        before = self.state()
        response = self.api.post(self.url + f'reservations/{moved.pk}/restore-designated-coach/',
                                 {'coach_id': self.alpha.pk}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('只統一教練', str(response.data))
        self.assertIn('已排定的那組', str(response.data))
        self.assertEqual(self.state(), before)
        result = self.api.post(self.url + 'group-merge/', {
            'source_reservation_id': moved.pk, 'target_reservation_id': self.reservation.pk, 'mode': 'same_coach',
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        moved.refresh_from_db()
        self.assertEqual((moved.preferred_coach_id, moved.status), (self.alpha.pk, 'manually_assigned'))

    def test_substitution_keeps_normal_qualification_and_conflict_checks(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.alpha.availability_status = 'unavailable'
        self.alpha.save(update_fields=['availability_status'])
        for reason in ('course_type', 'schedule_conflict', 'campus_mismatch', 'outside_employment'):
            with self.subTest(reason=reason), transaction.atomic():
                if reason == 'course_type':
                    CoachCourseLevel.objects.filter(coach=self.beta, course_type=self.kind).delete()
                elif reason == 'campus_mismatch':
                    self.beta.campuses.remove(self.campus)
                elif reason == 'outside_employment':
                    Coach.objects.filter(pk=self.beta.pk).update(employment_end=self.booking.date)
                else:
                    self.second.refresh_from_db()
                    competing = Reservation.objects.create(group=self.group, resort=self.resort,
                        preferred_coach=self.beta, course_type=self.kind, status='manually_assigned')
                    Booking.objects.create(reservation=competing, date=self.second.date,
                        start_time=self.second.start_time, end_time=self.second.end_time, is_scheduled=True)
                before = self.state()
                response = self.substitute_split_coach(moved, self.alpha, self.beta)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(reason, response.data['reason_codes'])
                self.assertEqual(self.state(), before)
                transaction.set_rollback(True)

    def test_split_and_substitution_use_inclusive_coach_employment_dates(self):
        lesson_day = self.second.date
        for field, outside in (('employment_start', lesson_day + timedelta(days=1)),
                               ('employment_end', lesson_day - timedelta(days=1))):
            with self.subTest(field=field), transaction.atomic():
                self.set_fees()
                Coach.objects.filter(pk=self.beta.pk).update(**{field: lesson_day})
                body = self.preview_body([self.second.pk], self.beta.pk)
                allowed = self.preview(body)
                self.assertTrue(allowed['can_confirm'], allowed)

                Coach.objects.filter(pk=self.beta.pk).update(**{field: outside})
                before = self.state()
                expired_preview = self.confirm(allowed['preview_token'])
                self.assertEqual(expired_preview.status_code, 409, expired_preview.data)
                self.assertEqual(expired_preview.data['reason_code'], 'coach_qualification')
                preview = self.preview(body)
                self.assertFalse(preview['can_confirm'], preview)
                self.assertNotIn(self.beta.pk, {coach['id'] for coach in preview['candidate_coaches']})
                self.assertEqual(self.state(), before)

                moved = self.split(self.second)
                Coach.objects.filter(pk=self.alpha.pk).update(employment_end=lesson_day - timedelta(days=1))
                before = self.state()
                blocked = self.substitute_split_coach(moved, self.alpha, self.beta)
                self.assertEqual(blocked.status_code, 400, blocked.data)
                self.assertIn('outside_employment', blocked.data['reason_codes'])
                self.assertEqual(self.state(), before)

                Coach.objects.filter(pk=self.beta.pk).update(**{field: lesson_day})
                accepted = self.substitute_split_coach(moved, self.alpha, self.beta)
                self.assertEqual(accepted.status_code, 200, accepted.data)
                moved.refresh_from_db()
                self.assertEqual(moved.preferred_coach_id, self.beta.pk)
                self.assertEqual(self.state()[2], before[2])
                transaction.set_rollback(True)

    def test_substitution_to_third_coach_preserves_both_audit_versions(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.alpha.availability_status = 'unavailable'
        self.alpha.save(update_fields=['availability_status'])
        gamma = self.coach()
        first = self.substitute_split_coach(moved, self.alpha, self.beta, 'QA 原教練停收')
        self.assertEqual(first.status_code, 200, first.data)

        self.beta.user = User.objects.create_user('qa-substitute-retired', is_active=False)
        self.beta.save(update_fields=['user'])
        stale = self.substitute_split_coach(moved, self.alpha, gamma)
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertIn('原授課教練已變更', str(stale.data['detail']))
        second = self.substitute_split_coach(moved, self.beta, gamma, 'QA 代班帳號已停用')
        self.assertEqual(second.status_code, 200, second.data)
        moved.refresh_from_db()
        self.assertEqual(moved.preferred_coach_id, gamma.pk)

        versions = OrderRevision.objects.filter(group=self.group, snapshot__has_key='coach_substitution').order_by('version')
        entries = [version.snapshot['coach_substitution'] for version in versions]
        self.assertEqual([version.created_by_id for version in versions], [self.actor.pk, self.actor.pk])
        self.assertEqual([(entry['original_designated_coach_id'], entry['previous_coach_id'],
                           entry['replacement_coach_id'], entry['reason']) for entry in entries], [
            (self.alpha.pk, self.alpha.pk, self.beta.pk, 'QA 原教練停收'),
            (self.alpha.pk, self.beta.pk, gamma.pk, 'QA 代班帳號已停用'),
        ])
        for entry in entries:
            self.assertEqual((entry['actor_id'], entry['booking_ids']), (self.actor.pk, [self.second.pk]))
            self.assertIsNotNone(datetime.fromisoformat(entry['recorded_at']).utcoffset())

    def test_unsplit_order_retains_existing_manual_transfer_and_cannot_use_special_substitution(self):
        self.set_fees()
        self.alpha.availability_status = 'unavailable'
        self.alpha.save(update_fields=['availability_status'])
        before = self.state()
        special = self.substitute_split_coach(self.reservation, self.alpha, self.beta)
        self.assertEqual(special.status_code, 409, special.data)
        self.assertIn('只有曾經拆組', str(special.data['detail']))
        self.assertEqual(self.state(), before)
        existing = self.api.put(self.url, {'action': 'save', 'reservation_updates': [{
            'reservation_id': self.reservation.pk, 'coach_id': self.beta.pk,
        }]}, format='json')
        self.assertEqual(existing.status_code, 200, existing.data)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.preferred_coach_id, self.reservation.status, self.reservation.payment_amount),
                         (self.beta.pk, 'manually_assigned', 30000))
        self.assertFalse(OrderRevision.objects.filter(group=self.group, snapshot__has_key='coach_substitution').exists())

    def test_substitution_uses_order_edit_permission_and_waits_for_passive_coach(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        self.alpha.user = User.objects.create_user('qa-inactive-original', is_active=False)
        self.alpha.save(update_fields=['user'])
        coach_user = User.objects.create_user('qa-passive-substitute')
        coach_user.userprofile.is_coach = True
        coach_user.userprofile.save(update_fields=['is_coach'])
        self.beta.user = coach_user
        self.beta.availability_status = 'passive'
        self.beta.save(update_fields=['user', 'availability_status'])

        operator = User.objects.create_user('qa-substitution-editor')
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=operator, role='assistant',
            is_manager=True, all_campuses=True, admin_permissions=['order_view'])
        self.api.force_authenticate(operator)
        self.assertNotIn('split_coach_substitution', str(self.api.get(self.url).data))
        denied = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(denied.status_code, 403, denied.data)

        membership.admin_permissions = ['order_view', 'order_edit']
        membership.save(update_fields=['admin_permissions'])
        detail = self.api.get(self.url)
        self.assertEqual(detail.status_code, 200, detail.data)
        options = next(row for row in detail.data['data']['reservations'] if row['id'] == moved.pk)
        self.assertTrue(options['split_coach_substitution']['allowed'])
        self.assertNotIn(self.alpha.pk, [row['id'] for row in options['available_coaches']])
        self.assertTrue(next(row for row in options['available_coaches'] if row['id'] == self.beta.pk)['requires_confirmation'])

        response = self.substitute_split_coach(moved, self.alpha, self.beta)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('等待教練接受', response.data['msg'])
        moved.refresh_from_db()
        self.assertEqual(moved.status, 'pending_coach_confirmation')
        self.api.force_authenticate(coach_user)
        accepted = self.api.post(f'/api/admin/snowland/coach/confirm/{moved.pk}/', {'action': 'accept'}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        moved.refresh_from_db()
        self.assertEqual(moved.status, 'manually_assigned')

    def test_split_keeps_employment_warning_without_suggesting_designation_removal(self):
        self.set_fees((1000, 1000, 0), designated=True)
        self.split(self.second)
        self.alpha.employment_end = self.booking.date - timedelta(days=1)
        self.alpha.save(update_fields=['employment_end'])
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=False)
        self.reservation.refresh_from_db()
        courses = [
            {'booking_id': booking.pk, 'template_id': booking.course_template_id,
             'date': str(booking.date), 'start_time': '09:00', 'end_time': '13:00'}
            for booking in self.reservation.bookings.live().order_by('date')
        ]
        preview = self.api.post(self.url + 'amendment-quote/', {'changes': [{
            'reservation_id': self.reservation.pk, 'courses': courses,
        }]}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        availability = preview.data['data']['items'][0]['coach_availability']
        self.assertTrue(availability['blocked'])
        self.assertIn(self.alpha.name, availability['message'])
        self.assertIn(str(self.booking.date), availability['message'])
        self.assertNotIn('也可改為不指定', availability['message'])
        self.assertEqual(availability['coach_conflicts'][0]['reason_codes'], ['outside_employment'])

    def test_split_blocks_assistance_purchase_but_allows_assignment_and_free_options(self):
        self.set_fees(assistance=True)
        moved = self.split(self.second, equipment=self.booking)
        self.assert_purchase_change_blocked(moved, equipment='purchaseAssistanceTime',
                                            equipment_assistance_time_slot_id=self.slot.pk)
        self.assert_purchase_change_blocked(self.reservation, equipment='ownWithoutAssistance',
                                            equipment_assistance_time_slot_id=None)
        self.assert_purchase_change_blocked(self.reservation, equipment_assistance_time_slot_id=None)
        self.amend(moved, equipment='ownWithoutAssistance')
        response = self.api.put(self.url, {'action': 'save', 'reservation_updates': [
            {'reservation_id': moved.pk, 'coach_id': self.beta.pk},
        ]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.pay(self.alpha), (0, 500))
        self.assertEqual(self.pay(self.beta), (0, 0))

    def test_only_real_order_split_evidence_disables_purchase_controls(self):
        from booking.operations import record_order_revision
        from booking.split_history import SPLIT_AUDIT_PREFIX, was_manually_split

        self.set_fees()
        second_order_group, _ = self.add_independent_charge()
        rate = {'is_preferred_coach': True, 'preferred_coach_id': self.beta.pk, 'reprice_coach_fee': True}
        record_order_revision(self.group, user=self.actor, reason=(SPLIT_AUDIT_PREFIX +
            f'{{"new_reservation_id":{second_order_group.pk}, "moved_booking_ids":[{self.third.pk}]}}'))
        self.assertFalse(was_manually_split(self.group))
        self.assertNotIn('split_purchase_blocked_reason', self.api.get(self.url + 'amendment-options/').data['data'])
        with transaction.atomic():
            self.amend(self.reservation, **rate)
            transaction.set_rollback(True)
        self.split(self.third)
        self.assertTrue(was_manually_split(self.group))
        self.assert_purchase_change_blocked(second_order_group, is_preferred_coach=False, preferred_coach_id=None)

    def test_deleted_split_actor_does_not_remove_purchase_protection(self):
        from booking.split_history import SPLIT_AUDIT_PREFIX

        self.set_fees()
        leaver = User.objects.create_superuser('qa-split-leaver', password='QA-only')
        self.api.force_authenticate(leaver)
        moved = self.split(self.third)
        self.api.force_authenticate(self.actor)
        revision = OrderRevision.objects.get(group=self.group, reason__startswith=SPLIT_AUDIT_PREFIX)
        self.assertEqual(revision.created_by_id, leaver.pk)
        log = LogEntry.objects.get(user=leaver, change_message__startswith=SPLIT_AUDIT_PREFIX)
        leaver.delete()
        revision.refresh_from_db()
        self.assertIsNone(revision.created_by_id)
        self.assertFalse(LogEntry.objects.filter(pk=log.pk).exists())

        self.assert_purchase_change_blocked(moved, is_preferred_coach=True, preferred_coach_id=self.alpha.pk)

    def test_removing_the_last_lesson_of_a_purchase_keeps_its_award_inactive(self):
        for state in ('split', 'merged_back', 'merged_only'):
            for edit in ('redate', 'add', 'remove', 'discount', 'unchanged'):
                with self.subTest(state=state, edit=edit), transaction.atomic():
                    self.set_fees((1000, 1000, 1000), designated=True)
                    other, (removed,) = self.add_independent_charge(day_offsets=(1,))
                    Payment.objects.filter(pk=self.payment.pk).update(status='unpaid')
                    self.merge(other, self.reservation)
                    moved = self.split(self.third) if state != 'merged_only' else None
                    self.amend(self.reservation, remove=[removed.pk])
                    self.assertEqual(self.pay(self.alpha), (500, 0))
                    if state == 'merged_back':
                        self.merge(moved, self.reservation)

                    rows = list(self.reservation.bookings.live().order_by('date', 'pk'))
                    changes = {}
                    if edit == 'redate':
                        courses = [{'booking_id': row.pk, 'template_id': row.course_template_id,
                                    'date': str(row.date), 'start_time': '09:00', 'end_time': '13:00'} for row in rows]
                        courses[-1]['date'] = str(self.third.date + timedelta(days=4))
                        changes['courses'] = courses
                    elif edit == 'remove':
                        changes['remove'] = [rows[-1].pk]
                    elif edit == 'discount':
                        changes['discount_amount'] = 100
                    self.amend(self.reservation, add_lesson=edit == 'add', **changes)
                    self.assertEqual(self.pay(self.alpha), (500, 0))
                    transaction.set_rollback(True)

    def test_merging_original_independent_charges_and_splitting_back_restores_two_awards(self):
        self.set_fees((1000, 0, 0), designated=True)
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                           course_template=self.template, max_ability_level='no_exp')
        Reservation.objects.filter(pk=other.pk).update(
            number_of_people=2, preferred_coach=self.alpha, is_preferred_coach=True, status='manually_assigned',
            course_fee=10000, coach_fee=1000, total_fee=11000, payment_amount=11000,
        )
        row = Booking.objects.create(reservation=other, date=self.third.date + timedelta(days=1),
                                     start_time=time(9), end_time=time(13), is_scheduled=True,
                                     course_template=self.template, fee_snapshot={'course': 10000, 'coach': 1000})
        self.add_roster(other)
        self.assertEqual(self.pay(self.alpha), (1000, 0))
        self.merge(other, self.reservation)
        self.assertEqual(self.pay(self.alpha), (500, 0))
        self.assertEqual(self.split(row).pk, other.pk)
        self.assertEqual(self.pay(self.alpha), (1000, 0))

    def add_independent_charge(self, *, equipment=False, day_offsets=(1, 2), designation_fee=1000):
        other = Reservation.objects.create(group=self.group, resort=self.resort, course_type=self.kind,
                                           course_template=self.template, max_ability_level='no_exp')
        course_fee = 10000 * len(day_offsets)
        per_lesson_coach_fee = 0 if equipment else designation_fee
        coach_fee = per_lesson_coach_fee * len(day_offsets)
        equipment_fee = 1200 if equipment else 0
        total = course_fee + coach_fee + equipment_fee
        Reservation.objects.filter(pk=other.pk).update(
            number_of_people=2, preferred_coach=self.alpha, is_preferred_coach=not equipment,
            status='manually_assigned', course_fee=course_fee, coach_fee=coach_fee,
            equipment_rental_fee=equipment_fee, need_equipment=equipment,
            equipment='purchaseAssistanceTime' if equipment else None,
            equipment_assistance_time_slot=self.slot if equipment else None,
            equipment_assistance_time_label=self.slot.label if equipment else '',
            total_fee=total, payment_amount=total,
        )
        rows = [Booking.objects.create(
            reservation=other, date=self.third.date + timedelta(days=offset),
            start_time=time(9), end_time=time(13), is_scheduled=True, course_template=self.template,
            fee_snapshot={'course': 10000, 'coach': per_lesson_coach_fee},
        ) for offset in day_offsets]
        self.add_roster(other)
        receipt = sum(self.group.reservations.live().values_list('payment_amount', flat=True))
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'amount': receipt})
        return other, rows

    def test_seeded_split_merge_keeps_both_original_fees(self):
        self.set_fees((1000, 1000, 0), designated=True)
        other, rows = self.add_independent_charge()
        reference = self.pay(self.alpha)
        self.assertEqual(reference, (1000, 0))
        child = self.split(Random(0).choice(rows), reservation=other)
        self.assertEqual(self.pay(self.alpha), reference)
        self.merge(self.reservation, child)
        self.assertEqual(self.pay(self.alpha), reference)
        self.split(self.second, reservation=child)
        self.assertEqual(self.pay(self.alpha), reference)

    def test_fixed_seed_round_trips_match_unsplit_control_by_charge(self):
        from API.order_group_merge import MergeBlocked
        from Coach.payroll import calculate_payroll_statement
        from booking.one_time_charges import awaiting_split

        states = 0
        for seed in (0, 1, 2):
            with self.subTest(seed=seed), transaction.atomic():
                random = Random(seed)
                self.set_fees((1000, 1000, 0), designated=True)
                other, _ = self.add_independent_charge()
                control = self.pay(self.alpha)
                original_ids = (self.reservation.pk, other.pk)
                expected = {f'{self.group.pk}:specified:{pk}': 500 for pk in original_ids}
                trace = []
                for _ in range(16):
                    reservations = list(self.group.reservations.live().order_by('pk'))
                    groups = {group: list(group.bookings.live().order_by('pk')) for group in reservations}
                    candidates = [group for group, rows in groups.items() if len(rows) > 1]
                    if candidates and (len(groups) == 1 or random.choice((True, False))):
                        group = random.choice(candidates)
                        lesson = random.choice(groups[group])
                        child = self.split(lesson, reservation=group)
                        trace.append(('split', group.pk, lesson.pk, child.pk))
                    elif len(groups) > 1:
                        source, target = random.sample(reservations, 2)
                        try:
                            self.merge(source, target)
                        except MergeBlocked:
                            continue
                        trace.append(('merge', source.pk, target.pk))
                    else:
                        continue
                    with transaction.atomic():
                        self.group.reservations.live().update(status='completed')
                        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                            period_start=self.booking.date, period_end=self.third.date + timedelta(days=8))
                        lines = list(statement.lines.filter(line_type='specified').values_list('booking_id', 'metadata', 'total_amount'))
                        merged = list(Booking.objects.live().filter(reservation__group=self.group))
                        if any(awaiting_split(lesson) for lesson in merged):
                            self.assertEqual(statement.specified_fees, 500, trace)
                            self.assertEqual({entry['key'] for lesson in merged for entry in lesson.one_time_charge_allocations or ()
                                              if entry['kind'] == 'specified'}, set(expected), trace)
                            states += 1
                            transaction.set_rollback(True)
                            continue
                        got = {}
                        for pk, metadata, amount in lines:
                            # One untouched independent group may still use the ordinary payroll path.
                            key = metadata.get('charge_key')
                            if key is None:
                                original = Booking.objects.get(pk=pk).reservation_id
                                key = f'{self.group.pk}:specified:{original}'
                            self.assertNotIn(key, got, trace)
                            got[key] = amount
                        self.assertEqual(got, expected, trace)
                        self.assertEqual((statement.specified_fees, statement.assistance_pay), control, trace)
                        transaction.set_rollback(True)
                    states += 1
                transaction.set_rollback(True)
        self.assertGreaterEqual(states, 30)
        print(f'[card 194] fixed-seed accepted states={states}, missing=0, duplicate=0')

    def test_paid_equipment_returns_to_each_original_group(self):
        self.set_fees(assistance=True)
        other, rows = self.add_independent_charge(equipment=True)
        self.merge(other, self.reservation)
        self.assertEqual(self.pay(self.alpha), (0, 500))
        body = self.preview_body([row.pk for row in rows], self.alpha.pk)
        preview = self.preview(body)
        self.assertTrue(preview['can_confirm'], preview)
        self.assertEqual(self.confirm(preview['preview_token']).status_code, 200)
        services = self.group.reservations.live().order_by('pk').values_list(
            'equipment_rental_fee', 'equipment', 'equipment_assistance_time_slot_id',
        )
        self.assertEqual(list(services), [(1200, 'purchaseAssistanceTime', self.slot.pk)] * 2)
        self.assertEqual(self.pay(self.alpha), (0, 1000))

    def test_whole_group_date_change_keeps_released_equipment_price_and_both_identities(self):
        self.set_fees(assistance=True)
        other, _ = self.add_independent_charge(equipment=True)
        self.merge(other, self.reservation)
        rows = self.reservation.bookings.live().order_by('date')
        courses = [{'booking_id': row.pk, 'template_id': self.template.pk, 'date': str(row.date + timedelta(days=14)),
                    'start_time': '09:00', 'end_time': '13:00'} for row in rows]
        self.amend(self.reservation, courses=courses)
        self.reservation.refresh_from_db()
        self.third.refresh_from_db()
        self.assertEqual(self.reservation.equipment_rental_fee, 1200)
        self.assertEqual(self.pay(self.alpha), (0, 500))
        from booking.one_time_charges import recorded_equipment
        services = recorded_equipment(list(self.reservation.bookings.live()))
        self.assertEqual(len({entry['key'] for _, entry in services}), 2)
        self.assertEqual(sum(entry['amount'] for _, entry in services), 1200)

    def test_whole_mixed_group_redesignation_remains_available(self):
        self.set_fees((1000, 1000, 1000), designated=True)
        other, _ = self.add_independent_charge()
        self.merge(other, self.reservation)
        self.amend(self.reservation, is_preferred_coach=True, preferred_coach_id=self.beta.pk, reprice_coach_fee=True)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.coach_fee, 5000)
        self.assertEqual(self.pay(self.beta), (500, 0))

    def test_legacy_merge_does_not_double_pay_and_only_split_is_blocked(self):
        self.set_fees((1000, 1000, 0), designated=True)
        other, rows = self.add_independent_charge()
        self.merge(other, self.reservation)
        Booking.objects.filter(reservation__group=self.group).update(one_time_charge_allocations=None)
        self.assertEqual(self.pay(self.alpha), (500, 0))
        preview = self.preview(self.preview_body([rows[1].pk], self.alpha.pk))
        self.assertFalse(preview['can_confirm'])
        blocker = next(row for row in preview['blockers'] if row['code'] == 'legacy_merge_charge_source_required')
        self.assertIn(self.group.order_number, blocker['message'])
        self.amend(self.reservation)
        self.assertTrue(all(row.one_time_charge_allocations is None for row in self.reservation.bookings.live()))

    def test_legacy_merge_without_original_equipment_slot_affects_only_split(self):
        self.set_fees(assistance=True)
        other, rows = self.add_independent_charge(equipment=True)
        self.merge(other, self.reservation)
        Booking.objects.filter(reservation__group=self.group).update(one_time_charge_allocations=None)
        body = self.preview_body([row.pk for row in rows], self.alpha.pk)
        preview = self.preview(body)
        self.assertFalse(preview['can_confirm'])
        self.assertIn('legacy_merge_charge_source_required', {row['code'] for row in preview['blockers']})
        self.assertEqual(self.pay(self.alpha), (0, 500))
        self.assertIsNone(preview['allocation_requirements'])

    def test_charge_identity_is_private_in_order_history_and_payroll(self):
        from API.admin_serializers import PayrollLineAdminSerializer
        from Coach.payroll import calculate_payroll_statement

        self.set_fees((1000, 1000, 0), designated=True)
        self.split(self.second)
        actor = User.objects.create_user('qa-order-reader')
        staff = TenantStaffMembership.objects.create(client=self.tenant, user=actor, role='assistant',
            is_manager=True, all_campuses=False, admin_permissions=['order_view'])
        staff.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(actor)
        for suffix in ('', 'revisions/'):
            response = api.get(self.url + suffix)
            self.assertEqual(response.status_code, 200, response.data)
            for name in ('charge_key', 'charge_order_id', 'one_time_charge_allocations'):
                self.assertNotIn(name, response.content.decode())
        self.group.reservations.live().update(status='completed')
        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        line = statement.lines.get(line_type='specified')
        self.assertIn('charge_key', line.metadata)
        self.assertEqual(PayrollLineAdminSerializer(line).data['metadata'], {'discipline': 'snowboard'})
        self.api.force_login(self.actor)
        form = self.api.get(f'/admin/booking/booking/{self.booking.pk}/change/')
        self.assertEqual(form.status_code, 200)
        self.assertNotContains(form, 'one_time_charge_allocations')

    def test_published_charge_query_count_is_constant(self):
        from Coach.course_summary import summarize_course_payroll

        self.set_fees((1000, 1000, 0), designated=True)
        self.split(self.second)
        queryset = Booking.objects.live().filter(reservation__group=self.group).select_related(
            'reservation__course_type__category', 'reservation__course_template', 'reservation__group',
            'course_template__course_type__category',
        )
        counts = []
        for size in (1, 8):
            key = queryset.get(pk=self.booking.pk).one_time_charge_allocations[0]
            Booking.objects.bulk_create([Booking(
                reservation=self.reservation, date=self.third.date + timedelta(days=offset),
                start_time=time(9), end_time=time(13), course_template=self.template,
                one_time_charge_allocations=[{**key, 'rank': 50 + offset}],
            ) for offset in range(size)])
            with CaptureQueriesContext(connection) as summary:
                summarize_course_payroll(queryset.all(), coach=self.alpha)
            with CaptureQueriesContext(connection) as payroll:
                self.pay(self.alpha)
            counts.append((len(summary), sum('charge_order_id' in item['sql'] for item in summary),
                           sum('charge_order_id' in item['sql'] and 'SELECT' in item['sql'] for item in payroll)))
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[0][1:], (1, 1))

    def test_split_blocks_redesignation_bundled_with_date_change(self):
        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        CoachCourseLevel.objects.filter(coach=self.beta, course_type=self.kind).update(price_level='Lv2')
        ResortFee.objects.filter(resort=self.resort, fee_type='coach_lv2').update(price=1600)
        row = {'booking_id': self.second.pk, 'template_id': self.template.pk,
               'date': str(self.third.date + timedelta(days=4)), 'start_time': '09:00', 'end_time': '13:00'}
        self.assert_purchase_change_blocked(moved, is_preferred_coach=True, preferred_coach_id=self.beta.pk,
                                            reprice_coach_fee=True, courses=[row])
        self.amend(moved, courses=[row])
        moved.refresh_from_db()
        self.assertEqual(moved.coach_fee, 1000)
        self.assertEqual(self.pay(self.alpha), (500, 0))
        self.assertEqual(self.pay(self.beta), (0, 0))

    def test_already_published_shared_award_is_not_paid_next_period(self):
        from Coach.payroll import calculate_payroll_statement

        self.set_fees((1000, 1000, 0))
        moved = self.split(self.second)
        later = self.third.date + timedelta(days=14)
        Booking.objects.filter(pk__in=(self.booking.pk, self.third.pk)).update(date=later)
        Reservation.objects.filter(pk=moved.pk).update(status='completed')
        published = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.second.date, period_end=self.second.date)
        self.assertEqual(published.specified_fees, 500)
        PayrollStatement.objects.filter(pk=published.pk).update(status='paid')
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=self.beta, status='completed')
        second = calculate_payroll_statement(coach=self.beta, campus=self.campus, period_start=later, period_end=later)
        self.assertEqual(second.specified_fees, 0)

    def test_first_completed_group_keeps_unpublished_shared_award_across_periods(self):
        from Coach.payroll import calculate_payroll_statement
        from booking.operations import record_order_revision

        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        Booking.objects.filter(pk=self.second.pk).update(date=date(2026, 12, 31))
        Booking.objects.filter(pk=self.booking.pk).update(date=date(2027, 1, 1))
        Booking.objects.filter(pk=self.third.pk).update(date=date(2027, 1, 2))
        Reservation.objects.filter(pk=moved.pk).update(status='completed')
        record_order_revision(self.group, user=self.actor, reason='QA first group completed',
                              completed_reservation_id=moved.pk)
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=self.beta, status='completed')
        record_order_revision(self.group, user=self.actor, reason='QA second group completed',
                              completed_reservation_id=self.reservation.pk)

        january = calculate_payroll_statement(coach=self.beta, campus=self.campus,
            period_start=date(2027, 1, 1), period_end=date(2027, 1, 31))
        december = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=date(2026, 12, 1), period_end=date(2026, 12, 31))
        self.assertEqual((december.specified_fees, january.specified_fees), (500, 0))

    def test_later_period_can_pay_a_charge_anchored_to_an_earlier_lesson(self):
        from API.payroll_display import PayrollConsoleStatementSerializer
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement

        self.set_fees((1000, 0, 0), designated=True, assistance=True)
        self.split(self.third, equipment=self.booking)
        Booking.objects.filter(pk=self.booking.pk).update(date=date(2026, 12, 31))
        Booking.objects.filter(pk=self.second.pk).update(date=date(2027, 1, 1))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=date(2027, 1, 1), hourly_rate=1600,
                                    certification_level='QA next period', specified_fee=500,
                                    assistance_hour_factor='0.5')
        def calculate(start, end):
            return calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                               period_start=start, period_end=end)

        def publish(statement):
            PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot={
                'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
                'net_amount': statement.total_amount, 'rate': '1',
            })
            return publish_statement(statement, max(timezone.localdate(), statement.period_end) + timedelta(days=1))

        earlier = calculate(date(2026, 12, 1), date(2026, 12, 31))
        later = calculate(date(2027, 1, 1), date(2027, 1, 31))
        self.assertEqual((later.specified_fees, later.assistance_pay), (500, 500))
        self.assertEqual(set(later.lines.filter(line_type__in=('specified', 'assistance')).values_list(
            'booking_id', flat=True,
        )), {self.second.pk})
        assistance = later.lines.get(line_type='assistance')
        self.assertEqual(assistance.metadata['lesson_date'], '2027-01-01')
        self.assertEqual(assistance.metadata['service_date'], '2026-12-31')
        display = next(row['display_context'] for row in PayrollConsoleStatementSerializer(later).data['lines']
                       if row['id'] == assistance.pk)
        self.assertEqual((display['lesson_date'], display['service_date']), ('2027-01-01', '2026-12-31'))
        self.assertEqual(publish(later).status, 'review')
        with self.assertRaisesMessage(ValueError, '請重新計算草稿'):
            publish(earlier)
        earlier = calculate(date(2026, 12, 1), date(2026, 12, 31))
        self.assertEqual((earlier.specified_fees, earlier.assistance_pay), (0, 0))

    def test_split_assistance_uses_the_previous_day_rate_when_sent_on_time_or_next_month(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement

        service_lesson = date(2026, 12, 31)
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        self.split(self.third, equipment=self.booking)
        Booking.objects.filter(pk=self.booking.pk).update(date=service_lesson)
        Booking.objects.filter(pk=self.second.pk).update(date=date(2027, 1, 1))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=service_lesson, certification_level='lesson-day',
                                    hourly_rate=1200, assistance_hour_factor='0.5')

        for start, end in ((date(2026, 12, 1), service_lesson), (date(2027, 1, 1), date(2027, 1, 31))):
            with self.subTest(start=start), transaction.atomic():
                statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                                        period_start=start, period_end=end)
                self.assertEqual((statement.course_pay, statement.assistance_pay), (4800, 500))
                line = statement.lines.get(line_type='assistance')
                self.assertEqual(line.unit_amount, 1000)
                self.assertEqual(line.metadata['service_date'], '2026-12-30')
                self.assertTrue(line.metadata['charge_key'])
                PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot={
                    'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
                    'net_amount': statement.total_amount, 'rate': '1',
                })
                deadline = max(timezone.localdate(), end) + timedelta(days=1)
                self.assertEqual(publish_statement(statement, deadline).status, 'review')
                transaction.set_rollback(True)

    def preview_moving_assistance_at_pay_rule_boundary(self, effective_date):
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        self.second.date = self.booking.date + timedelta(days=2)
        self.second.save(update_fields=['date'])
        self.third.date = self.booking.date + timedelta(days=4)
        self.third.save(update_fields=['date'])
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=effective_date, certification_level='assistance-boundary',
                                    hourly_rate=1200, assistance_hour_factor='0.5')
        self.assertEqual(self.pay(self.alpha), (0, 500))
        body = self.preview_body([self.second.pk], self.alpha.pk)
        return self.preview({**body, 'allocation': {'equipment_booking_id': self.second.pk}})

    def test_split_rejects_moving_assistance_to_a_higher_service_day_rate(self):
        before = list(self.group.reservations.values_list('pk', flat=True))
        preview = self.preview_moving_assistance_at_pay_rule_boundary(self.booking.date)

        self.assertFalse(preview['can_confirm'], preview)
        self.assertIn('payroll_source_required', {blocker['code'] for blocker in preview['blockers']})
        self.assertEqual(list(self.group.reservations.values_list('pk', flat=True)), before)

    def test_split_allows_moving_assistance_when_both_service_days_use_the_same_rate(self):
        preview = self.preview_moving_assistance_at_pay_rule_boundary(self.booking.date + timedelta(days=2))

        self.assertTrue(preview['can_confirm'], preview)
        response = self.confirm(preview['preview_token'])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.pay(self.alpha), (0, 500))

    def test_split_rejects_reanchoring_assistance_when_the_original_service_day_has_no_rule(self):
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.filter(coach=self.alpha).update(
            effective_from=self.booking.date, assistance_hour_factor=0,
        )
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=self.third.date + timedelta(days=3),
                                    certification_level='later-assistance', hourly_rate=1000,
                                    assistance_hour_factor='0.5')

        service_date = self.booking.date - timedelta(days=1)
        for coach in (self.alpha, self.beta):
            with self.subTest(coach=coach.name):
                body = self.preview_body([self.second.pk], coach.pk)
                body['allocation'] = {'equipment_booking_id': self.second.pk}
                preview = self.preview(body)
                self.assertFalse(preview['can_confirm'], preview)
                blockers = {blocker['code']: blocker['message'] for blocker in preview['blockers']}
                self.assertIn(f'裝備協助尚未設定薪資規則（{service_date}），請先設定時薪',
                              blockers['payroll_source_required'])

    def test_split_assistance_backpay_requires_a_pay_rule_on_the_original_service_day(self):
        from Coach.payroll import calculate_payroll_statement

        lesson_day = date(2026, 12, 31)
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        self.split(self.third, equipment=self.booking)
        Booking.objects.filter(pk=self.booking.pk).update(date=lesson_day)
        Booking.objects.filter(pk=self.second.pk).update(date=date(2027, 1, 1))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        CoachPayRule.objects.filter(coach=self.alpha).update(effective_from=lesson_day)

        with self.assertRaisesMessage(ValueError, '裝備協助尚未設定薪資規則（2026-12-30），請先設定時薪'):
            calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                        period_start=date(2027, 1, 1), period_end=date(2027, 1, 31))
        self.assertFalse(PayrollStatement.objects.filter(coach=self.alpha).exists())

    def test_backpay_for_a_split_group_within_one_month_uses_the_service_rate_at_publication(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement

        first_lesson = date(2027, 1, 10)
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        self.split(self.third, equipment=self.booking)
        Booking.objects.filter(pk=self.booking.pk).update(date=first_lesson)
        Booking.objects.filter(pk=self.second.pk).update(date=date(2027, 1, 20))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=first_lesson, certification_level='lesson-day',
                                    hourly_rate=1200, assistance_hour_factor='0.5')

        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                                period_start=date(2027, 1, 16), period_end=date(2027, 1, 31))
        line = statement.lines.get(line_type='assistance')
        self.assertEqual((line.total_amount, line.unit_amount, line.metadata['service_date']), (500, 1000, '2027-01-09'))
        PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot={
            'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
            'net_amount': statement.total_amount, 'rate': '1',
        })
        deadline = max(timezone.localdate(), statement.period_end) + timedelta(days=1)
        self.assertEqual(publish_statement(statement, deadline).status, 'review')

    def test_split_assistance_publication_reports_the_missing_service_day(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement

        lesson_day = date(2027, 1, 10)
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        self.split(self.third, equipment=self.booking)
        Booking.objects.filter(pk=self.booking.pk).update(date=lesson_day)
        Booking.objects.filter(pk=self.second.pk).update(date=date(2027, 1, 20))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                                period_start=date(2027, 1, 16), period_end=date(2027, 1, 31))
        line = statement.lines.get(line_type='assistance')
        self.assertEqual(line.total_amount, 500)
        self.assertIn('charge_key', line.metadata)
        PayrollStatement.objects.filter(pk=statement.pk).update(settlement_snapshot={
            'base_amount': statement.total_amount, 'base_net_amount': statement.total_amount,
            'net_amount': statement.total_amount, 'rate': '1',
        })
        original_rule = CoachPayRule.objects.get(coach=self.alpha)
        CoachPayRule.objects.filter(pk=original_rule.pk).update(is_active=False)
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=lesson_day, certification_level='no-assistance',
                                    hourly_rate=1000, assistance_hour_factor=0)

        deadline = max(timezone.localdate(), statement.period_end) + timedelta(days=1)
        with self.assertRaisesMessage(ValueError, '裝備協助尚未設定薪資規則（2027-01-09），請先設定時薪'):
            publish_statement(statement, deadline)
        statement.refresh_from_db()
        self.assertEqual(statement.status, 'draft')
        self.assertEqual(statement.lines.get(pk=line.pk).total_amount, 500)
        CoachPayRule.objects.filter(pk=original_rule.pk).update(is_active=True)
        self.assertEqual(publish_statement(statement, deadline).status, 'review')

    def test_split_same_month_backpay_does_not_pay_when_service_day_has_zero_hours(self):
        from Coach.payroll import calculate_payroll_statement

        first_lesson = date(2027, 1, 10)
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        self.split(self.third, equipment=self.booking)
        Booking.objects.filter(pk=self.booking.pk).update(date=first_lesson)
        Booking.objects.filter(pk=self.second.pk).update(date=date(2027, 1, 20))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        CoachPayRule.objects.filter(coach=self.alpha).update(assistance_hour_factor=0)
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                    effective_from=first_lesson, certification_level='lesson-day',
                                    hourly_rate=1200, assistance_hour_factor='0.5')

        statement = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
                                                period_start=date(2027, 1, 16), period_end=date(2027, 1, 31))
        self.assertEqual(statement.assistance_pay, 0)
        self.assertFalse(statement.lines.filter(line_type='assistance').exists())

    def test_published_assistance_cannot_be_refunded_through_an_amendment(self):
        from Coach.payroll import calculate_payroll_statement

        self.set_fees(assistance=True)
        self.split(self.third, equipment=self.booking)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        published = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.booking.date)
        self.assertEqual(published.assistance_pay, 500)
        PayrollStatement.objects.filter(pk=published.pk).update(status='paid')
        original_line = published.lines.get(line_type='assistance')
        original_key = original_line.metadata['charge_key']

        later = self.third.date + timedelta(days=14)
        Booking.objects.filter(pk=self.booking.pk).update(date=later)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        self.assert_purchase_change_blocked(self.reservation, equipment='ownWithoutAssistance',
                                            equipment_assistance_time_slot_id=None)
        self.amend(self.reservation)
        self.booking.refresh_from_db()
        self.assertEqual([entry['key'] for entry in self.booking.one_time_charge_allocations], [original_key])
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        following = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=later, period_end=later)
        self.assertEqual(following.assistance_pay, 0)
        original_line.refresh_from_db()
        self.assertEqual((original_line.metadata['charge_key'], original_line.total_amount), (original_key, 500))

    def test_first_recorded_completion_wins_even_when_both_groups_are_complete(self):
        from Coach.payroll import calculate_payroll_statement
        from booking.operations import record_order_revision

        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        for reservation in (moved, self.reservation):
            Reservation.objects.filter(pk=reservation.pk).update(status='completed')
            record_order_revision(self.group, user=self.actor, completed_reservation_id=reservation.pk)

        result = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.booking.date, period_end=self.third.date)
        self.assertEqual(result.specified_fees, 500)
        self.assertEqual(result.lines.get(line_type='specified').booking_id, self.second.pk)

    def test_django_admin_reservation_form_cannot_bypass_split_policy(self):
        from django.forms import modelform_factory
        from booking.admin import ReservationAdminForm
        from booking.split_history import SPLIT_AMENDMENT_MESSAGE

        self.set_fees((1000, 1000, 0), designated=True)
        moved = self.split(self.second)
        form_class = modelform_factory(Reservation, form=ReservationAdminForm, fields=(
            'group', 'is_preferred_coach', 'preferred_coach', 'equipment', 'equipment_assistance_time_slot',
        ))
        form = form_class({
            'group': self.group.pk, 'initial-group': self.group.pk,
            'is_preferred_coach': True, 'initial-is_preferred_coach': True,
            'preferred_coach': self.beta.pk, 'initial-preferred_coach': self.alpha.pk,
        }, instance=moved)
        self.assertFalse(form.is_valid())
        self.assertIn(SPLIT_AMENDMENT_MESSAGE, form.non_field_errors())

    def test_ambiguous_rules_do_not_affect_another_coachs_page_or_pay(self):
        from Coach.course_summary import summarize_course_payroll

        self.set_fees((1000, 1000, 0))
        moved = self.split(self.second)
        Reservation.objects.filter(pk=moved.pk).update(preferred_coach=self.beta)
        repeated = CoachPayRule.objects.get(coach=self.alpha)
        repeated.pk = None
        repeated.certification_level = 'QA repeat'
        repeated.save()
        bookings = Booking.objects.live().filter(reservation__group=self.group)
        own = summarize_course_payroll(bookings.filter(reservation__preferred_coach=self.alpha), coach=self.alpha)
        self.assertEqual(own['estimated']['unresolved_specified_count'], 1)
        other = summarize_course_payroll(bookings.filter(reservation__preferred_coach=self.beta), coach=self.beta)
        self.assertEqual(other['estimated']['unresolved_specified_count'], 0)
        self.assertEqual(self.pay(self.beta), (0, 0))

    def test_equipment_substitution_accepts_missing_coach_rule(self):
        self.set_fees(assistance=True)
        CoachPayRule.objects.filter(coach=self.beta).delete()
        moved = self.split(self.second, equipment=self.second, coach=self.beta)
        self.assertEqual(moved.preferred_coach_id, self.beta.pk)
        self.assertEqual(moved.equipment_assistance_time_slot_id, self.slot.pk)
        with self.assertRaisesMessage(ValueError, '尚未設定薪資規則'):
            self.pay(self.beta)

    def test_split_keeps_original_assistance_lesson_without_original_coachs_service_rule(self):
        self.set_fees(assistance=True)
        EquipmentAssistanceTimeSlot.objects.filter(pk=self.slot.pk).update(day_type='previous_day')
        CoachPayRule.objects.filter(coach=self.alpha).update(effective_from=self.booking.date)

        body = self.preview_body([self.third.pk], self.alpha.pk)
        body['allocation'] = {'equipment_booking_id': self.booking.pk}
        preview = self.preview(body)
        self.assertTrue(preview['can_confirm'], preview)

        moved = self.split(self.booking, equipment=self.booking, coach=self.beta)
        self.assertEqual(moved.preferred_coach_id, self.beta.pk)
        self.assertEqual(self.pay(self.alpha), (0, 0))
        self.assertEqual(self.pay(self.beta), (0, 500))

    def test_first_split_checks_the_released_award_when_the_coach_is_unchanged(self):
        self.set_fees(assistance=True)
        CoachPayRule.objects.create(coach=self.alpha, course_type=self.kind, discipline='snowboard',
                                   certification_level='QA later', hourly_rate=2000, assistance_hour_factor='0.5',
                                   effective_from=self.second.date)
        self.assertEqual(self.pay(self.alpha), (0, 500))
        body = self.preview_body([self.second.pk], self.alpha.pk)
        body['allocation'] = {'equipment_booking_id': self.second.pk}
        preview = self.preview(body)
        self.assertIn('payroll_source_required', {row['code'] for row in preview['blockers']})
        self.assertIn('把協助改掛在改薪前的堂次就能拆', str(preview['blockers']))
        body['allocation'] = {'equipment_booking_id': self.booking.pk}
        self.assertTrue(self.preview(body)['can_confirm'])

    def test_assignment_date_and_time_edits_keep_the_charge_once(self):
        for change in ({}, {'date': self.third.date + timedelta(days=4)},
                       {'start_time': '13:00', 'end_time': '17:00'}):
            with self.subTest(change=change), transaction.atomic():
                date_change = 'date' in change
                self.set_fees((0, 1000, 0), designated=date_change)
                moved = self.split(self.second)
                self.second.refresh_from_db()
                original = self.second.one_time_charge_allocations
                if date_change:
                    self.amend(moved, courses=[{
                        'booking_id': self.second.pk, 'template_id': self.template.pk,
                        'date': str(change['date']), 'start_time': '09:00', 'end_time': '13:00',
                    }])
                    moved.refresh_from_db()
                    self.assertEqual(moved.coach_fee, 1000)
                else:
                    result = self.api.put(self.url, {
                        'action': 'save',
                        'booking_updates': [{'booking_id': self.second.pk, **change}] if change else [],
                        'reservation_updates': [{'reservation_id': moved.pk, 'coach_id': self.beta.pk}],
                    }, format='json')
                    self.assertEqual(result.status_code, 200, result.data)
                self.second.refresh_from_db()
                self.assertEqual(self.second.one_time_charge_allocations, original)
                owner, other = (self.alpha, self.beta) if date_change else (self.beta, self.alpha)
                self.assertEqual(self.pay(owner), (500, 0))
                self.assertEqual(self.pay(other), (0, 0))
                transaction.set_rollback(True)

    def test_coach_summary_agrees_with_single_settlement_award(self):
        from Coach.course_summary import summarize_course_payroll
        self.set_fees((1000, 1000, 0), designated=True)
        self.split(self.second)
        bookings = Booking.objects.live().filter(reservation__group=self.group, reservation__preferred_coach=self.alpha)
        summary = summarize_course_payroll(bookings, coach=self.alpha)['estimated']['disciplines']['snowboard']
        self.assertEqual(summary['specified_count'], 1)
        self.assertEqual(summary['specified_amount'], self.pay(self.alpha)[0])

    def test_partial_and_whole_cancellation_keep_the_ledger_and_end_eligibility(self):
        self.set_fees((1000, 1000, 0), assistance=True)
        moved = self.split(self.second, equipment=self.second)
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid')
        bookings = Booking.objects.filter(reservation__group=self.group).order_by('pk')
        recorded = list(bookings.values_list('pk', 'one_time_charge_allocations'))
        draft = {'reservation_id': moved.pk}
        quote = self.api.post(self.url + 'partial-cancellation-quote/', draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        cancelled = self.api.post(self.url + 'partial-cancellation-confirm/', {
            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA cancellation', 'notify_customer': False,
        }, format='json')
        self.assertEqual(cancelled.status_code, 201, cancelled.data)
        self.assertEqual(self.pay(self.alpha), (500, 0))
        self.assertEqual(list(bookings.values_list('pk', 'one_time_charge_allocations')), recorded)

        cancelled = self.api.post(self.url + 'cancel/', {'reason': 'schedule', 'cancellation_mode': 'direct'}, format='json')
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        self.assertEqual(self.pay(self.alpha), (0, 0))
        self.assertEqual(list(bookings.values_list('pk', 'one_time_charge_allocations')), recorded)

    def test_remove_after_split_archives_lesson_and_keeps_original_evidence(self):
        from booking.lesson_member_origins import live_origins, origins_for_booking
        self.set_fees((1000, 1000, 1000), designated=True)
        self.split(self.third)
        before_sources = list(origins_for_booking(self.booking).values())
        receipt = self.state()[2]
        self.assertTrue(before_sources)
        self.amend(self.reservation, remove=[self.booking.pk])
        self.assertFalse(Booking.objects.live().filter(pk=self.booking.pk).exists())
        self.assertTrue(Booking.all_objects.get(pk=self.booking.pk).is_deleted)
        self.assertEqual(list(origins_for_booking(self.booking).values()), before_sources)
        self.assertFalse(live_origins().filter(booking=self.booking).exists())
        self.assertEqual(self.state()[2], receipt)

    def test_protected_removal_rolls_back_finances_and_archived_lesson(self):
        self.set_fees((1000, 1000, 1000), designated=True)
        self.split(self.third)
        before = self.state()
        with patch('snowland.soft_delete.SoftDeleteQuerySet.delete', side_effect=ProtectedError('QA evidence', [])):
            result = self.amend(self.reservation, remove=[self.booking.pk], expected_status=409)
        self.assertIn('原訂單未變更', str(result.data['detail']))
        self.assertEqual(self.state(), before)
        self.assertTrue(Booking.objects.live().filter(pk=self.booking.pk).exists())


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
    def test_concurrent_publication_claims_original_charge_once(self):
        from Coach.payroll import calculate_payroll_statement
        from Coach.payroll_review import publish_statement, withdraw_statement
        from Coach.payroll_settlement import save_settlement

        for coach in (self.alpha, self.beta):
            CoachPayRule.objects.create(coach=coach, course_type=self.kind, discipline='snowboard',
                                        hourly_rate=1000, specified_fee=500)
        Reservation.objects.filter(pk=self.reservation.pk).update(coach_fee=200, payment_amount=4400, total_fee=4400)
        for row, course in ((self.booking, 1000), (self.second, 2000)):
            Booking.objects.filter(pk=row.pk).update(fee_snapshot={'course': course, 'coach': 100})
        preview = self.preview(self.preview_body([self.second.pk], self.alpha.pk))
        self.assertTrue(preview['can_confirm'], preview)
        self.assertEqual(self.confirm(preview['preview_token']).status_code, 200)
        self.second.refresh_from_db()
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=None, status='created')
        Reservation.objects.filter(pk=self.second.reservation_id).update(status='completed')
        first = calculate_payroll_statement(coach=self.alpha, campus=self.campus,
            period_start=self.second.date, period_end=self.second.date)
        later = self.third.date + timedelta(days=12)
        self.booking.date = later
        self.booking.save(update_fields=['date'])
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=self.beta, status='completed')
        second = calculate_payroll_statement(coach=self.beta, campus=self.campus,
            period_start=later, period_end=later)
        self.assertEqual((first.specified_fees, second.specified_fees), (500, 500))
        for statement in (first, second):
            save_settlement(statement, {'currency': 'TWD', 'rate': '1', 'base_amount': statement.total_amount,
                            'deductions': [], 'reviewed': True, 'expected_reviewed_at': None}, self.actor)
        barrier = Barrier(2)
        results = {}
        deadline = later + timedelta(days=3)

        def worker(pk):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                publish_statement(PayrollStatement.objects.get(pk=pk), deadline)
                results[pk] = 'review'
            except ValueError:
                results[pk] = 'draft'
            finally:
                close_old_connections()

        workers = [Thread(target=worker, args=(statement.pk,)) for statement in (first, second)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=30)
        self.assertEqual(results, {first.pk: 'draft', second.pk: 'review'})
        self.assertEqual(PayrollLine.objects.filter(line_type='specified', statement__status='review').count(), 1)
        withdraw_statement(second)
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=None, status='created')
        self.assertEqual(publish_statement(first, deadline).status, 'review')
        print(f'[card 194 MySQL] {self.id()} assertions passed')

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
