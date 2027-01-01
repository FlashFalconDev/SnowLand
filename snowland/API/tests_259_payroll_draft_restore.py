"""Card 259 restores a confirmed single-draft archive using synthetic payroll rows."""

from datetime import timedelta
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from Coach.models import PayrollLine, PayrollStatement
from Coach.payroll import add_payroll_adjustment
from Coach.payroll_supplements import verify_course_supplement
from Coach.vehicle_models import VehicleCharge, VehicleDeduction, VehicleTrip
from booking.models import Booking, Reservation, ReservationGroup, TenantOrderArchiveBatch
from booking.operations import record_order_revision
from booking.order_archive import SCOPES, archive_statement_draft, mark_archive_rows

from .tests_255_payroll_regressions import END, MONEY_FIELDS, PAYROLL, START, Payroll255Fixture


class PayrollDraftRestoreTests(Payroll255Fixture, TestCase):
    def preview(self, **window):
        response = self.api.get(PAYROLL + 'batch-candidates/', self.params(**window))
        self.assertEqual(response.status_code, 200)
        return response.data['data']

    def archive(self, statement):
        self.assertEqual(self.api.delete(f'{PAYROLL}{statement.pk}/').status_code, 204)
        statement.refresh_from_db()
        self.assertTrue(statement.is_deleted)
        batch = TenantOrderArchiveBatch.objects.get(client=self.tenant, deleted_at=statement.deleted_at)
        if not hasattr(self, 'confirmations'):
            self.confirmations = {}
        preview = self.preview(start=statement.period_start, end=statement.period_end)
        self.confirmations[batch.pk] = next((
            row['token'] for row in preview.get('restore_candidates', []) if row['coach_id'] == statement.coach_id
        ), None)
        return batch

    def confirmation(self, statement, batch):
        return {'coach_id': statement.coach_id, 'token': getattr(self, 'confirmations', {}).get(batch.pk) or 'invalid'}

    def row(self, statement, batch=None, **window):
        extra = {'restore_confirmations': [self.confirmation(statement, batch)]} if batch else {}
        response = self.batch_response('coaches', coach_ids=[statement.coach_id], **self.params(**window), **extra)
        row, = self.result_rows(response)
        return row

    def snapshot_amounts(self, statement):
        statement.refresh_from_db()
        fields = ('booking_id', 'line_type', 'description', 'quantity', 'unit_amount', 'total_amount', 'metadata')
        return (
            tuple(getattr(statement, field) for field in MONEY_FIELDS),
            list(statement.lines.order_by('line_type', 'booking_id', 'description').values(*fields)),
        )

    def test_partial_overlap_can_open_new_period_without_restoring_draft(self):
        draft = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        self.archive(draft)
        end = END + timedelta(days=1)
        preview = self.preview(end=end)
        self.assertEqual(preview['overlapping_archived_draft_coach_ids'], [self.primary.pk])
        self.assertFalse(preview['restore_candidates'])
        self.assertFalse(PayrollStatement.objects.live().filter(coach=self.primary).exists())
        result = self.row(draft, end=end)
        self.assertEqual(result['status'], 'calculated')
        self.assertNotEqual(result['statement_id'], draft.pk)
        draft.refresh_from_db()
        self.assertTrue(draft.is_deleted)

    def test_restore_shows_business_reason_but_masks_unknown_errors(self):
        draft = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        batch = self.archive(draft)
        reason = '既有手動扣款超過重新計算後的薪資，請先核對'
        with patch('Coach.payroll.calculate_payroll_statement', side_effect=ValueError(reason)):
            self.assertEqual(self.row(draft, batch)['reason'], reason)
        with patch('Coach.payroll.calculate_payroll_statement', side_effect=ValueError('QA private SQL details')):
            self.assertNotIn('QA private SQL details', self.row(draft, batch)['reason'])
        for original, safe in (
            ('介紹人須為同租戶且帳號有效的教練，請由財務核對', '請由財務核對介紹人是否為同一學校且帳號有效的教練'),
            ('匯入訂單 QA-PRIVATE-343 的課程費與加購或指定費須由財務核對', '請由財務核對匯入訂單的課程費、加購及指定費'),
        ):
            with self.subTest(reason=safe), patch(
                'Coach.payroll.calculate_payroll_statement', side_effect=ValueError(original),
            ):
                result = self.row(draft, batch)
                self.assertEqual(result['reason'], safe)
                self.assertNotIn('QA-PRIVATE-343', str(result))
        draft.refresh_from_db()
        self.assertTrue(draft.is_deleted)

    def test_preview_and_unconfirmed_posts_cannot_write(self):
        draft = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        manual = add_payroll_adjustment(statement=draft, description='合成手動保留', amount=123)
        batch = self.archive(draft)
        original = self.snapshot(draft)
        preview = self.preview()
        self.assertIn(self.primary.pk, [row['id'] for row in preview['list']])
        self.assertEqual(preview.get('restore_candidates'), [
            {**self.confirmation(draft, batch), 'name': self.primary.name},
        ])
        self.assertEqual(self.row(draft)['status'], 'restore_confirmation_required')
        campus_rows = self.result_rows(self.batch_response('campus', **self.params()))
        self.assertEqual(campus_rows[0]['status'], 'restore_confirmation_required')
        self.assertEqual(self.native_response(self.primary).status_code, 400)

        unaffected = self.coach('qa-259-unconfirmed-mixed')
        self.lesson(unaffected, day=START)
        mixed = self.batch_response('coaches', coach_ids=[unaffected.pk, self.primary.pk], **self.params())
        self.assertEqual(mixed.status_code, 409)
        self.assertFalse(PayrollStatement.all_objects.filter(coach=unaffected).exists())
        self.assertEqual(self.snapshot(draft), original)
        batch.refresh_from_db()
        self.assertIsNone(batch.restored_at)
        self.assertTrue(PayrollLine.all_objects.get(pk=manual.pk).is_deleted)

    def test_confirmed_recalc_matches_native_amounts_and_preserves_audit_once(self):
        self.primary_group.referral_user = self.primary.user
        self.primary_group.save(update_fields=['referral_user'])
        _, removed = self.lesson(self.primary, day=START + timedelta(days=1))
        draft = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        manual = add_payroll_adjustment(statement=draft, description='合成手動保留', amount=123)
        now = timezone.now()
        trip = VehicleTrip.objects.create(campus=self.campus, driver=self.primary, purpose='lesson',
                                          starts_at=now, ends_at=now + timedelta(hours=1))
        charge = VehicleCharge.objects.create(trip=trip, coach=self.primary, amount_twd=100,
                                             first_month=START, last_month=START)
        deduction = VehicleDeduction.objects.create(charge=charge, statement=draft, amount_twd=45)
        _, added = self.lesson(self.primary, day=END, status='manually_assigned')

        def change_lessons():
            Booking.objects.filter(pk=removed.pk).update(is_deleted=True)
            Reservation.objects.filter(pk=added.reservation_id).update(status='completed')

        with transaction.atomic():
            change_lessons()
            self.assertEqual(self.native(self.primary)['total_amount'], 4923)
            direct = self.snapshot_amounts(draft)
            transaction.set_rollback(True)

        batch = self.archive(draft)
        change_lessons()
        archived_at = batch.deleted_at
        row = self.row(draft, batch)
        self.assertEqual((row['status'], row['statement_id'], row['restored']), ('calculated', draft.pk, True))
        self.assertEqual(self.snapshot_amounts(draft), direct)
        self.assertFalse(PayrollLine.all_objects.filter(statement=draft, booking=removed).exists())
        self.assertTrue(draft.lines.filter(booking=added, line_type='course').exists())
        self.assertEqual(draft.lines.filter(line_type='referral').count(), 1)
        self.assertEqual(list(draft.lines.filter(line_type='adjustment').values_list('id', flat=True)), [manual.pk])
        self.assertEqual(list(VehicleDeduction.objects.live().filter(statement=draft)
                              .values_list('id', 'amount_twd')), [(deduction.pk, 45)])
        batch.refresh_from_db()
        self.assertEqual((batch.actor_id, batch.restored_by_id, batch.deleted_at),
                         (self.actor.pk, self.actor.pk, archived_at))
        self.assertIsNotNone(batch.restored_at)
        restored_at = batch.restored_at
        before = self.snapshot(draft)
        self.assertEqual(self.row(draft, batch)['status'], 'restore_confirmation_required')
        self.assertEqual(self.snapshot(draft), before)
        batch.refresh_from_db()
        self.assertEqual(batch.restored_at, restored_at)
        self.assertEqual(TenantOrderArchiveBatch.objects.filter(client=self.tenant).count(), 1)

    def test_restored_draft_recalculates_only_work_not_already_supplemented(self):
        _, newly_completed = self.lesson(self.primary, day=END, status='manually_assigned')
        draft = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        self.assertEqual(list(draft.lines.filter(line_type='course').values_list('booking_id', flat=True)),
                         [self.primary_booking.pk])
        archive = self.archive(draft)

        old_day = START - timedelta(days=1)
        historical = PayrollStatement.objects.create(
            coach=self.primary, campus=self.campus, period_start=old_day, period_end=old_day, status='confirmed',
        )
        Booking.objects.filter(pk=self.primary_booking.pk).update(date=old_day)
        record_order_revision(
            self.primary_group, user=self.actor, reason='合成完課封存',
            completed_reservation_id=self.primary_booking.reservation_id,
            completed_lessons=[{'booking_id': self.primary_booking.pk}],
        )
        supplement, created = verify_course_supplement(
            source_statement=historical, booking_id=self.primary_booking.pk, amount=2000,
            note='合成補計', actor=self.actor,
        )
        self.assertTrue(created)
        Booking.objects.filter(pk=self.primary_booking.pk).update(date=START)
        Reservation.objects.filter(pk=newly_completed.reservation_id).update(status='completed')

        row = self.row(draft, archive)
        self.assertEqual((row['status'], row['statement_id'], row['restored']), ('calculated', draft.pk, True))
        draft.refresh_from_db()
        self.assertEqual(draft.course_pay, 2000)
        self.assertEqual(list(draft.lines.filter(line_type='course').values_list('booking_id', flat=True)),
                         [newly_completed.pk])
        self.assertEqual(historical.course_supplements.get().pk, supplement.pk)

    def test_changed_archive_and_different_period_require_a_new_confirmation(self):
        draft = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        first = self.archive(draft)
        self.assertEqual(self.row(draft, first)['status'], 'calculated')
        second = self.archive(draft)
        other = self.coach('qa-259-other')
        self.lesson(other, day=START)
        other_draft = PayrollStatement.objects.get(pk=self.native(other)['id'])
        other_batch = self.archive(other_draft)
        before = self.snapshot(draft, other_draft)
        self.assertEqual(self.row(draft, first)['status'], 'restore_confirmation_required')
        self.assertEqual(self.row(draft, other_batch)['status'], 'restore_confirmation_required')
        self.assertEqual(self.row(draft, second, end=END + timedelta(days=1))['status'],
                         'restore_confirmation_required')
        self.assertEqual(self.snapshot(draft, other_draft), before)

        # Even if someone edits the supplied period to match the changed archived row,
        # the proof authorizes only the original period and original authenticated actor.
        self.assertEqual(self.row(draft, other_batch)['status'], 'restore_confirmation_required')
        PayrollStatement.all_objects.filter(pk=draft.pk).update(period_end=END + timedelta(days=1))
        self.assertEqual(self.row(draft, second, end=END + timedelta(days=1))['status'],
                         'restore_confirmation_required')
        PayrollStatement.all_objects.filter(pk=draft.pk).update(period_end=END)
        api, _ = self.staff('qa-259-new-operator', ['payroll_statements'])
        response = api.post(PAYROLL + 'calculate/', {
            'coach': draft.coach_id, **self.params(), 'restore_token': self.confirmation(draft, second)['token'],
        }, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(draft, other_draft), before)

    def test_mixed_batch_rolls_back_only_the_real_failing_transaction(self):
        success = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        success_batch = self.archive(success)
        broken = self.coach('qa-259-failure')
        self.lesson(broken, day=END)
        bad = PayrollStatement.objects.get(pk=self.native(broken)['id'])
        bad_batch = self.archive(bad)
        live = self.coach('qa-259-live')
        self.lesson(live, day=END)
        live_statement = self.statement(live)
        paid = self.statement(self.coach('qa-259-paid'), status='paid')
        untouched = self.snapshot(bad, paid)
        original = PayrollLine.objects.create

        def fail_second_insert(**values):
            if values['statement'].pk == bad.pk:
                self.assertTrue(PayrollStatement.objects.live().filter(pk=bad.pk).exists())
                self.assertTrue(PayrollStatement.objects.live().filter(pk=success.pk).exists())
                values['description'] = None  # Real NOT NULL violation inside the recalculation.
            return original(**values)

        confirmations = [self.confirmation(success, success_batch), self.confirmation(bad, bad_batch)]
        with patch('Coach.payroll.PayrollLine.objects.create', side_effect=fail_second_insert):
            rows = self.result_rows(self.batch_response(
                'coaches', coach_ids=[row.coach_id for row in (success, bad, live_statement, paid)],
                **self.params(), restore_confirmations=confirmations,
            ))
        self.assertEqual([row['status'] for row in rows], ['calculated', 'failed', 'calculated', 'skipped_locked'])
        self.assertEqual(rows[1]['reason'], '計算失敗，請核對此筆後再試')
        self.assertEqual(self.snapshot(bad, paid), untouched)
        bad_batch.refresh_from_db()
        success_batch.refresh_from_db()
        self.assertIsNone(bad_batch.restored_at)
        self.assertIsNotNone(success_batch.restored_at)

    def test_campus_preview_and_posts_keep_archive_scope_and_source(self):
        valid = self.statement(self.coach('qa-259-draft-only'))
        valid_batch = self.archive(valid)
        outside = self.coach('qa-259-other-campus', campus=self.other)
        foreign = self.coach('qa-259-foreign', campus=self.foreign_campus)
        for coach, campus in ((outside, self.other), (foreign, self.foreign_campus)):
            draft = PayrollStatement.objects.create(coach=coach, campus=campus, period_start=START, period_end=END)
            archive_statement_draft(campus.client, self.actor, draft)
            denied = self.api.get(PAYROLL + 'batch-candidates/', self.params(campus=campus))
            self.assertIn(denied.status_code, (403, 404))
            self.assertIn(self.batch_response('campus', **self.params(campus=campus)).status_code, (403, 404))

        unsafe = self.statement(self.primary)
        targets = {scope.label: [] for scope in SCOPES}
        targets[PayrollStatement._meta.label] = [unsafe.pk]
        targets[ReservationGroup._meta.label] = [self.primary_group.pk]
        bad_batch = mark_archive_rows(self.tenant, self.actor, targets, 'x' * 64)
        external = self.statement(self.coach('qa-259-historical'), status='confirmed')
        historical_batch = archive_statement_draft(self.tenant, self.actor, external)

        preview = self.preview()
        self.assertEqual(preview.get('restore_candidates'), [
            {**self.confirmation(valid, valid_batch), 'name': valid.coach.name},
        ])
        self.assertEqual(self.row(unsafe, bad_batch)['status'], 'archive_blocked')
        self.assertEqual(self.row(external, historical_batch)['status'], 'archive_blocked')
        unknown = self.statement(self.coach('qa-259-missing-source'))
        unknown_batch = self.archive(unknown)
        TenantOrderArchiveBatch.objects.filter(pk=unknown_batch.pk).update(plan_digest='x' * 64)
        self.assertEqual(self.row(unknown, unknown_batch)['status'], 'archive_blocked')

        formerly_sent = self.statement(self.coach('qa-259-previously-published'))
        formerly_sent.published_at = timezone.now()
        formerly_sent.save(update_fields=['published_at'])
        sent_batch = self.archive(formerly_sent)
        self.assertEqual(self.row(formerly_sent, sent_batch)['status'], 'archive_blocked')

        self.assertTrue(ReservationGroup.all_objects.get(pk=self.primary_group.pk).is_deleted)
        result = self.result_rows(self.batch_response(
            'campus', **self.params(), restore_confirmations=[self.confirmation(valid, valid_batch)],
        ))
        self.assertEqual([(row['coach_id'], row['status']) for row in result], [(valid.coach_id, 'calculated')])

    def test_different_period_ignores_only_a_safe_deleted_draft_and_prevents_double_pay(self):
        old = PayrollStatement.objects.get(pk=self.native(self.primary)['id'])
        archive = self.archive(old)
        new_end = END + timedelta(days=1)
        response = self.native_response(self.primary, end=new_end)
        self.assertEqual(response.status_code, 200, '合格已刪草稿的不同期間不應擋新單')
        self.assertEqual(response.data['data']['course_pay'], 2000)
        self.assertEqual(self.row(old, archive)['status'], 'archive_blocked')
        self.assertEqual(PayrollStatement.objects.live().filter(coach=self.primary).count(), 1)
        self.assertEqual(PayrollLine.objects.live().filter(booking=self.primary_booking, line_type='course').count(), 1)

        for status in ('draft', 'review', 'confirmed', 'paid'):
            coach = self.coach(f'qa-259-overlap-{status}')
            self.lesson(coach, day=START)
            locked = self.statement(coach, status=status)
            self.assertEqual(self.native_response(coach, end=new_end).status_code, 400)
            if status != 'draft':
                archive_statement_draft(self.tenant, self.actor, locked)
                self.assertEqual(self.native_response(coach, end=new_end).status_code, 400)

        unsafe = self.statement(self.coach('qa-259-unknown-overlap'))
        PayrollStatement.all_objects.filter(pk=unsafe.pk).update(is_deleted=True)
        self.lesson(unsafe.coach, day=START)
        self.assertEqual(self.native_response(unsafe.coach, end=new_end).status_code, 400)
