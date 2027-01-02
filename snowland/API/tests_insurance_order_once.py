"""Fill once across an order's course groups, and officer-added insurance days. Synthetic data only."""
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from io import StringIO
from threading import Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib import admin
from django.contrib.auth.models import User
from django.db import connection, connections
from django.db.models import FileField
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from API import learning_views as admin_learning_views, tests_campus_scope as fixtures
from API.staff_positions import apply_position_access
from Client.models import ModuleInfo, ModuleSetting, SiteContent
from Client.tests_insurance_rollout_settings import set_minor_insurance_rollout
from Control.models import TenantStaffMembership, TenantStaffPosition
from booking import insurance_order_sync, learning_views
from booking.insurance_cutoff import INSURANCE_EVER_SUBMITTED, INSURANCE_INTAKE_STARTED
from booking.models import (
    Booking, CourseEvaluation, InsuranceExtraDay, InsuranceLedgerEntry, InsurancePrepaidAccount, LearnerProfile,
    LessonMemberOrigin, MemberDetail, OrderRevision, Reservation, ReservationGroup,
)


MEMBER_URL = '/booking/snowland/api/member-center/'
ADMIN_URL = '/api/admin/snowland/insurance-records/'
FORM = {
    'full_name': 'QA 同名學員', 'birth_date': '1990-01-01', 'phone': '0900000000',
    'emergency_contact': 'QA 聯絡人', 'emergency_phone': '0900000001',
    'id_type': 'national_id', 'id_number': 'I234567895',
}


class OrderInsuranceSetup:
    def setUp(self):
        fixtures.CampusScopeApiTests.setUp(self)
        self.buyer = User.objects.create_user('qa-buyer', 'buyer@example.test', 'local-test-password')
        self.member_api = APIClient()
        self.member_api.force_authenticate(self.buyer)
        self.api = APIClient()
        self.api.force_authenticate(self.superuser)
        self.start = timezone.localdate() + timedelta(days=30)
        self.group = self.new_order()

    def authenticated(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def new_order(self):
        return ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a, user=self.buyer)

    def day(self, offset):
        return self.start + timedelta(days=offset)

    def course(self, *offsets, group=None, **changes):
        reservation = Reservation.objects.create(group=group or self.group, **changes)
        for offset in offsets:
            Booking.objects.create(reservation=reservation, date=self.day(offset), start_time='09:00', end_time='12:00')
        return reservation

    def learner(self, name='QA 同名學員', owner=None):
        return LearnerProfile.objects.create(client=self.tenant, owner=owner or self.buyer, name=name)

    def place(self, reservation, learner=None, **changes):
        return MemberDetail.objects.create(
            reservation=reservation, learner=learner, age_range='', **{'user': self.buyer, **changes},
        )

    def save_form(self, member, *, expected=200, apply_to=None, data=None, experience=None):
        member.refresh_from_db()
        payload = {
            'action': 'update_pre_course_form', 'member_id': member.pk, 'age_range': '25-35y',
            'insurance_data': {**FORM, **(data or {})},
            # A freshly loaded page sends the version it was given.
            'insurance_form_version': insurance_order_sync.form_version(member),
        }
        if apply_to is not None:
            payload['apply_to_member_ids'] = apply_to
        if experience is not None:
            payload['experience_assessment'] = experience
        response = self.member_api.post(MEMBER_URL, payload, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def assert_untouched(self, member):
        member.refresh_from_db()
        self.assertEqual(member.insurance_data, {})
        self.assertIsNone(member.insurance_completed_at)

    def assert_copied(self, member):
        member.refresh_from_db()
        for key, value in FORM.items():
            self.assertEqual(member.insurance_data[key], value, key)
        self.assertIsNotNone(member.insurance_completed_at)

    def report_processing(self, member, status):
        """The real operations entry point used by the console."""
        member.refresh_from_db()
        updated = member.insurance_processing_updated_at
        response = self.api.post(f'{ADMIN_URL}{member.pk}/processing/', {
            'status': status, 'premium_amount': None, 'currency': '',
            'expected_updated_at': updated.isoformat() if updated else None,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        member.refresh_from_db()

    def rows(self, **params):
        response = self.api.get(ADMIN_URL, {'status': 'all', 'page_size': 100, **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.json()['data']


class OrderInsuranceFixtures(OrderInsuranceSetup, TestCase):
    pass


class FillOnceAcrossCourseGroupsTests(OrderInsuranceFixtures):
    def test_unset_rollout_keeps_the_legacy_notice_and_same_order_copy(self):
        birth = self.start.replace(year=self.start.year - 9, day=1).isoformat()
        learner = self.learner()
        source = self.place(self.course(0), learner, insurance_data={'birth_date': birth})
        automatic = self.place(self.course(1), learner)
        selected = self.place(self.course(2))

        page = self.member_api.get(MEMBER_URL)
        self.assertEqual(page.status_code, 200)
        form = next(row for row in page.data['pre_course_forms'] if row['id'] == source.pk)
        self.assertEqual(form['insurance_cutoff_error'], '')
        self.assertFalse(form['minor_insurance_rollout_enabled'])
        self.assertEqual(form['insurance_eligibility']['reason'], 'under_15')

        saved = self.save_form(source, apply_to=[selected.pk], data={
            'birth_date': birth, 'waiver_signer_role': 'guardian', 'guardian_name': 'QA guardian',
            'guardian_relationship': 'QA parent', 'guardian_id_number': 'I234567895',
        }, experience={'kind': 'new', 'recent': 'no', 'finished': True})
        self.assertTrue(saved['insurance_completed'])
        result = saved['insurance_sync']
        self.assertEqual({row['member_id'] for row in result['applied']}, {automatic.pk, selected.pk})
        for target in (automatic, selected):
            target.refresh_from_db()
            self.assertEqual(target.insurance_data['birth_date'], birth)
            self.assertIsNone(target.insurance_completed_at)
            self.assertEqual(target.insurance_processing_status, 'pending')

    def test_configured_rollout_copies_from_opening_day_but_not_to_earlier_courses(self):
        set_minor_insurance_rollout(self.tenant, self.start)
        birth = self.start.replace(year=self.start.year - 14, day=1).isoformat()
        learner = self.learner()
        source = self.place(self.course(0), learner)
        earlier = self.place(self.course(-1), learner, insurance_data={'birth_date': birth})
        later = self.place(self.course(2), learner)

        page = self.member_api.get(MEMBER_URL)
        self.assertEqual(page.status_code, 200)
        form = next(row for row in page.data['pre_course_forms'] if row['id'] == earlier.pk)
        self.assertEqual(form['insurance_cutoff_error'], '')
        self.assertTrue(form['minor_insurance_rollout_enabled'])
        self.assertEqual(form['insurance_eligibility']['reason'], 'under_15')

        minor_data = {
            'birth_date': birth, 'waiver_signer_role': 'guardian', 'guardian_name': 'QA guardian',
            'guardian_relationship': 'QA parent', 'guardian_id_number': 'I234567895',
        }
        saved = self.save_form(earlier, data=minor_data, experience={'kind': 'new', 'recent': 'no', 'finished': True})
        self.assertTrue(saved['insurance_completed'])
        result = saved['insurance_sync']
        self.assertEqual(result['applied'], [])
        self.assertTrue(result['source_incomplete'])
        self.assert_untouched(later)

        result = self.save_form(source, data=minor_data)['insurance_sync']
        self.assertEqual([row['member_id'] for row in result['applied']], [later.pk])
        self.assertEqual([(row['member_id'], row['reason']) for row in result['skipped']],
                         [(earlier.pk, 'cutoff')])
        later.refresh_from_db()
        earlier.refresh_from_db()
        self.assertIsNotNone(later.insurance_completed_at)
        self.assertIsNone(earlier.insurance_completed_at)

    def test_minor_form_does_not_copy_to_a_course_that_already_started(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        past = self.place(self.course(-35, 1), learner,
                          pre_course_answers={INSURANCE_INTAKE_STARTED: True})
        future = self.place(self.course(3), learner)
        set_minor_insurance_rollout(self.tenant, self.start)
        result = self.save_form(source, data={
            'birth_date': self.start.replace(year=self.start.year - 14, day=1).isoformat(),
            'waiver_signer_role': 'guardian', 'guardian_name': 'QA guardian',
            'guardian_relationship': 'QA parent', 'guardian_id_number': 'I234567895',
        })['insurance_sync']
        self.assertEqual([row['member_id'] for row in result['applied']], [future.pk])
        self.assertEqual([(row['member_id'], row['reason']) for row in result['skipped']], [(past.pk, 'cutoff')])
        self.assert_untouched(past)
        self.assertEqual(past.pre_course_answers, {INSURANCE_INTAKE_STARTED: True})

    def test_two_people_on_two_days_in_one_course_group_each_fill_once(self):
        course = self.course(0, 1)
        first, second = self.place(course, self.learner()), self.place(course, self.learner('QA 第二人'))
        result = self.save_form(first)['insurance_sync']
        self.assertEqual((result['applied'], result['skipped']), ([], []))
        self.assert_untouched(second)
        self.save_form(second, data={'full_name': 'QA 第二人', 'id_number': 'A123456789'})
        listed = {row['id']: row for row in self.rows()['list']}
        for member in (first, second):
            self.assertEqual(listed[member.pk]['course_dates'], [str(self.day(0)), str(self.day(1))])
            self.assertIsNotNone(listed[member.pk]['insurance_completed_at'])

    def test_same_learner_in_another_course_group_is_filled_and_resending_changes_nothing(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(2), learner)
        waiver_before = (target.waiver_signature, target.waiver_completed_at, target.media_consent)
        result = self.save_form(source)['insurance_sync']
        self.assertEqual([row['member_id'] for row in result['applied']], [target.pk])
        self.assert_copied(target)
        self.assertEqual((target.waiver_signature, target.waiver_completed_at, target.media_consent), waiver_before)
        self.assertEqual(target.insurance_processing_status, 'pending')
        first = (target.insurance_data, target.insurance_completed_at, target.pre_course_answers)
        again = self.save_form(source)['insurance_sync']
        self.assertEqual((again['applied'], again['skipped']), ([], []))
        self.assertEqual([row['member_id'] for row in again['unchanged']], [target.pk])
        target.refresh_from_db()
        self.assertEqual((target.insurance_data, target.insurance_completed_at, target.pre_course_answers), first)

    def test_cross_course_form_follows_live_split_evidence_after_original_group_closes(self):
        for status in ('cancelled', 'completed'):
            with self.subTest(status=status):
                order = self.new_order()
                learner = self.learner()
                original_group = self.course(-35 if status == 'completed' else 0, group=order)
                original = self.place(original_group, learner)
                later_group = self.course(1, group=order)
                logical = self.place(later_group, learner)
                revision = OrderRevision.objects.create(group=order, version=1, reason='QA 拆組')
                for course, place in ((original_group, original), (later_group, logical)):
                    LessonMemberOrigin.objects.create(
                        revision=revision, booking=course.bookings.get(), logical_member=place,
                        original_member=original, original_reservation=original_group, evidence_kind='current_place',
                    )
                if status == 'cancelled':
                    path = f'/api/admin/snowland/orders/{order.pk}/'
                    draft = {'reservation_id': original_group.pk}
                    quote = self.api.post(path + 'partial-cancellation-quote/', draft, format='json')
                    self.assertEqual(quote.status_code, 200, quote.data)
                    cancelled = self.api.post(path + 'partial-cancellation-confirm/', {
                        **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
                        'reason': 'QA 取消原組',
                    }, format='json')
                    self.assertEqual(cancelled.status_code, 201, cancelled.data)
                else:
                    Reservation.objects.filter(pk=original_group.pk).update(status=status)

                source = self.place(self.course(2, group=order), learner)
                saved = self.place(self.course(3, group=order), learner, insurance_data={'phone': '0900000002'})
                other_learner = self.place(self.course(4, group=order), self.learner())
                other_order = self.place(self.course(5, group=self.new_order()), learner)
                archived_lesson_group = self.course(6, group=order)
                Booking.objects.filter(reservation=archived_lesson_group).update(is_deleted=True)
                no_live_lesson = self.place(archived_lesson_group, learner)

                result = self.save_form(source)['insurance_sync']
                if status == 'cancelled':
                    self.assertEqual([row['member_id'] for row in result['applied']], [original.pk])
                    self.assert_copied(original)
                else:
                    self.assertEqual(result['applied'], [])
                    self.assertIn((original.pk, 'cutoff'), [(row['member_id'], row['reason']) for row in result['skipped']])
                    self.assert_untouched(original)
                    self.assertEqual(insurance_order_sync.pending_notice(original)['reason'], 'cutoff')
                saved.refresh_from_db()
                self.assertEqual(saved.insurance_data, {'phone': '0900000002'})
                for unaffected in (logical, other_learner, other_order, no_live_lesson):
                    self.assert_untouched(unaffected)

    def test_finished_courses_do_not_receive_cross_course_forms_or_staff_tasks(self):
        for with_origins in (False, True):
            with self.subTest(with_origins=with_origins):
                order = self.new_order()
                learner = self.learner()
                other_account = User.objects.create_user(f'qa-finished-form-{with_origins}')
                finished = self.place(self.course(-35, group=order, status='completed'), learner)
                differs = self.place(
                    self.course(-34, group=order, status='completed'), learner, insurance_data={'phone': '0900000002'},
                )
                other_owner = self.place(
                    self.course(-33, group=order, status='completed'), learner, user=other_account,
                )
                if with_origins:
                    revision = OrderRevision.objects.create(group=order, version=1, reason='QA 拆組')
                    for place in (finished, differs, other_owner):
                        LessonMemberOrigin.objects.create(
                            revision=revision, booking=place.reservation.bookings.get(), logical_member=place,
                            original_member=place, original_reservation=place.reservation, evidence_kind='current_place',
                        )
                source = self.place(self.course(0, group=order), learner)
                result = self.save_form(source)['insurance_sync']
                self.assertEqual((result['applied'], result['skipped'], result['needs_staff_count']), ([], [], 0))
                self.assert_untouched(finished)
                self.assert_untouched(other_owner)
                differs.refresh_from_db()
                self.assertEqual(differs.insurance_data, {'phone': '0900000002'})
                for member in (source, finished, differs, other_owner):
                    member.refresh_from_db()
                    self.assertIsNone(insurance_order_sync.pending_notice(member))

    def test_same_name_but_a_different_or_missing_identity_is_never_matched(self):
        source = self.place(self.course(0), self.learner())
        namesake = self.place(self.course(1), self.learner())
        unbound = self.place(self.course(2))
        result = self.save_form(source)['insurance_sync']
        self.assertEqual((result['applied'], result['unchanged'], result['skipped']), ([], [], []))
        self.assert_untouched(namesake)
        self.assert_untouched(unbound)

    def test_one_buyer_account_with_different_learners_is_never_matched(self):
        source = self.place(self.course(0), self.learner('QA 大寶'))
        sibling = self.place(self.course(1), self.learner('QA 二寶'))
        self.save_form(source)
        self.assert_untouched(sibling)
        # Neither side bound: sharing the buyer account is still not an identity.
        loose = self.place(self.course(2))
        other = self.place(self.course(3))
        self.save_form(loose)
        self.assert_untouched(other)

    def test_unbound_place_is_written_only_when_selected_and_stays_unbound(self):
        source = self.place(self.course(0), self.learner())
        chosen, skipped = self.place(self.course(1)), self.place(self.course(2))
        result = self.save_form(source, apply_to=[chosen.pk])['insurance_sync']
        self.assertEqual([row['member_id'] for row in result['applied']], [chosen.pk])
        self.assert_copied(chosen)
        self.assertIsNone(chosen.learner_id)
        self.assert_untouched(skipped)

    def test_unusable_selections_are_rejected_without_saving_anything(self):
        learner = self.learner()
        course = self.course(0)
        source = self.place(course, learner)
        classmate = self.place(course)
        other_order = self.place(self.course(1, group=self.new_order()))
        stranger = User.objects.create_user('qa-stranger', 'stranger@example.test', 'local-test-password')
        invited = self.place(self.course(1), user=stranger)
        cancelled = self.place(self.course(2, status='cancelled'))
        twin_course = self.course(3)
        twins = [self.place(twin_course).pk, self.place(twin_course).pk]
        taken_course = self.course(4)
        self.place(taken_course, learner)
        beside_learner = self.place(taken_course)
        for selection in (
            [other_order.pk], [invited.pk], [classmate.pk], [source.pk], [cancelled.pk], twins,
            [beside_learner.pk], [True], ['1'], 'all', [10 ** 30],
        ):
            with self.subTest(selection=selection):
                self.save_form(source, expected=400, apply_to=selection)
                source.refresh_from_db()
                self.assertEqual(source.insurance_data, {})
        for member in (classmate, other_order, invited, cancelled, beside_learner):
            self.assert_untouched(member)

    def test_selected_place_bound_to_someone_else_is_listed_for_staff(self):
        source = self.place(self.course(0), self.learner())
        other = self.place(self.course(1), self.learner('QA 另一人'))
        result = self.save_form(source, apply_to=[other.pk])['insurance_sync']
        self.assertEqual([(row['member_id'], row['reason']) for row in result['skipped']], [(other.pk, 'bound_other')])
        self.assert_untouched(other)

    def test_submitted_insured_and_charged_places_are_not_overwritten(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        old = {'full_name': 'QA 舊資料'}
        locked = {
            'checking': self.place(self.course(1), learner, insurance_processing_status='checking', insurance_data=old),
            'processing': self.place(self.course(2), learner, insurance_processing_status='processing'),
            'insured': self.place(self.course(3), learner, insurance_processing_status='insured', insurance_data=old),
            'premium': self.place(self.course(4), learner, insurance_premium_amount=Decimal('100'),
                                  insurance_premium_currency='TWD'),
            'ledger': self.place(self.course(5), learner),
        }
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD')
        InsuranceLedgerEntry.objects.create(
            account=account, kind=InsuranceLedgerEntry.Kind.DEDUCTION, amount=Decimal('100'),
            balance_after=Decimal('0'), sequence=1, member_record_id=locked['ledger'].pk,
            actor=self.superuser,
        )
        before = {key: dict(member.insurance_data) for key, member in locked.items()}
        result = self.save_form(source)['insurance_sync']
        self.assertEqual(result['applied'], [])
        self.assertEqual({row['member_id'] for row in result['skipped']}, {member.pk for member in locked.values()})
        self.assertEqual({row['reason'] for row in result['skipped']}, {'locked'})
        for key, member in locked.items():
            status = member.insurance_processing_status
            member.refresh_from_db()
            self.assertEqual(member.insurance_data, before[key], key)
            self.assertEqual(member.insurance_processing_status, status)
            self.assertIsNone(member.insurance_completed_at)
        listed = {row['id']: row for row in self.rows()['list']}
        self.assertEqual(listed[locked['insured'].pk]['insurance_sync_pending']['reason'], 'locked')
        self.assertIsNone(listed[source.pk]['insurance_sync_pending'])

    def test_differing_signed_or_closed_places_are_left_for_staff(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        differing = self.place(self.course(1), learner, insurance_data={'phone': '0911111111'})
        signed = self.place(self.course(2), learner, waiver_signature='QA 簽名', waiver_completed_at=timezone.now())
        closed = self.place(self.course(-30), learner)  # starts today: intake has closed
        result = self.save_form(source)['insurance_sync']
        self.assertEqual(
            {row['member_id']: row['reason'] for row in result['skipped']},
            {differing.pk: 'conflict', signed.pk: 'signed', closed.pk: 'cutoff'},
        )
        differing.refresh_from_db()
        self.assertEqual(differing.insurance_data, {'phone': '0911111111'})
        self.assert_untouched(signed)
        self.assert_untouched(closed)

    def test_pending_work_stays_on_the_to_do_list_until_resolved(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(1), learner, insurance_data={**FORM, 'phone': '0911111111'},
                            insurance_completed_at=timezone.now(), waiver_signature='QA 簽名',
                            waiver_completed_at=timezone.now(), waiver_document_version='QA')
        self.save_form(source)
        self.assertIn(target.pk, {row['id'] for row in self.rows(status='missing')['list']})
        self.assertNotIn(target.pk, {row['id'] for row in self.rows(status='completed')['list']})
        url = f'{ADMIN_URL}{target.pk}/sync-reviewed/'
        self.profile.admin_permissions = ['insurance_records']
        for role in ('assistant', 'campus_manager'):
            self.profile.role = role
            self.profile.save()
            staff = self.authenticated(User.objects.get(pk=self.manager.pk))
            self.assertEqual(staff.post(url, {}, format='json').status_code, 403)
        seen = {row['id']: row for row in self.rows()['list']}[target.pk]['insurance_sync_pending']['seen']
        self.assertEqual(self.api.post(url, {'seen': seen}, format='json').status_code, 200)
        listed = {row['id']: row for row in self.rows()['list']}
        self.assertIsNone(listed[target.pk]['insurance_sync_pending'])
        target.refresh_from_db()
        self.assertEqual(target.insurance_data['phone'], '0911111111')
        # A marker raised again disappears once the family makes the two forms agree.
        self.save_form(source)
        self.save_form(target, data={'phone': FORM['phone']})
        target.refresh_from_db()
        self.assertNotIn(insurance_order_sync.PENDING_KEY, target.pre_course_answers)

    def test_saved_form_reconciles_pending_insurance_from_an_archived_roster(self):
        learner = self.learner()
        original_group = self.course(0)
        source = self.place(original_group, learner)
        target = self.place(self.course(1), learner, insurance_data={**FORM, 'phone': '0911111111'},
                            insurance_completed_at=timezone.now())
        self.save_form(source)
        target.refresh_from_db()
        self.assertIn(str(source.pk), target.pre_course_answers[insurance_order_sync.PENDING_KEY])

        retained_group = self.course(2)
        logical = self.place(retained_group, learner)
        revision = OrderRevision.objects.create(group=self.group, version=1, reason='QA preserve lesson origin')
        LessonMemberOrigin.objects.create(
            revision=revision, booking=retained_group.bookings.get(), logical_member=logical,
            original_member=source, original_reservation=original_group, evidence_kind='current_place',
        )
        Reservation.objects.filter(pk=original_group.pk).update(is_deleted=True)
        self.assertFalse(MemberDetail.objects.live().filter(pk=source.pk).exists())

        self.save_form(target)
        target.refresh_from_db()
        self.assertNotIn(insurance_order_sync.PENDING_KEY, target.pre_course_answers)
        original = MemberDetail.all_objects.get(pk=source.pk)
        self.assertEqual(original.insurance_data['phone'], FORM['phone'])
        self.assertIsNotNone(original.insurance_completed_at)

    def test_a_page_opened_before_the_conflict_was_saved_again_cannot_clear_it(self):
        for definitions_differ in (False, True):
            with self.subTest(definitions_differ=definitions_differ):
                learner = self.learner(f'QA 學員 {definitions_differ}')
                source = self.place(self.course(0), learner)
                target = self.place(self.course(1), learner, insurance_data={**FORM, 'phone': '0911111111'},
                                    insurance_completed_at=timezone.now(), waiver_signature='QA 簽名',
                                    waiver_completed_at=timezone.now(), waiver_document_version='QA')
                self.save_form(source)
                seen = {row['id']: row for row in self.rows()['list']}[target.pk]['insurance_sync_pending']['seen']
                # The member saves the same answers again (or after the question definition changed).
                with patch.object(insurance_order_sync, '_definitions_differ', return_value=definitions_differ):
                    self.save_form(source)
                url = f'{ADMIN_URL}{target.pk}/sync-reviewed/'
                response = self.api.post(url, {'seen': seen}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                self.assertTrue(response.data['data']['has_new_markers'])
                target.refresh_from_db()
                self.assertIn(insurance_order_sync.PENDING_KEY, target.pre_course_answers)

    def test_the_conflicted_place_saving_its_own_form_again_makes_an_older_page_stale(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(1), learner, insurance_data={**FORM, 'phone': '0911111111'},
                            insurance_completed_at=timezone.now(), waiver_signature='QA 簽名',
                            waiver_completed_at=timezone.now(), waiver_document_version='QA')
        self.save_form(source)
        seen = {row['id']: row for row in self.rows()['list']}[target.pk]['insurance_sync_pending']['seen']
        # The conflicted place saves its own form again and the conflict is still there.
        self.save_form(target, data={'phone': '0911111111'})
        target.refresh_from_db()
        self.assertIn(insurance_order_sync.PENDING_KEY, target.pre_course_answers)
        response = self.api.post(f'{ADMIN_URL}{target.pk}/sync-reviewed/', {'seen': seen}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['has_new_markers'])
        target.refresh_from_db()
        self.assertIn(insurance_order_sync.PENDING_KEY, target.pre_course_answers)

    def test_incomplete_draft_is_not_copied(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(1), learner)
        result = self.save_form(source, data={'id_number': '', 'id_type': ''})['insurance_sync']
        self.assertTrue(result['source_incomplete'])
        self.assert_untouched(target)

    def test_failure_part_way_leaves_no_half_applied_form(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        first, second = self.place(self.course(1), learner), self.place(self.course(2), learner)
        real = insurance_order_sync._apply_to

        def fail_second(origin, target, **options):
            if target.pk == second.pk:
                raise RuntimeError('QA 中途失敗')
            return real(origin, target, **options)

        with patch.object(insurance_order_sync, '_apply_to', side_effect=fail_second), self.assertRaises(RuntimeError):
            self.save_form(source)
        for member in (source, first, second):
            self.assert_untouched(member)

    def test_pending_count_counts_one_bound_learner_once_across_course_groups(self):
        learner = self.learner()
        self.place(self.course(0), learner)
        second = self.place(self.course(1), learner)
        self.assertEqual(self.rows()['order_summaries'][0]['order_pending_count'], 1)
        self.place(self.course(2))
        self.place(self.course(3))
        self.assertEqual(self.rows()['order_summaries'][0]['order_pending_count'], 3)
        # Still one person while only one of their two records is complete.
        second.insurance_data, second.insurance_completed_at = FORM, timezone.now()
        second.save(update_fields=['insurance_data', 'insurance_completed_at'])
        self.assertEqual(self.rows()['order_summaries'][0]['order_pending_count'], 3)


    def test_places_the_filler_may_not_fill_are_only_counted(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        mine = self.place(self.course(1), learner)
        stranger = User.objects.create_user('qa-stranger', 'stranger@example.test', 'local-test-password')
        # Same learner profile (owned by the buyer as guardian), but filled in by two other kinds of place.
        guarded = self.place(self.course(2), learner, user=stranger, guardian=self.buyer)
        foreign = self.place(self.course(3), learner)
        child_source = self.place(self.course(4), learner, user=stranger, guardian=self.buyer)
        child_api = self.authenticated(stranger)
        before = {row.pk: (row.insurance_data, row.pre_course_answers) for row in (mine, foreign)}
        response = child_api.post(MEMBER_URL, {
            'action': 'update_pre_course_form', 'member_id': child_source.pk, 'age_range': '25-35y',
            'insurance_data': FORM,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        result = response.data['insurance_sync']
        self.assertEqual(result['needs_staff_count'], 3)  # source, mine and foreign belong to the buyer only
        returned = {row['member_id'] for key in ('applied', 'unchanged', 'skipped') for row in result[key]}
        self.assertEqual(returned, {guarded.pk})
        for member in (source, mine, foreign):
            self.assert_untouched(member)
        for member in (mine, foreign):
            self.assertEqual((member.insurance_data, member.pre_course_answers), before[member.pk])
        listed = {row['id']: row for row in self.rows()['list']}
        self.assertEqual(listed[child_source.pk]['insurance_sync_pending']['reason'], 'other_account')
        self.assertIsNone(listed[mine.pk]['insurance_sync_pending'])

    def test_a_place_returned_to_pending_by_operations_stays_locked(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(2), learner)
        self.report_processing(target, 'processing')
        self.report_processing(target, 'pending')
        self.assertIsNone(target.insurance_premium_amount)
        result = self.save_form(source)['insurance_sync']
        self.assertEqual([(row['member_id'], row['reason']) for row in result['skipped']], [(target.pk, 'locked')])
        self.assert_untouched(target)
        extra = self.api.post(ADMIN_URL + 'extra-days/', {
            'order_id': self.group.pk, 'date': str(self.day(1)), 'selected': True,
        }, format='json')
        self.assertEqual(extra.status_code, 409, extra.data)
        # The family editing their own form keeps the evidence.
        self.save_form(target)
        target.refresh_from_db()
        self.assertIs(target.pre_course_answers[INSURANCE_EVER_SUBMITTED], True)

    def test_never_submitted_progress_does_not_lock_but_untracked_history_does(self):
        self.place(self.course(0))
        tracked = self.place(self.course(2))
        self.report_processing(tracked, 'checking')
        self.report_processing(tracked, 'pending')
        payload = {'order_id': self.group.pk, 'date': str(self.day(1)), 'selected': True}
        self.assertEqual(self.api.post(ADMIN_URL + 'extra-days/', payload, format='json').status_code, 200)
        # A row processed before this release has an update time but no record of what happened.
        MemberDetail.objects.filter(pk=tracked.pk).update(pre_course_answers={})
        self.report_processing(tracked, 'checking')
        self.report_processing(tracked, 'pending')
        payload['selected'] = False
        self.assertEqual(self.api.post(ADMIN_URL + 'extra-days/', payload, format='json').status_code, 409)

    def test_a_protected_place_with_identical_data_is_not_reported_as_applied(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(1), learner, insurance_data=FORM, insurance_completed_at=timezone.now(),
                            insurance_processing_status='insured')
        for _ in range(2):
            result = self.save_form(source)['insurance_sync']
            self.assertEqual((result['applied'], result['unchanged']), ([], []))
            self.assertEqual([row['reason'] for row in result['skipped']], ['locked'])
        self.save_form(target)  # saving the protected place itself keeps it on the staff list
        target.refresh_from_db()
        self.assertEqual(target.pre_course_answers[insurance_order_sync.PENDING_KEY][str(source.pk)]['reason'], 'locked')

    def test_a_binding_made_while_waiting_for_the_lock_is_revalidated(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        course = self.course(1)
        ticked, other = self.place(course), self.place(course)
        real = insurance_order_sync.lock_order
        for bound in (ticked, other):
            with self.subTest(bound=bound.pk):
                def bind_then_lock(group_id):
                    MemberDetail.objects.filter(pk=bound.pk).update(learner=learner)
                    real(group_id)

                with patch('booking.api_views.lock_order', side_effect=bind_then_lock):
                    self.save_form(source, expected=400, apply_to=[ticked.pk])
                for member in (source, ticked, other):
                    self.assert_untouched(member)

    def test_signed_place_keeps_its_signed_answers(self):
        question = {'key': 'allergy', 'section': 'insurance', 'title': 'QA 過敏', 'kind': 'text',
                    'required': False, 'options': []}
        SiteContent.objects.create(client=self.tenant, content_type='page', location_key='membership.waiver',
                                   title='QA 聲明', body='QA 聲明', status='active',
                                   metadata={'version': 'V1', 'questions': [question]})
        learner = self.learner()
        source = self.place(self.course(0), learner)
        signed_answers = {'insurance': {'questions': [question], 'answers': {'allergy': ''}}}
        signed = self.place(self.course(1), learner, waiver_signature='QA 簽名', waiver_completed_at=timezone.now(),
                            insurance_data={'full_name': FORM['full_name'], 'birth_date': FORM['birth_date']},
                            pre_course_answers=signed_answers)
        unsigned = self.place(self.course(2), learner, pre_course_answers=signed_answers)
        response = self.member_api.post(MEMBER_URL, {
            'action': 'update_pre_course_form', 'member_id': source.pk, 'age_range': '25-35y',
            'insurance_data': FORM, 'question_answers': {'allergy': 'QA 花生'}, 'waiver_document_version': 'V1',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        result = response.data['insurance_sync']
        self.assertEqual([(row['member_id'], row['reason']) for row in result['skipped']], [(signed.pk, 'signed')])
        self.assertEqual([row['member_id'] for row in result['applied']], [unsigned.pk])
        signed.refresh_from_db()
        unsigned.refresh_from_db()
        self.assertEqual(signed.pre_course_answers['insurance'], signed_answers['insurance'])
        self.assertNotIn('phone', signed.insurance_data)
        self.assertEqual(unsigned.pre_course_answers['insurance']['answers'], {'allergy': 'QA 花生'})


    def publish_questions(self, version, questions):
        SiteContent.objects.update_or_create(
            client=self.tenant, content_type='page', location_key='membership.waiver',
            defaults={'title': 'QA 聲明', 'body': 'QA 聲明', 'status': 'active',
                      'metadata': {'version': version, 'questions': questions}},
        )

    @staticmethod
    def question(key, options):
        return {'key': key, 'section': 'insurance', 'title': f'QA {key}', 'kind': 'single',
                'required': False, 'options': options}

    def save_answers(self, member, version, answers):
        response = self.member_api.post(MEMBER_URL, {
            'action': 'update_pre_course_form', 'member_id': member.pk, 'age_range': '25-35y',
            'insurance_data': FORM, 'question_answers': answers, 'waiver_document_version': version,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['insurance_sync']

    def test_answers_given_to_a_differently_defined_question_are_never_merged(self):
        old = self.question('level', ['QA 舊甲', 'QA 舊乙'])
        new, extra = self.question('level', ['QA 新甲', 'QA 新乙']), self.question('extra', ['是', '否'])
        self.publish_questions('V2', [new, extra])
        learner = self.learner()
        source = self.place(self.course(0), learner)
        stored = {'insurance': {'questions': [old], 'answers': {'level': 'QA 舊甲'}}}
        target = self.place(self.course(1), learner, pre_course_answers=stored)
        # The source leaves the changed question blank, or answers it with a new option.
        for answers in ({'extra': '是'}, {'level': 'QA 新甲', 'extra': '是'}):
            with self.subTest(answers=answers):
                result = self.save_answers(source, 'V2', answers)
                self.assertEqual([(row['member_id'], row['reason']) for row in result['skipped']],
                                 [(target.pk, 'conflict')])
                self.assert_untouched(target)
                self.assertEqual(target.pre_course_answers['insurance'], stored['insurance'])
                self.assertIn(str(source.pk), target.pre_course_answers[insurance_order_sync.PENDING_KEY])

    def test_a_merged_answer_sheet_that_is_not_valid_is_left_for_staff(self):
        level, extra = self.question('level', ['QA 甲']), self.question('extra', ['是', '否'])
        self.publish_questions('V1', [level, extra])
        learner = self.learner()
        source = self.place(self.course(0), learner)
        stored = {'insurance': {'questions': [level, extra], 'answers': {'level': 'QA 不在選項'}}}
        target = self.place(self.course(1), learner, pre_course_answers=stored)
        result = self.save_answers(source, 'V1', {'extra': '是'})
        self.assertEqual([row['reason'] for row in result['skipped']], ['conflict'])
        self.assert_untouched(target)
        self.assertEqual(target.pre_course_answers['insurance'], stored['insurance'])

    def test_another_source_sending_matching_values_keeps_the_first_sources_marker(self):
        first = self.place(self.course(0), self.learner())
        second = self.place(self.course(1), self.learner('QA 另一人'))
        target = self.place(self.course(2), insurance_data={**FORM, 'phone': '0911111111'},
                            insurance_completed_at=timezone.now())
        self.save_form(first, apply_to=[target.pk])
        result = self.save_form(second, apply_to=[target.pk], data={'phone': '0911111111'})['insurance_sync']
        self.assertEqual([row['member_id'] for row in result['unchanged']], [target.pk])
        target.refresh_from_db()
        self.assertEqual(list(target.pre_course_answers[insurance_order_sync.PENDING_KEY]), [str(first.pk)])
        listed = {row['id']: row for row in self.rows()['list']}
        self.assertEqual(listed[target.pk]['insurance_sync_pending']['reason'], 'conflict')
        # Each source keeps its own marker, and only its own conflict going away ends it.
        self.save_form(second, apply_to=[target.pk], data={'phone': '0922222222'})
        target.refresh_from_db()
        self.assertEqual(set(target.pre_course_answers[insurance_order_sync.PENDING_KEY]),
                         {str(first.pk), str(second.pk)})
        self.save_form(first, apply_to=[target.pk], data={'phone': '0911111111'})
        target.refresh_from_db()
        self.assertEqual(list(target.pre_course_answers[insurance_order_sync.PENDING_KEY]), [str(second.pk)])


class StaleDraftTests(OrderInsuranceFixtures):
    def loaded_version(self, member):
        response = self.member_api.get(MEMBER_URL)
        self.assertEqual(response.status_code, 200, response.data)
        return next(form for form in response.data['pre_course_forms'] if form['id'] == member.pk)['insurance_form_version']

    def submit(self, member, version, **data):
        payload = {'action': 'update_pre_course_form', 'member_id': member.pk, 'age_range': '25-35y',
                   'insurance_data': {**FORM, **data}}
        if version is not None:
            payload['insurance_form_version'] = version
        return self.member_api.post(MEMBER_URL, payload, format='json')

    def copied_place(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(2), learner)
        SiteContent.objects.create(
            client=self.tenant, location_key='membership.waiver', content_type='page',
            title='QA waiver', body='QA waiver body', status='active',
        )
        self.save_form(source)
        self.assert_copied(target)
        return target

    def old_page_waiver(self, member):
        response = self.member_api.get(MEMBER_URL)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data
        form = next(form for form in data['pre_course_forms'] if form['id'] == member.pk)
        # MembershipPage.jsx at b6b07ad posts the visible fields and ID version, but no form version.
        return {
            'action': 'update_pre_course_form',
            'member_id': member.pk,
            'age_range': form['age_range'] or '25-35y',
            'snowboard_skills': form['snowboard_skills'],
            'ski_skills': form['ski_skills'],
            'insurance_data': {**form['insurance_data'], 'waiver_signer_role': 'self'},
            'insurance_id_version': form['insurance_document']['version'],
            'question_answers': form['question_answers'],
            'experience_assessment': {'kind': 'new', 'recent': 'no', 'finished': True},
            'waiver_agreed': True,
            'waiver_signature': form['insurance_data']['full_name'],
            'waiver_signature_ink': [[[20, 30], [70, 60], [120, 25]]],
            'waiver_document_version': data['waiver_document']['version'],
            'waiver_course_revision': form['waiver_course_revision'],
            'media_consent': 'decline',
        }

    def test_old_page_can_sign_the_second_course_after_insurance_was_copied(self):
        member = self.copied_place()
        previous_version = self.loaded_version(member)
        self.assertGreater(previous_version, 0)
        payload = self.old_page_waiver(member)
        response = self.member_api.post(MEMBER_URL, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_copied(member)
        self.assertIsNotNone(member.waiver_completed_at)
        self.assertEqual(member.online_waiver_signatures.count(), 1)
        self.assertEqual(self.loaded_version(member), previous_version + 1)

    def test_old_page_can_fill_a_blank_field_and_sign(self):
        member = self.copied_place()
        payload = self.old_page_waiver(member)
        payload['insurance_data']['nickname'] = 'QA nickname'
        response = self.member_api.post(MEMBER_URL, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_copied(member)
        self.assertEqual(member.insurance_data['nickname'], 'QA nickname')
        self.assertEqual(member.online_waiver_signatures.count(), 1)

    def test_old_page_cannot_change_a_saved_phone_when_signing(self):
        member = self.copied_place()
        payload = self.old_page_waiver(member)
        payload['insurance_data']['phone'] = '0911111111'
        response = self.member_api.post(MEMBER_URL, payload, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['error'], insurance_order_sync.STALE_FORM)
        self.assert_copied(member)
        self.assertFalse(member.online_waiver_signatures.exists())

    def test_new_page_with_stale_version_cannot_sign_even_without_insurance_changes(self):
        member = self.copied_place()
        payload = self.old_page_waiver(member)
        version = self.loaded_version(member)
        for stale in (version - 1, None):
            with self.subTest(stale=stale):
                response = self.member_api.post(MEMBER_URL, {
                    **payload, 'insurance_form_version': stale,
                }, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['error'], insurance_order_sync.STALE_FORM)
                self.assertFalse(member.online_waiver_signatures.exists())

        response = self.member_api.post(MEMBER_URL, {
            **payload, 'insurance_form_version': version,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.loaded_version(member), version)
        self.assertEqual(member.online_waiver_signatures.count(), 1)

    def test_old_unsigned_page_cannot_clear_a_waiver_signed_since_it_opened(self):
        member = self.copied_place()
        payload = self.old_page_waiver(member)
        response = self.member_api.post(MEMBER_URL, payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        signature = member.online_waiver_signatures.get()
        response = self.member_api.post(MEMBER_URL, {
            **payload, 'waiver_agreed': False, 'waiver_signature': '', 'waiver_signature_ink': None,
        }, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        member.refresh_from_db()
        self.assertEqual(member.waiver_completed_at, signature.signed_at)

    def test_old_page_cannot_add_insurance_fields_to_submitted_or_insured_places(self):
        for status in ('pending', 'processing', 'insured'):
            with self.subTest(status=status):
                member = self.copied_place()
                MemberDetail.objects.filter(pk=member.pk).update(
                    insurance_processing_status=status,
                    pre_course_answers={**member.pre_course_answers, INSURANCE_EVER_SUBMITTED: True},
                )
                payload = self.old_page_waiver(member)
                payload['insurance_data']['nickname'] = 'QA must remain blank'
                response = self.member_api.post(MEMBER_URL, payload, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                member.refresh_from_db()
                self.assertNotIn('nickname', member.insurance_data)
                self.assertEqual(member.insurance_processing_status, status)
                self.assertFalse(member.online_waiver_signatures.exists())

                payload['insurance_data'].pop('nickname')
                response = self.member_api.post(MEMBER_URL, payload, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                member.refresh_from_db()
                self.assertEqual(member.insurance_processing_status, status)
                self.assertTrue(member.pre_course_answers[INSURANCE_EVER_SUBMITTED])
                self.assert_copied(member)
                self.assertEqual(member.online_waiver_signatures.count(), 1)

    def test_a_draft_opened_before_a_copy_is_rejected_and_the_copied_data_stays(self):
        learner = self.learner()
        source = self.place(self.course(0), learner)
        target = self.place(self.course(2), learner, insurance_data={**FORM, 'phone': ''})
        # Both forms are open before either is saved.
        source_version, target_version = self.loaded_version(source), self.loaded_version(target)
        response = self.submit(source, source_version)
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_copied(target)
        saved = (target.insurance_data, target.insurance_completed_at, target.pre_course_answers)
        for version in (target_version, None, str(target_version + 1), True):
            with self.subTest(version=version):
                response = self.submit(target, version, phone='')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['error'], insurance_order_sync.STALE_FORM)
                target.refresh_from_db()
                self.assertEqual((target.insurance_data, target.insurance_completed_at, target.pre_course_answers), saved)
        # After reloading, the same person can edit, and the version survives that save.
        reloaded = self.loaded_version(target)
        self.assertEqual(reloaded, target_version + 1)
        response = self.submit(target, reloaded)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.loaded_version(target), reloaded)
        self.assertEqual(self.submit(target, target_version, phone='').status_code, 409)
        # A resend that copies nothing does not expire the other page.
        response = self.submit(source, self.loaded_version(source))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.loaded_version(target), reloaded)


class BindingOrderRelocationTests(OrderInsuranceFixtures):
    """Django Admin moves records between a binding entry's lookup and its order lock."""

    def setUp(self):
        super().setUp()
        self.target_course = self.course(0, status='confirmed')
        self.target = self.place(self.target_course)
        self.profile_to_bind = self.learner()
        self.elsewhere = self.new_order()

    def bind_after(self, module, change, send):
        locked = []

        def change_then_lock(order_id):
            change()
            locked.append(order_id)
            insurance_order_sync.lock_order(order_id)

        with patch.object(module, 'lock_order', side_effect=change_then_lock):
            response = send()
        self.assertEqual(locked, [self.group.pk])
        return response

    def move_course_group(self):
        Reservation.objects.filter(pk=self.target_course.pk).update(group=self.elsewhere)

    def move_place(self):
        other = self.course(0, group=self.elsewhere, status='confirmed')
        MemberDetail.objects.filter(pk=self.target.pk).update(reservation=other)

    def member_bind(self):
        return self.member_api.post('/booking/snowland/api/learner-profiles/', {
            'action': 'bind', 'member_id': self.target.pk, 'profile_id': self.profile_to_bind.pk,
        }, format='json')

    def admin_bind(self):
        evaluation, _ = CourseEvaluation.objects.get_or_create(
            booking=self.target_course.bookings.get(), member=self.target,
        )
        url = f'/api/admin/snowland/evaluations/{evaluation.pk}/learner-profile/'
        # The page loads first, so any change made while saving happens after this version.
        loaded = self.api.get(url, HTTP_X_CAMPUS_ID=str(self.campus_a.pk))
        self.assertEqual(loaded.status_code, 200, loaded.data)
        return self.api.patch(url, {
            'profile_id': self.profile_to_bind.pk, 'verified': True, 'link_version': loaded.data['data']['link_version'],
        }, format='json', HTTP_X_CAMPUS_ID=str(self.campus_a.pk))

    def assert_rejected_without_writing(self, module, change, send):
        response = self.bind_after(module, change, send)
        self.assertEqual(response.status_code, 404, response.data)
        self.target.refresh_from_db()
        self.assertIsNone(self.target.learner_id)

    def test_member_binding_rejects_a_course_group_moved_to_another_order(self):
        self.assert_rejected_without_writing(learning_views, self.move_course_group, self.member_bind)

    def test_member_binding_rejects_a_place_moved_to_another_order(self):
        self.assert_rejected_without_writing(learning_views, self.move_place, self.member_bind)

    def test_admin_binding_rejects_a_course_group_moved_to_another_order(self):
        self.assert_rejected_without_writing(admin_learning_views, self.move_course_group, self.admin_bind)

    def test_admin_binding_rejects_a_place_moved_to_another_order(self):
        self.assert_rejected_without_writing(admin_learning_views, self.move_place, self.admin_bind)

    def test_admin_binding_rechecks_campus_access_under_the_lock(self):
        def move_campus():
            ReservationGroup.objects.filter(pk=self.group.pk).update(campus=self.campus_b)

        self.assert_rejected_without_writing(admin_learning_views, move_campus, self.admin_bind)

    def test_admin_binding_rejects_an_evaluation_repointed_within_the_order(self):
        """Both seats belong to the same account, so only the expected seat tells them apart."""
        for label, other_course in (('same course group', self.target_course),
                                    ('other course group', self.course(1, status='confirmed'))):
            with self.subTest(label):
                CourseEvaluation.objects.all().delete()
                existing = self.learner('QA 原有綁定')
                other = self.place(other_course, existing)

                def repoint():
                    CourseEvaluation.objects.filter(member=self.target).update(
                        member=other, booking=other_course.bookings.get(),
                    )

                response = self.bind_after(admin_learning_views, repoint, self.admin_bind)
                self.assertEqual(response.status_code, 409, response.data)
                other.refresh_from_db()
                self.target.refresh_from_db()
                self.assertEqual(other.learner_id, existing.pk)
                self.assertIsNone(self.target.learner_id)

    def test_admin_binding_rejects_a_seat_moved_to_another_course_group_of_the_order(self):
        other_course = self.course(1, status='confirmed')

        def move():
            MemberDetail.objects.filter(pk=self.target.pk).update(reservation=other_course)

        response = self.bind_after(admin_learning_views, move, self.admin_bind)
        self.assertEqual(response.status_code, 409, response.data)
        self.target.refresh_from_db()
        self.assertIsNone(self.target.learner_id)

    def open_link_page(self):
        evaluation = CourseEvaluation.objects.create(booking=self.target_course.bookings.get(), member=self.target)
        url = f'/api/admin/snowland/evaluations/{evaluation.pk}/learner-profile/'
        response = self.api.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        return evaluation, url, response.data['data']['link_version']

    def link(self, url, **payload):
        return self.api.patch(url, {'profile_id': self.profile_to_bind.pk, 'verified': True, **payload}, format='json')

    def test_admin_binding_rejects_a_version_loaded_before_a_repoint(self):
        """The evaluation moves after the page loaded and before the manager saves."""
        for label, other_course in (('same course group', self.target_course),
                                    ('other course group', self.course(1, status='confirmed'))):
            with self.subTest(label):
                CourseEvaluation.objects.all().delete()
                existing = self.learner('QA 原有綁定')
                other = self.place(other_course, existing)
                evaluation, url, version = self.open_link_page()
                CourseEvaluation.objects.filter(pk=evaluation.pk).update(
                    member=other, booking=other_course.bookings.get(),
                )

                response = self.link(url, link_version=version)

                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['msg'], '評量資料已被更新，請重新載入後再核對')
                other.refresh_from_db()
                self.target.refresh_from_db()
                self.assertEqual(other.learner_id, existing.pk)
                self.assertIsNone(self.target.learner_id)
                reloaded = self.api.get(url).data['data']['link_version']
                self.assertNotEqual(reloaded, version)
                self.assertEqual(self.link(url, link_version=reloaded).status_code, 200)

    def test_admin_binding_requires_the_loaded_version(self):
        _, url, version = self.open_link_page()
        for payload in ({}, {'link_version': ''}, {'link_version': None}, {'link_version': 1}):
            with self.subTest(payload=payload):
                self.assertEqual(self.link(url, **payload).status_code, 409)
                self.target.refresh_from_db()
                self.assertIsNone(self.target.learner_id)
        response = self.link(url, link_version=version)
        self.assertEqual(response.status_code, 200, response.data)
        self.target.refresh_from_db()
        self.assertEqual(self.target.learner_id, self.profile_to_bind.pk)

    def test_both_entries_still_bind_when_nothing_moved(self):
        for module, send in ((learning_views, self.member_bind), (admin_learning_views, self.admin_bind)):
            with self.subTest(entry=module.__name__):
                MemberDetail.objects.filter(pk=self.target.pk).update(learner=None)
                response = self.bind_after(module, lambda: None, send)
                self.assertEqual(response.status_code, 200, response.data)
                self.target.refresh_from_db()
                self.assertEqual(self.target.learner_id, self.profile_to_bind.pk)


class DjangoAdminInsuranceReadOnlyTests(OrderInsuranceFixtures):
    """Django Admin shows insurance records and never writes them, even from a page opened earlier."""

    FIELDS = (
        'insurance_data', 'pre_course_answers', 'insurance_completed_at', 'insurance_processing_status',
        'insurance_processing_updated_at', 'insurance_processing_updated_by', 'insurance_premium_amount',
        'insurance_premium_currency', 'insurance_premium_ledger_key',
    )
    FORGED = {
        'insurance_data': json.dumps({'full_name': 'QA 偽造', 'id_number': 'A123456789', 'id_version': 99}),
        'pre_course_answers': json.dumps({
            'insurance': {'answers': {'qa': 'forged'}}, 'insurance_form_version': 99, 'insurance_sync_pending': {},
            'insurance_intake_started': False, 'insurance_ever_submitted': False,
        }),
        'insurance_completed_at_0': '2000-01-01', 'insurance_completed_at_1': '00:00:00',
        'insurance_processing_status': 'insured',
        'insurance_processing_updated_at_0': '2000-01-01', 'insurance_processing_updated_at_1': '00:00:00',
        'insurance_premium_amount': '99', 'insurance_premium_currency': 'TWD',
        'insurance_premium_ledger_key': '00000000-0000-0000-0000-000000000001',
        'loaded_insurance_revision': '0:0',
    }

    def setUp(self):
        super().setUp()
        learner = self.learner()
        self.source = self.place(self.course(0), learner)
        self.target = self.place(self.course(2), learner)
        # Django Admin requires an age range.
        MemberDetail.objects.filter(pk=self.target.pk).update(age_range='25-35y')
        self.client.force_login(self.superuser)
        self.url = reverse('admin:booking_memberdetail_change', args=[self.target.pk])

    def open_form(self):
        """The values a browser would post back from the rendered change page."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        form = response.context['adminform'].form
        data = {}
        for name in form.fields:
            value = form[name].value()
            if value is None or value is False or isinstance(form.fields[name], FileField):
                continue
            if isinstance(value, datetime):
                local = timezone.localtime(value)
                data[f'{name}_0'], data[f'{name}_1'] = local.date().isoformat(), local.time().isoformat()
            else:
                data[name] = 'on' if value is True else value
        return data

    def submit(self, draft):
        """Save the page with one ordinary change, which must still be stored."""
        response = self.client.post(self.url, {**draft, 'age_range': '36-45y'})
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertEqual(self.target.age_range, '36-45y')

    def stored(self):
        self.target.refresh_from_db()
        return {name: getattr(self.target, name) for name in (*self.FIELDS[:5], 'insurance_processing_updated_by_id',
                                                              *self.FIELDS[6:])}

    def process_target(self):
        """The cross-group copy followed by the operations report."""
        self.save_form(self.source)
        self.report_processing(self.target, 'processing')

    def test_insurance_fields_are_read_only_and_other_fields_stay_editable(self):
        self.process_target()
        response = self.client.get(self.url)
        admin_form = response.context['adminform']
        for name in self.FIELDS:
            self.assertIn(name, admin_form.readonly_fields)
            self.assertNotIn(name, admin_form.form.fields)
            self.assertNotContains(response, f'name="{name}')
        for name in ('age_range', 'filled_by', 'learner', 'media_consent', 'waiver_signature', 'is_active'):
            self.assertIn(name, admin_form.form.fields)

    def test_forged_values_are_ignored(self):
        self.process_target()
        before = self.stored()
        self.assertEqual(before['insurance_data']['id_version'], 1)

        self.submit({**self.open_form(), **self.FORGED, 'insurance_processing_updated_by': self.buyer.pk})

        self.assertEqual(self.stored(), before)

    def test_page_opened_before_a_copy_and_a_processing_report_keeps_both(self):
        draft = self.open_form()
        self.process_target()
        before = self.stored()
        self.assertEqual(before['insurance_processing_status'], 'processing')
        self.assertEqual(before['insurance_processing_updated_by_id'], self.superuser.pk)
        self.assertIsNotNone(before['insurance_processing_updated_at'])
        self.assertIs(before['pre_course_answers'][INSURANCE_EVER_SUBMITTED], True)
        self.assertIs(before['pre_course_answers'][INSURANCE_INTAKE_STARTED], True)
        self.assertEqual(insurance_order_sync.form_version(self.target), 1)

        self.submit({**draft, **self.FORGED})

        self.assertEqual(self.stored(), before)

    def test_writes_made_while_the_save_is_running_are_kept(self):
        """The row has been read for the form, then the copy and the report land before the save."""
        admin_class = type(admin.site._registry[MemberDetail])
        save_model = admin_class.save_model
        written = {}

        def write_then_save(model_admin, *args):
            self.process_target()
            written.update(self.stored())
            save_model(model_admin, *args)

        draft = self.open_form()
        with patch.object(admin_class, 'save_model', write_then_save):
            self.submit(draft)

        self.assertEqual(written['insurance_processing_status'], 'processing')
        self.assertEqual(self.stored(), written)


@skipUnless(connection.vendor == 'mysql', '需要 MySQL 的列鎖；SQLite 沒有 SELECT FOR UPDATE')
class FormAndBindingConcurrencyTests(OrderInsuranceSetup, TransactionTestCase):
    """Two real connections: whichever locks the order first, the other waits and neither deadlocks."""

    def run_in_connection(self, user, url, payload, locks, held=None, release=None):
        def record(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if 'FOR UPDATE' in sql and 'FROM `booking_' in sql:
                locks.append(sql)
                if held is not None and not held.is_set():
                    held.set()  # Holding the first booking lock while the other request starts.
                    release.wait(20)
            return result

        try:
            with connection.execute_wrapper(record):
                client = self.authenticated(user)
                return client.post(url, payload, format='json').status_code
        finally:
            connections.close_all()

    def race(self, first):
        group = self.new_order()
        learner = self.learner()
        source = self.place(self.course(0, group=group), learner)
        target = self.place(self.course(1, group=group))
        calls = {
            'form': (self.buyer, MEMBER_URL, {
                'action': 'update_pre_course_form', 'member_id': source.pk, 'age_range': '25-35y',
                'insurance_data': FORM, 'apply_to_member_ids': [target.pk],
            }),
            'bind': (self.buyer, '/booking/snowland/api/learner-profiles/', {
                'action': 'bind', 'member_id': target.pk, 'profile_id': learner.pk,
            }),
        }
        second = 'bind' if first == 'form' else 'form'
        locks = {'form': [], 'bind': []}
        held, release = Event(), Event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                leader = pool.submit(self.run_in_connection, *calls[first], locks[first], held, release)
                self.assertTrue(held.wait(10))
                follower = pool.submit(self.run_in_connection, *calls[second], locks[second])
                with self.assertRaises(TimeoutError):
                    follower.result(timeout=1)  # Blocked on the order row.
            finally:
                release.set()
            statuses = {first: leader.result(timeout=30), second: follower.result(timeout=30)}
        for name, statements in locks.items():
            self.assertIn('FROM `booking_reservationgroup`', statements[0], name)
            ordered = statements[:3]
            self.assertIn('FROM `booking_reservation` ', ordered[1], name)
            self.assertIn('FROM `booking_memberdetail` ', ordered[2], name)
            self.assertTrue(all(' JOIN ' not in sql for sql in ordered), name)
        source.refresh_from_db()
        target.refresh_from_db()
        return statuses, source, target, learner

    def test_binding_first_makes_the_waiting_form_revalidate_its_selection(self):
        statuses, source, target, learner = self.race('bind')
        self.assertEqual(statuses, {'bind': 200, 'form': 400})
        self.assertEqual(target.learner_id, learner.pk)
        self.assert_untouched(source)
        self.assert_untouched(target)
        sys.stderr.write('\n[mysql-concurrency] binding-first: bind 200, waiting form 400, no deadlock\n')

    def test_form_first_makes_binding_wait_and_both_succeed(self):
        statuses, source, target, learner = self.race('form')
        self.assertEqual(statuses, {'form': 200, 'bind': 200})
        self.assertEqual(target.learner_id, learner.pk)
        self.assert_copied(source)
        self.assert_copied(target)
        sys.stderr.write('\n[mysql-concurrency] form-first: form 200, waiting bind 200, no deadlock\n')


class ExtraInsuranceDayTests(OrderInsuranceFixtures):
    url = ADMIN_URL + 'extra-days/'

    def setUp(self):
        super().setUp()
        self.member = self.place(self.course(0), insurance_data=FORM, insurance_completed_at=timezone.now())
        self.later = self.place(self.course(2))

    def sign_in(self, role):
        self.profile.role = role
        self.profile.admin_permissions = ['insurance_records']
        self.profile.save()
        return self.authenticated(User.objects.get(pk=self.manager.pk))

    def toggle(self, offset=1, selected=True, *, api=None, order=None, expected=200):
        response = (api or self.api).post(self.url, {
            'order_id': (order or self.group).pk, 'date': str(self.day(offset)), 'selected': selected,
        }, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response

    def summary(self):
        return next(row for row in self.rows()['order_summaries'] if row['order_id'] == self.group.pk)

    def export(self, **params):
        response = self.api.get(ADMIN_URL, {'status': 'all', 'export': 'csv', **params})
        return list(csv.reader(StringIO(response.content.decode('utf-8-sig'))))

    def test_officer_adds_the_gap_day_and_calendar_report_and_csv_mark_it(self):
        set_minor_insurance_rollout(self.tenant, self.start)
        birth = self.start.replace(year=self.start.year - 14, day=1).isoformat()
        self.member.insurance_data = {**FORM, 'birth_date': birth}
        self.member.save(update_fields=['insurance_data'])
        gap = str(self.day(1))
        self.assertEqual(self.summary()['order_addable_days'], [gap])
        officer = self.sign_in('insurance')
        self.toggle(api=officer)
        self.toggle(api=officer)  # repeated request changes nothing
        self.assertEqual(InsuranceExtraDay.objects.count(), 1)
        self.assertEqual(InsuranceExtraDay.objects.get().created_by_id, self.manager.pk)
        summary = self.summary()
        self.assertEqual(summary['order_extra_days'], [{'date': gap, 'note': ''}])
        self.assertEqual(summary['order_course_dates'], [str(self.day(0)), str(self.day(2))])
        listed = self.rows()['list']
        self.assertEqual(self.rows()['calendar'][gap]['total'], 2)
        self.assertTrue(all(row['order_extra_days'] == [{'date': gap, 'note': ''}] for row in listed))
        self.assertTrue(all(gap not in row['course_dates'] for row in listed))
        table = self.export(course_date=gap)
        self.assertEqual(table[0], ['學員', '訂單編號', '校區', '課程日期', '投保進度', '投保資格', '加保日'])
        self.assertEqual(len(table), 3)
        self.assertIn((FORM['full_name'], '符合', gap), [(row[0], row[5], row[6]) for row in table[1:]])
        self.assertEqual({row[-1] for row in table[1:]}, {gap})
        self.assertTrue(all(gap not in row[3] for row in table[1:]))
        self.toggle(selected=False, api=officer)
        self.toggle(selected=False, api=officer)
        self.assertEqual(self.summary()['order_extra_days'], [])
        self.assertEqual(len(self.export(course_date=gap)), 1)
        removed = InsuranceExtraDay.objects.get()
        self.assertEqual(removed.removed_by_id, self.manager.pk)
        self.assertIsNotNone(removed.removed_at)

    def test_only_insurance_officers_within_their_scope_may_change_days(self):
        for role in ('assistant', 'campus_manager', 'marketing'):
            with self.subTest(role=role):
                api = self.sign_in(role)
                self.toggle(api=api, expected=403)
        self.assertIs(self.rows()['can_manage_extra_days'], True)
        manager = self.sign_in('campus_manager')
        self.assertIs(manager.get(ADMIN_URL, {'page_size': 20}).json()['data']['can_manage_extra_days'], False)
        self.toggle(api=self.member_api, expected=403)
        elsewhere = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_b)
        self.course(0, group=elsewhere)
        self.course(2, group=elsewhere)
        officer = self.sign_in('insurance')
        scoped = officer.post(self.url, {'order_id': elsewhere.pk, 'date': str(self.day(1)), 'selected': True},
                              format='json', HTTP_X_CAMPUS_ID=str(self.campus_a.pk))
        self.assertEqual(scoped.status_code, 404, scoped.data)
        outsider = ReservationGroup.objects.create(client=self.other_tenant)
        self.course(0, group=outsider)
        self.course(2, group=outsider)
        self.toggle(api=officer, order=outsider, expected=404)
        self.assertEqual(InsuranceExtraDay.objects.count(), 0)

    def test_assistant_who_also_holds_the_insurance_position_is_an_officer(self):
        self.sign_in('assistant')
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=self.manager)
        positions = [
            TenantStaffPosition.objects.create(client=self.tenant, name='QA 行政', role='assistant',
                                               permissions=['order_view'], all_campuses=True),
            TenantStaffPosition.objects.create(client=self.tenant, name='QA 保險', role='insurance',
                                               permissions=['insurance_records']),
        ]
        positions[1].campuses.add(self.campus_a)
        apply_position_access(membership, positions, False)
        membership.positions.set(positions)
        self.assertEqual(membership.role, 'assistant')
        api = self.authenticated(User.objects.get(pk=self.manager.pk))
        self.toggle(api=api)
        # Other record edits stay read-only for an assistant role.
        response = api.post(f'{ADMIN_URL}{self.member.pk}/complete/', {'field': 'insurance'}, format='json')
        self.assertEqual(response.status_code, 403)
        session = APIClient(enforce_csrf_checks=True)
        session.force_login(self.manager)
        self.toggle(api=session, selected=False, expected=403)

    def archive_sessions(self):
        Booking.objects.filter(reservation__group=self.group).update(is_deleted=True)

    def test_a_day_can_still_be_cancelled_after_every_session_is_archived(self):
        self.toggle()
        self.archive_sessions()
        self.assertEqual(self.summary()['order_extra_days'][0]['date'], str(self.day(1)))
        self.toggle(expected=404)  # adding still needs a live class day
        self.toggle(3, selected=False, expected=404)  # nothing was ever recorded on this date
        officer = self.sign_in('insurance')
        self.toggle(selected=False, api=officer)
        self.toggle(selected=False, api=officer)  # repeated request changes nothing
        removed = InsuranceExtraDay.objects.get()
        self.assertEqual(removed.removed_by_id, self.manager.pk)
        self.assertIsNotNone(removed.removed_at)

    def test_a_submitted_day_stays_locked_after_every_session_is_archived(self):
        self.toggle()
        self.report_processing(self.member, 'processing')
        self.archive_sessions()
        self.toggle(selected=False, expected=409)
        self.assertIsNone(InsuranceExtraDay.objects.get().removed_at)

    def moved_before_locking(self):
        """The order changes campus after the request starts and before its row is locked."""
        original = QuerySet.select_for_update

        def move(queryset, *args, **kwargs):
            if queryset.model is ReservationGroup:
                ReservationGroup.objects.filter(pk=self.group.pk).update(campus=self.campus_b)
            return original(queryset, *args, **kwargs)

        return patch.object(QuerySet, 'select_for_update', move)

    def test_a_campus_change_before_the_order_lock_blocks_adding_and_cancelling(self):
        officer = self.sign_in('insurance')

        def post(selected):
            return officer.post(self.url, {'order_id': self.group.pk, 'date': str(self.day(1)), 'selected': selected},
                                format='json', HTTP_X_CAMPUS_ID=str(self.campus_a.pk))

        with self.moved_before_locking():
            response = post(True)
        self.assertEqual(response.status_code, 404, response.data)
        self.assertEqual(InsuranceExtraDay.objects.count(), 0)
        ReservationGroup.objects.filter(pk=self.group.pk).update(campus=self.campus_a)
        self.assertEqual(post(True).status_code, 200)
        with self.moved_before_locking():
            response = post(False)
        self.assertEqual(response.status_code, 404, response.data)
        self.assertIsNone(InsuranceExtraDay.objects.get().removed_at)

    def test_closing_pending_work_revalidates_campus_and_order_under_the_lock(self):
        markers = {str(self.member.pk): {'reason': 'conflict', 'at': timezone.now().isoformat()}}
        MemberDetail.objects.filter(pk=self.later.pk).update(
            pre_course_answers={insurance_order_sync.PENDING_KEY: markers})
        officer = self.sign_in('insurance')
        seen = insurance_order_sync.marker_tokens(markers)
        real_lock = insurance_order_sync.lock_order
        elsewhere = self.course(0, group=self.new_order())
        changes = (
            lambda: ReservationGroup.objects.filter(pk=self.group.pk).update(campus=self.campus_b),
            lambda: MemberDetail.objects.filter(pk=self.later.pk).update(reservation=elsewhere),
        )
        for change in changes:
            original = MemberDetail.objects.get(pk=self.later.pk).reservation_id

            def lock_after_change(order_id, change=change):
                change()
                real_lock(order_id)

            with patch('API.admin_views.lock_order', lock_after_change):
                response = officer.post(f'{ADMIN_URL}{self.later.pk}/sync-reviewed/', {'seen': seen}, format='json',
                                        HTTP_X_CAMPUS_ID=str(self.campus_a.pk))
            self.assertEqual(response.status_code, 404, response.data)
            self.later.refresh_from_db()
            self.assertEqual(self.later.pre_course_answers[insurance_order_sync.PENDING_KEY], markers)
            ReservationGroup.objects.filter(pk=self.group.pk).update(campus=self.campus_a)
            MemberDetail.objects.filter(pk=self.later.pk).update(reservation_id=original)
        response = officer.post(f'{ADMIN_URL}{self.later.pk}/sync-reviewed/', {'seen': seen}, format='json',
                                HTTP_X_CAMPUS_ID=str(self.campus_a.pk))
        self.assertEqual(response.status_code, 200, response.data)

    def test_a_withdrawn_but_insured_learner_row_still_locks_the_order(self):
        MemberDetail.objects.filter(pk=self.later.pk).update(is_active=False, insurance_processing_status='insured')
        self.toggle(expected=409)

    def test_days_stay_strictly_between_class_days_and_after_the_cutoff(self):
        for offset in (-1, 0, 2, 3):
            with self.subTest(offset=offset):
                self.toggle(offset, expected=400)
        past = self.new_order()
        self.course(-40, group=past)
        self.course(-20, group=past)
        self.toggle(-31, order=past, expected=400)
        self.assertEqual(InsuranceExtraDay.objects.count(), 0)
        bad = self.api.post(self.url, {'order_id': self.group.pk, 'date': str(self.day(1)), 'selected': 'yes'},
                            format='json')
        self.assertEqual(bad.status_code, 400)

    def test_submitted_or_charged_orders_lock_added_days(self):
        self.toggle()
        for changes in (
            {'insurance_processing_status': 'processing'}, {'insurance_processing_status': 'insured'},
            {'insurance_premium_amount': Decimal('1')},
        ):
            with self.subTest(changes=changes):
                MemberDetail.objects.filter(pk=self.later.pk).update(
                    insurance_processing_status='pending', insurance_premium_amount=None)
                MemberDetail.objects.filter(pk=self.later.pk).update(**changes)
                self.toggle(selected=False, expected=409)
                self.toggle()  # keeping an existing day is not a change
                summary = self.summary()
                self.assertTrue(summary['order_extra_days_locked'])
                self.assertEqual([item['date'] for item in summary['order_extra_days']], [str(self.day(1))])
        InsuranceExtraDay.objects.all().delete()
        self.toggle(expected=409)

    def detail_days(self):
        response = self.api.get(f'{ADMIN_URL}{self.member.pk}/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['order_extra_days']

    def assert_shown_everywhere(self, offset, note):
        expected = [{'date': str(self.day(offset)), 'note': note}]
        self.assertEqual(self.summary()['order_extra_days'], expected)
        self.assertTrue(all(row['order_extra_days'] == expected for row in self.rows()['list']))
        self.assertEqual(self.detail_days(), expected)
        table = self.export(course_date=str(self.day(offset)))
        self.assertEqual({row[-1] for row in table[1:]}, {f'{self.day(offset)}（{note}）' if note else str(self.day(offset))})
        self.assertEqual(len(table), 3)

    def test_calendar_and_reopened_detail_follow_same_transferred_learner_and_booking(self):
        source = self.member.reservation
        destination = self.later.reservation
        booking = Booking.objects.get(reservation=source)
        learner = self.learner('QA 合成轉組')
        self.member.learner = learner
        self.member.save(update_fields=['learner'])
        self.assertNotIn(self.member.pk, {item['id'] for item in self.rows(course_date=str(self.day(2)))['list']})

        # Establish the state after a transfer, retaining both original IDs.
        Booking.objects.filter(pk=booking.pk).update(reservation=destination)
        MemberDetail.objects.filter(pk=self.member.pk).update(reservation=destination)
        booking.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual((booking.reservation_id, self.member.reservation_id), (destination.pk, destination.pk))
        self.assertEqual((booking.date, self.member.learner_id), (self.day(0), learner.pk))

        expected_dates = [str(self.day(0)), str(self.day(2))]
        detail = self.api.get(f'{ADMIN_URL}{self.member.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.json()['id'], self.member.pk)
        self.assertEqual(detail.json()['course_dates'], expected_dates)
        for day in expected_dates:
            with self.subTest(day=day):
                matches = [item for item in self.rows(course_date=day)['list'] if item['id'] == self.member.pk]
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0]['course_dates'], detail.json()['course_dates'])

    def test_extra_day_excludes_an_uncancelled_group_with_no_live_sessions_beside_a_live_group(self):
        empty_group = self.course(3)
        member = self.place(empty_group, self.learner('QA 合成空堂組'))
        gap = str(self.day(1))
        self.toggle()
        self.assertIn(member.pk, {item['id'] for item in self.rows(course_date=gap)['list']})
        Booking.objects.filter(reservation=empty_group).update(is_deleted=True)
        empty_group.refresh_from_db()
        self.assertNotIn(empty_group.status, ('cancelled', 'deleted'))

        detail = self.api.get(f'{ADMIN_URL}{member.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.json()['course_dates'], [])
        self.assertEqual(detail.json()['order_extra_days'], [])
        eligible = {item['id'] for item in self.rows(course_date=gap)['list']}
        self.assertIn(self.later.pk, eligible)
        self.assertNotIn(member.pk, eligible, '同單別組有有效堂次，本組無有效堂次仍不可列入加保日')

    def test_an_archived_group_does_not_count_as_the_orders_live_group(self):
        # The only group with a session left is archived itself, beside an emptied one:
        # the order has no class day, so the detail and the list both keep the extra day.
        empty_group = self.course(3)
        member = self.place(empty_group, self.learner('QA 合成空堂組二'))
        gap = str(self.day(1))
        self.toggle()
        Booking.objects.filter(reservation__group=self.group).exclude(
            reservation_id=self.later.reservation_id).update(is_deleted=True)
        Booking.objects.filter(reservation=empty_group).update(is_deleted=True)
        Reservation.all_objects.filter(pk=self.later.reservation_id).update(is_deleted=True)

        detail = self.api.get(f'{ADMIN_URL}{member.pk}/')
        self.assertTrue(detail.json()['order_extra_days'], detail.data)
        listed = self.rows(course_date=gap)
        self.assertIn(member.pk, {item['id'] for item in listed['list']})
        self.assertGreater(listed['calendar'][gap]['total'], 0)

    def test_the_operations_detail_lists_extra_days(self):
        self.assertEqual(self.detail_days(), [])
        self.toggle()
        self.assert_shown_everywhere(1, '')

    def test_original_record_keeps_extra_day_after_its_lesson_moves(self):
        self.toggle()
        source = self.member.reservation
        destination = self.later.reservation
        learner = self.learner()
        self.member.learner = learner
        self.member.save(update_fields=['learner'])
        logical = self.place(destination, learner)
        lesson = source.bookings.get()
        lesson.reservation = destination
        lesson.save(update_fields=['reservation'])
        revision = OrderRevision.objects.create(group=self.group, version=1, reason='QA split')
        LessonMemberOrigin.objects.create(
            revision=revision, booking=lesson, logical_member=logical,
            original_member=self.member, original_reservation=source, evidence_kind='current_place',
        )
        Reservation.objects.filter(pk=source.pk).update(is_deleted=True)

        self.assertEqual(self.detail_days(), [{'date': str(self.day(1)), 'note': ''}])

    def test_csv_keeps_extra_days_of_orders_without_learner_rows(self):
        order = self.new_order()
        self.course(0, group=order)
        self.course(2, group=order)
        self.toggle(order=order)
        gap = str(self.day(1))
        sn = next(row['sn'] for row in self.rows()['order_summaries'] if row['order_id'] == order.pk)
        for params in ({'course_date': gap}, {}, {'course_date': gap, 'search': sn}):
            with self.subTest(params=params):
                extra = [row for row in self.export(**params)[1:] if row[0] == '尚無學員資料']
                self.assertEqual(extra, [[
                    '尚無學員資料', sn, self.campus_a.name, f'{self.day(0)}、{self.day(2)}', '', '', gap,
                ]])
        self.assertEqual(len(self.export(course_date=str(self.day(5)))), 1)
        self.assertEqual(len(self.export(course_date=gap, search='QA 找不到')), 1)
        # Another campus does not receive this order.
        officer = self.sign_in('insurance')
        elsewhere = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_b)
        self.course(0, group=elsewhere)
        self.course(2, group=elsewhere)
        self.toggle(order=elsewhere)
        response = officer.get(ADMIN_URL, {'status': 'all', 'export': 'csv', 'course_date': gap},
                               HTTP_X_CAMPUS_ID=str(self.campus_a.pk))
        table = list(csv.reader(StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual([row[1] for row in table[1:]], [sn])

    def test_an_order_with_no_effective_class_day_lists_its_members_on_the_extra_day_as_before(self):
        # A cancelled group beside live groups: while a live class day remains, the cancelled member is hidden.
        # Once every live session is archived nothing is left to attend, so everyone is listed again.
        cancelled = self.place(self.course(1, status='cancelled'))
        gap = str(self.day(1))
        self.toggle()
        ids = lambda: {row['id'] for row in self.rows(course_date=gap)['list']}
        self.assertEqual(ids(), {self.member.pk, self.later.pk})
        self.archive_sessions()
        self.assertEqual(ids(), {self.member.pk, self.later.pk, cancelled.pk})
        self.assertEqual(len(self.export(course_date=gap)), 4)

    def test_csv_keeps_extra_days_when_every_learner_row_is_archived_or_filtered_out(self):
        self.toggle()
        gap = str(self.day(1))
        filtered = self.export(course_date=gap, status='completed')
        self.assertEqual([(row[0], row[-1]) for row in filtered[1:]],
                         [('尚無學員資料（目前篩選下無符合學員）', gap)])
        MemberDetail.objects.filter(reservation__group=self.group).update(is_active=False)
        archived = self.export(course_date=gap)
        self.assertEqual([(row[0], row[-1]) for row in archived[1:]], [('尚無學員資料', gap)])

    def test_course_changes_keep_a_submitted_extra_day_and_flag_it(self):
        self.toggle()
        self.report_processing(self.member, 'processing')
        moved = Booking.objects.get(reservation=self.later.reservation)
        moved.date = self.day(4)
        moved.save(update_fields=['date'])
        self.assert_shown_everywhere(1, '')
        # Rescheduled onto the extra day itself.
        moved.date = self.day(1)
        moved.save(update_fields=['date'])
        self.assert_shown_everywhere(1, '與目前上課日重疊，請核對')
        # Now outside the class period.
        moved.date = self.day(0)
        moved.save(update_fields=['date'])
        self.assert_shown_everywhere(1, '超出目前上課期間，請核對')
        # Every course group cancelled: no live class day remains.
        Reservation.objects.filter(group=self.group).update(status='cancelled')
        self.assert_shown_everywhere(1, '已無有效課日，請核對')
        self.assertEqual(self.summary()['order_course_dates'], [])
        self.assertEqual(InsuranceExtraDay.objects.filter(removed_at__isnull=True).count(), 1)

    def test_intake_lead_days_boundary_uses_the_taipei_date(self):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '訂課'})
        setting, _ = ModuleSetting.objects.get_or_create(client=self.tenant, module=module)
        setting.settings = {**setting.settings, 'insurance_cutoff_days': 3}
        setting.save()
        order = self.new_order()
        for day in ('2027-01-10', '2027-01-20'):
            reservation = Reservation.objects.create(group=order)
            Booking.objects.create(reservation=reservation, date=day, start_time='09:00', end_time='12:00')
        # 17:00 UTC on the 9th is already the 10th in Taipei, so the threshold day is the 13th.
        clock = datetime(2027, 1, 9, 17, 0, tzinfo=datetime_timezone.utc)
        with patch('django.utils.timezone.now', return_value=clock):
            for day, expected in (('2027-01-12', 400), ('2027-01-13', 400), ('2027-01-14', 200)):
                with self.subTest(day=day):
                    response = self.api.post(self.url, {'order_id': order.pk, 'date': day, 'selected': True},
                                             format='json')
                    self.assertEqual(response.status_code, expected, response.data)
                    if expected == 400:
                        self.assertEqual(response.data['msg'], '加保日期距今天須多於收件要求的提前天數（台北時間）')
