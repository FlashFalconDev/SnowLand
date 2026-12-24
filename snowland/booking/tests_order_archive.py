import csv
import json
from datetime import date, time, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import Permission, User
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.db.models.signals import post_delete
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach, PayrollLine, PayrollStatement, StaffIncentiveLine, StaffIncentiveStatement
from Coach.payroll import calculate_payroll_statement
from Coach.staff_incentives import calculate_staff_incentive
from Coach.vehicle_models import VehicleCharge, VehicleDeduction, VehicleExpense, VehicleTrip
from Coach.vehicle_payroll import charge_balance
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseTemplate, CourseType, DiscountCode
from Resorts.models import Campus, Resorts

from .amendment_balances import group_balances
from .api_views import get_booked_slots, member_notification_queryset, notification_unread_count
from .call_back import call_back
from .discount_usage import rebuild_discount_usage, record_checkout_discount_usage
from .models import (
    Booking, CancellationRequest, CourseAlbumAsset, CourseEvaluation, CourseMedia, MemberCourseDocumentRevision,
    MemberDetail, MemberLoyaltyAccount, MemberLoyaltyEntry, MemberWaiverSignature, NotificationDelivery,
    NotificationTemplate, OrderAmendment, OrderAmendmentEvent, OrderDiscountUsage, OrderLoyalty, OrderImportBatch, OrderRevision, ParticipantInvitation,
    Payment, Reservation, ReservationGroup, SharedCourseClass, TenantOrderArchiveBatch,
)
from .operations import calculate_refund
from .order_archive import SCOPES, build_archive_plan, mark_archive_rows, reconcile_archive
from .payment_access import payment_access_token
from .tasks import expire_unpaid_payment


class OrderArchiveTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='Archive fixture', internal_code='archive-fixture')
        cls.other = Client.objects.create(name='Another school', internal_code='another-school')
        cls.actor = User.objects.create_superuser('archive-platform')
        cls.staff = User.objects.create_user('archive-hq', is_staff=True)
        cls.owner = User.objects.create_user('archive-owner')
        cls.coach_user = User.objects.create_user('archive-coach')
        TenantStaffMembership.objects.create(user=cls.staff, client=cls.tenant, is_manager=True,
            role='hq_admin', all_campuses=True, admin_permissions=['orders'])
        cls.staff.user_permissions.add(Permission.objects.get(codename='view_reservationgroup'))
        cls.campus = Campus.objects.create(client=cls.tenant, name='Archive campus', code='archive')
        cls.resort = Resorts.objects.create(client=cls.tenant, name='archive-resort')
        cls.coach = Coach.objects.create(client=cls.tenant, user=cls.coach_user, name='Archive coach')
        cls.coach.campuses.add(cls.campus)
        TenantStaffMembership.objects.create(user=cls.coach_user, client=cls.tenant, role='coach', is_coach=True)
        category = CourseCategory.objects.create(client=cls.tenant, name='Archive course')
        course_type = CourseType.objects.create(category=category, name='Private lesson')
        template = CourseTemplate.objects.create(course_type=course_type, name='Private lesson', duration_hours=2)
        cls.day = date(2026, 1, 15)
        slot = dict(client=cls.tenant, campus=cls.campus, resort=cls.resort, template=template,
                    start_time=time(9), end_time=time(11), ability_level='1', minimum_students=2)
        cls.customer_class = SharedCourseClass.objects.create(date=cls.day, opening_mode='customer', **slot)
        cls.school_class = SharedCourseClass.objects.create(date=cls.day + timedelta(days=1), opening_mode='school', **slot)
        cls.group = ReservationGroup.objects.create(client=cls.tenant, campus=cls.campus, user=cls.owner)
        cls.other_group = ReservationGroup.objects.create(client=cls.other)
        cls.unknown_group = ReservationGroup.objects.create()
        cls.reservation = Reservation.objects.create(
            group=cls.group, resort=cls.resort, preferred_coach=cls.coach, shared_course_class=cls.customer_class,
            status='completed', number_of_people=3, course_fee=900,
        )
        cls.booking = Booking.objects.create(reservation=cls.reservation, date=cls.day, start_time=time(9), end_time=time(11))
        cls.member = MemberDetail.objects.create(reservation=cls.reservation, user=cls.owner)
        cls.exited = MemberDetail.all_objects.create(reservation=cls.reservation, is_active=False)
        cls.payment = Payment.objects.create(reservation_group=cls.group, status='paid')
        cls.evaluation = CourseEvaluation.objects.create(booking=cls.booking, member=cls.member, coach=cls.coach)
        cls.signature = MemberWaiverSignature.objects.create(member=cls.member, signed_at=timezone.now(), strokes=[])
        cls.media = CourseMedia.objects.create(evaluation=cls.evaluation, media_type='photo', file='course-records/fixture.png')
        cls.album = CourseAlbumAsset.objects.create(booking=cls.booking, media_type='photo', file='course-albums/fixture.png')
        cls.album.tagged_members.add(cls.member)
        cls.invitation = ParticipantInvitation.objects.create(member=cls.member, expires_at=timezone.now() + timedelta(days=1))
        revision = OrderRevision.objects.create(group=cls.group, version=1)
        cls.document = MemberCourseDocumentRevision.objects.create(member=cls.member, revision=revision)
        cls.amendment = OrderAmendment.objects.create(group=cls.group, revision=revision, request_key=uuid4(), previous_total=900,
            new_total=900, difference_amount=0, balance_amount=0)
        OrderAmendmentEvent.objects.create(amendment=cls.amendment, request_key=uuid4())
        CancellationRequest.objects.create(group=cls.group, reason='other', status='refunded')
        cls.notification_template = NotificationTemplate.objects.create(client=cls.tenant, name='Archive notice', channel='in_app')
        notification = dict(template=cls.notification_template, recipient=str(cls.owner.pk), scheduled_at=timezone.now())
        cls.delivery = NotificationDelivery.objects.create(group=cls.group, **notification)
        cls.manual = NotificationDelivery.objects.create(**notification)
        cls.unknown_delivery = NotificationDelivery.objects.create(group=cls.unknown_group, **notification)
        cls.account = MemberLoyaltyAccount.objects.create(client=cls.tenant, user=cls.owner, points=260,
            previous_points=50, reward_balance=35)
        loyalty = OrderLoyalty.objects.create(group=cls.group, account=cls.account, policy_revision=1, rules={})
        MemberLoyaltyEntry.objects.create(account=cls.account, order=loyalty, kind='purchase', points_delta=210, rewards_delta=30)
        cls.payroll = PayrollStatement.objects.create(campus=cls.campus, coach=cls.coach,
            period_start=cls.day, period_end=cls.day, status='confirmed')
        PayrollLine.objects.create(statement=cls.payroll, booking=cls.booking, line_type='course', total_amount=900)
        cls.incentive = StaffIncentiveStatement.objects.create(campus=cls.campus, user=cls.staff, month=cls.day.replace(day=1))
        StaffIncentiveLine.objects.create(statement=cls.incentive, group=cls.group, entry_key='earn:fixture',
            line_type='earning', event_date=cls.day, base_amount=900, percent=10, amount=90)
        now = timezone.now()
        cls.trip = VehicleTrip.objects.create(campus=cls.campus, driver=cls.coach, purpose='lesson',
            starts_at=now, ends_at=now + timedelta(hours=1))
        cls.trip.participants.add(cls.coach)
        cls.expense = VehicleExpense.objects.create(trip=cls.trip, kind='toll', amount_yen=100, receipt='vehicle-receipts/test.png')
        cls.charge = VehicleCharge.objects.create(trip=cls.trip, coach=cls.coach, amount_twd=100, first_month=cls.day, last_month=cls.day)
        cls.deduction = VehicleDeduction.objects.create(charge=cls.charge, statement=cls.payroll, amount_twd=10)

    def command(self, *args, code='archive-fixture'):
        output = StringIO()
        call_command('soft_delete_tenant_orders', '--client-code', code, *args, stdout=output)
        return output.getvalue()

    def import_evidence(self, extra_results=None):
        batch = OrderImportBatch.objects.create(client=self.tenant, status='committed', commit_results={
            '2': {'status': 'created', 'order_id': self.group.pk}, **(extra_results or {}),
        })
        OrderRevision.objects.filter(group=self.group, version=1).update(
            change_type='create', reason='內部導入', snapshot={'import_batch_id': batch.pk},
        )
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={
            'import_source': '內部導入', 'import_batch_id': batch.pk,
            'source_order_number': 'SYNTHETIC-ARCHIVE', 'import_fingerprint': 'synthetic',
        })
        return batch

    def apply_whitelist(self, digest=None):
        selector = ['--order-ids', str(self.group.pk)]
        digest = digest or self.command('--dry-run', *selector).split('plan_digest=')[1].strip()
        return self.command('--apply', *selector, '--confirm-client-code', self.tenant.internal_code,
                            '--expected-plan-digest', digest, '--actor-id', str(self.actor.pk))

    def apply(self):
        # Visibility and historical-restore tests still exercise batches created
        # before the whitelist requirement. Build those states only as fixtures.
        targets = {}
        for scope in SCOPES:
            rows = scope.valid_rows(self.tenant).live()
            if scope.model is SharedCourseClass:
                rows = rows.filter(opening_mode='customer')
            targets[scope.label] = list(rows.values_list('pk', flat=True))
        with transaction.atomic():
            batch = mark_archive_rows(self.tenant, self.actor, targets, 'fixture')
            reconcile_archive(self.tenant)
        return f'batch={batch.pk}'

    def assert_live(self, row, visible):
        self.assertEqual(type(row).all_objects.live().filter(pk=row.pk).exists(), visible, type(row)._meta.label)

    def test_archive_protects_a_revision_referenced_by_another_orders_amendment(self):
        self.import_evidence()
        revision = OrderRevision.objects.create(group=self.group, version=2, change_type='add')
        outside = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        adjustment = OrderAmendment.objects.create(
            group=outside, revision=revision, request_key=uuid4(), previous_total=100, new_total=200,
            difference_amount=100,
        )
        preview = self.command('--dry-run', '--order-ids', str(self.group.pk))
        self.assertIn('amendment_ownership_conflict=1', preview)
        with self.assertRaisesMessage(CommandError, '歸戶矛盾'):
            self.apply_whitelist()
        for row in (self.group, revision, outside, adjustment):
            self.assert_live(row, True)

    def test_import_adjustment_csv_before_and_after_archive(self):
        batch = self.import_evidence()
        posted = date(2026, 1, 14)
        extra = Payment.objects.create(
            reservation_group=self.group, status='paid', DataJSON={'amount': 90}, bank_posted_date=posted,
        )
        settled_at = timezone.now().replace(microsecond=0)
        OrderAmendment.all_objects.filter(pk=self.amendment.pk).update(
            status='settled', difference_amount=300, balance_amount=300, settled_at=settled_at,
            reason='fixture note@example.test',
        )
        outside_payment = Payment.objects.create(reservation_group=self.other_group, status='paid', DataJSON={'amount': 40})

        def export(*args):
            output = StringIO()
            call_command('export_import_adjustments', '--client-code', self.tenant.internal_code, *args, stdout=output)
            return output.getvalue().strip()

        by_batch = ('--import-batch', str(batch.pk))
        by_order = ('--order-ids', str(self.group.pk))
        self.assertEqual(export(*by_batch), 'dry_run=1 root_orders=1 csv_rows=2')
        preview = self.command('--dry-run', *by_batch)
        self.assertIn('root_orders=1 amendments=1 payments=2', preview)
        self.assert_live(self.group, True)
        with self.assertRaisesMessage(CommandError, '跨租戶'):
            export('--order-ids', str(self.group.pk), str(self.other_group.pk))
        with self.assertRaisesMessage(CommandError, 'unrecognized arguments: --apply'):
            export(*by_batch, '--apply')

        with TemporaryDirectory() as directory:
            before, after = Path(directory) / 'before.csv', Path(directory) / 'after.csv'
            export(*by_batch, '--csv', str(before))
            self.apply_whitelist()
            export('--dry-run', *by_order, '--csv', str(after))
            self.assertEqual(before.read_bytes(), after.read_bytes())
            with after.open(encoding='utf-8-sig', newline='') as file:
                header, amendment, payment = list(csv.reader(file))
        self.assertEqual(header, [
            '來源訂單編號', '系統單號', '差額／改單編號', '差額金額（TWD）', '已付金額', '已付幣別', '付款時間', '說明',
        ])
        self.assertEqual(amendment, [
            'SYNTHETIC-ARCHIVE', self.group.order_number, f'改單 #{self.amendment.pk}', '300', '300', 'TWD',
            settled_at.isoformat(), '匯入差額／已結清',
        ])
        self.assertEqual(payment[:7], [
            'SYNTHETIC-ARCHIVE', self.group.order_number, f'付款 #{extra.pk}', '', '90', 'TWD', posted.isoformat(),
        ])
        self.assert_live(extra, False)
        self.assert_live(outside_payment, True)

    def test_preview_apply_restore_whitelist_and_preserve_history(self):
        self.assertEqual(len(SCOPES), 24)
        batch_source = self.import_evidence({'3': {
            'status': 'created', 'photo_mode': 'attach', 'order_id': self.other_group.pk,
        }, '4': {'status': 'skipped', 'order_id': self.other_group.pk}})
        batch_source.status = 'previewed'
        batch_source.save(update_fields=['status'])
        preview = self.command('--dry-run', '--import-batch', str(batch_source.pk))
        self.assertIn('root_orders=1 amendments=1 payments=1', preview)
        self.assertIn('booking.MemberDetail scope_total=2 already_deleted=0 pending=2', preview)
        self.assertIn('trip_ownership_unproven=1', preview)
        self.assertIn('重匯的新堂次可能再次計薪', preview)
        self.assertFalse(TenantOrderArchiveBatch.objects.exists())
        self.assert_live(self.group, True)
        cache_key = f'course_data_optimized_v2_{self.tenant.internal_code}'
        cache.set(cache_key, 'old')
        deleted = Mock()
        post_delete.connect(deleted)
        try:
            with self.captureOnCommitCallbacks(execute=True):
                output = self.apply_whitelist()
        finally:
            post_delete.disconnect(deleted)
        deleted.assert_not_called()
        self.assertIsNone(cache.get(cache_key))
        batch = TenantOrderArchiveBatch.objects.get(pk=output.split('batch=')[1].strip())
        for scope in SCOPES:
            ids = batch.targets[scope.label]
            if scope.model in (PayrollStatement, StaffIncentiveStatement, VehicleTrip,
                               VehicleExpense, VehicleCharge, VehicleDeduction):
                self.assertEqual(ids, [], scope.label)
                continue
            self.assertTrue(ids, scope.label)
            self.assertEqual(scope.rows().filter(pk__in=ids, is_deleted=True, deleted_by=self.actor).count(), len(ids))
            self.assertFalse(scope.rows().live().filter(pk__in=ids).exists())
        for row in (self.school_class, self.other_group, self.unknown_group, self.manual, self.unknown_delivery):
            self.assert_live(row, True)
        self.assertEqual(CourseMedia.objects.get(pk=self.media.pk).evaluation_id, self.evaluation.pk)
        self.assertTrue(self.album.tagged_members.filter(pk=self.member.pk).exists())
        self.assertTrue(MemberWaiverSignature.objects.filter(pk=self.signature.pk).exists())
        self.assert_live(self.album.booking, False)
        self.expense.refresh_from_db()
        self.assertEqual(self.expense.receipt.name, 'vehicle-receipts/test.png')
        self.account.refresh_from_db()
        self.assertEqual((self.account.points, self.account.reward_balance), (50, 5))
        with self.assertRaisesMessage(CommandError, '已封存'):
            self.apply_whitelist()

        self.assertIn('restored_batch=', self.command('--restore', '--batch', str(batch.pk)))
        for scope in SCOPES:
            ids = batch.targets[scope.label]
            self.assertEqual(scope.rows().live().filter(pk__in=ids, deleted_at=None, deleted_by=None).count(), len(ids))
        self.exited.refresh_from_db()
        self.assertFalse(self.exited.is_active)
        self.account.refresh_from_db()
        self.assertEqual((self.account.points, self.account.reward_balance), (260, 35))

    def test_validation_drift_and_unsafe_scope_leave_flags_unchanged(self):
        self.import_evidence()
        selector = ['--order-ids', str(self.group.pk)]
        with self.assertRaisesMessage(CommandError, '必須指定'):
            self.command('--dry-run')
        for invalid in ('*', 'archive', 'Archive-Fixture', 'archive-fixture '):
            with self.subTest(code=invalid), self.assertRaises(CommandError):
                self.command('--dry-run', *selector, code=invalid)
        for group in (self.other_group, self.unknown_group):
            with self.assertRaisesMessage(CommandError, '跨租戶'):
                self.command('--dry-run', '--order-ids', str(group.pk))
        manual = ReservationGroup.objects.create(client=self.tenant)
        with self.assertRaisesMessage(CommandError, '缺少成功新建'):
            self.command('--dry-run', '--order-ids', str(manual.pk))
        test_order = ReservationGroup.objects.create(client=self.tenant, is_test=True)
        with self.assertRaisesMessage(CommandError, '測試資料'):
            self.command('--dry-run', '--order-ids', str(test_order.pk))
        digest = build_archive_plan(self.tenant, [self.group.pk]).digest
        Reservation.objects.create(group=self.group)
        with self.assertRaisesMessage(CommandError, '計畫已變動'):
            self.apply_whitelist(digest)
        self.delivery.status = 'sending'
        self.delivery.save(update_fields=['status'])
        with self.assertRaisesMessage(CommandError, '尚未結案'):
            self.apply_whitelist()
        self.assert_live(self.group, True)
        self.delivery.status = 'scheduled'
        self.delivery.save(update_fields=['status'])
        surviving = Reservation.objects.create(group=manual, shared_course_class=self.customer_class)
        plan = build_archive_plan(self.tenant, [self.group.pk])
        self.assertEqual(plan.counts['booking.SharedCourseClass']['outside_reservations'], 1)
        self.apply_whitelist()
        self.assert_live(self.customer_class, True)
        self.assert_live(surviving, True)
        self.assert_live(test_order, True)

    def test_reconciliation_failure_rolls_back_all_flags_and_batch(self):
        self.import_evidence()
        with patch('booking.order_archive.rebuild_discount_usage', side_effect=IntegrityError):
            with self.assertRaisesMessage(CommandError, '所有變更已回滾'):
                self.apply_whitelist()
        self.assertFalse(TenantOrderArchiveBatch.objects.exists())
        self.assert_live(self.group, True)
        self.assert_live(self.incentive, True)
        self.account.refresh_from_db()
        self.assertEqual((self.account.points, self.account.reward_balance), (260, 35))

    def test_restore_blocks_new_paid_replacement_and_overlapping_lesson(self):
        source = self.import_evidence()
        source.status = 'previewed'
        source.save(update_fields=['status'])
        self.booking.is_scheduled = True
        self.booking.save(update_fields=['is_scheduled'])
        self.apply_whitelist()
        batch = TenantOrderArchiveBatch.objects.get()
        replacement = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        reserved = Reservation.objects.create(
            group=replacement, preferred_coach=self.coach, status='auto_assigned',
        )
        overlap = Booking.objects.create(
            reservation=reserved, date=self.day, start_time=time(10), end_time=time(12), is_scheduled=True,
        )
        with self.assertRaisesMessage(CommandError, '撞期'):
            self.command('--restore', '--batch', str(batch.pk))
        overlap.delete()
        OrderRevision.objects.create(group=replacement, version=1, change_type='create',
                                     snapshot={'import_predecessor_ids': [self.group.pk]})
        Payment.objects.create(reservation_group=replacement, status='paid')
        with self.assertRaisesMessage(CommandError, '付款與還原衝突'):
            self.command('--restore', '--batch', str(batch.pk))
        Payment.all_objects.filter(pk=self.payment.pk).update(reservation_group=replacement, is_deleted=False)
        with self.assertRaisesMessage(CommandError, '付款與還原衝突'):
            self.command('--restore', '--batch', str(batch.pk))
        self.assert_live(self.group, False)
        batch.refresh_from_db()
        self.assertIsNone(batch.restored_at)

    def test_payroll_and_incentive_keys_stay_occupied_and_restore_checks_overlap(self):
        self.apply()
        batch = TenantOrderArchiveBatch.objects.get()
        period = dict(coach=self.coach, campus=self.campus, period_start=self.day, period_end=self.day)
        with self.assertRaisesMessage(ValueError, '封存薪資單'):
            calculate_payroll_statement(**period)
        with self.assertRaisesMessage(ValueError, '封存員工獎金'):
            calculate_staff_incentive(user=self.staff, campus=self.campus, month=self.incentive.month)
        with self.assertRaises(IntegrityError), transaction.atomic():
            PayrollStatement.all_objects.create(**period)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StaffIncentiveStatement.all_objects.create(user=self.staff, campus=self.campus, month=self.incentive.month)
        PayrollStatement.all_objects.create(**{**period, 'period_end': self.day + timedelta(days=1)})
        with self.assertRaisesMessage(CommandError, '日期與有效期間重疊'):
            self.command('--restore', '--batch', str(batch.pk))
        self.assert_live(self.group, False)

    def test_console_and_member_history_hide_archive_while_platform_can_read(self):
        self.apply()
        api = APIClient()
        url = f'/api/admin/archive-fixture/orders/{self.group.pk}/'
        api.force_authenticate(self.staff)
        self.assertEqual(api.get(url).status_code, 404)
        api.force_authenticate(self.actor)
        self.assertEqual(api.get(url).status_code, 404)
        api.force_authenticate(self.owner)
        history = api.get('/booking/archive-fixture/api/reservation-history/')
        self.assertEqual(history.status_code, 200, history.data)
        self.assertNotContains(history, self.group.order_number)

        listing = reverse('admin:booking_reservationgroup_changelist')
        detail = reverse('admin:booking_reservationgroup_change', args=[self.group.pk])
        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get(listing), '僅已刪除')
        self.assertEqual(self.client.get(detail).status_code, 302)
        self.client.force_login(self.actor)
        self.assertContains(self.client.get(listing, {'archive': 'deleted'}), detail)
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.assertEqual(self.client.post(detail, {'name': 'changed'}).status_code, 403)
        delete_url = reverse('admin:booking_reservationgroup_delete', args=[self.group.pk])
        self.assertEqual(self.client.post(delete_url, {'post': 'yes'}).status_code, 403)
        with self.assertRaises(ProtectedError):
            ReservationGroup.all_objects.get(pk=self.group.pk).delete()

    def test_platform_can_filter_and_read_each_archived_model(self):
        ReservationGroup.objects.filter(pk=self.group.pk).update(line_group_qr='private/audit-qr.png')
        PayrollStatement.objects.filter(pk=self.payroll.pk).update(signature_file='private/audit-signature.png')
        VehicleTrip.objects.filter(pk=self.trip.pk).update(departure_photo='private/audit-departure.png',
                                                           return_photo='private/audit-return.png')
        file_names = {
            'booking.ReservationGroup': ['audit-qr.png'],
            'Coach.PayrollStatement': ['audit-signature.png'],
            'Coach.VehicleTrip': ['audit-departure.png', 'audit-return.png'],
            'Coach.VehicleExpense': ['test.png'],
        }
        self.apply()
        batch = TenantOrderArchiveBatch.objects.get()
        self.client.force_login(self.actor)
        for scope in SCOPES:
            meta = scope.model._meta
            admin_name = f'admin:{meta.app_label}_{meta.model_name}'
            row_id = batch.targets[scope.label][0]
            listing = reverse(f'{admin_name}_changelist')
            detail = reverse(f'{admin_name}_change', args=[row_id])
            delete = reverse(f'{admin_name}_delete', args=[row_id])
            with self.subTest(model=scope.label):
                self.assertNotContains(self.client.get(listing), detail)
                self.assertContains(self.client.get(listing, {'archive': 'deleted'}), detail)
                page = self.client.get(detail)
                self.assertEqual(page.status_code, 200)
                for name in file_names.get(scope.label, []):
                    self.assertContains(page, f'<div class="readonly">{name}</div>', html=True)
                self.assertEqual(self.client.post(detail, {}).status_code, 403)
                self.assertEqual(self.client.post(delete, {'post': 'yes'}).status_code, 403)

    def test_console_detail_actions_reject_archived_order_and_related_records(self):
        api = APIClient()
        api.force_authenticate(self.actor)
        prefix = '/api/admin/archive-fixture/'
        order = f'orders/{self.group.pk}/'
        cancellation = CancellationRequest.objects.get(group=self.group)
        readable = (
            order, order + 'refund-preview/', order + 'amendment-options/', order + 'amendment-balances/',
            f'cancellations/{cancellation.pk}/', f'notification-deliveries/{self.delivery.pk}/',
            f'insurance-records/{self.member.pk}/', f'evaluations/{self.evaluation.pk}/',
            f'evaluations/{self.evaluation.pk}/learner-profile/', f'payroll-statements/{self.payroll.pk}/',
            f'staff-incentive-statements/{self.incentive.pk}/',
        )
        for route in readable:
            with self.subTest(live=route):
                self.assertEqual(api.get(prefix + route).status_code, 200)

        self.apply()
        archived_actions = (
            ('patch', order), ('delete', order), ('get', order + 'card-payment/'),
            ('get', order + 'payment-link/'), ('post', order + 'complete-course/'),
            ('post', order + 'cancel/'), ('post', order + 'class-group-link/'),
            ('delete', order + 'class-group-qr/'), ('post', order + 'amendment-quote/'),
            ('post', order + 'amendment-balances/'),
            ('post', f'payroll-statements/{self.payroll.pk}/document/'),
            ('delete', f'staff-incentive-statements/{self.incentive.pk}/'),
        )
        for method, route in [*(('get', route) for route in readable), *archived_actions]:
            with self.subTest(archived=route, method=method):
                self.assertEqual(getattr(api, method)(prefix + route).status_code, 404)
        amendment = api.post(prefix + order + 'amendment-confirm/', {
            'quote_token': 'old-quote', 'request_key': str(uuid4()), 'reason': 'Fixture', 'confirmed': True,
            'changes': [{'reservation_id': self.reservation.pk, 'courses': [{
                'template_id': self.customer_class.template_id, 'date': str(self.day),
                'start_time': '09:00', 'end_time': '11:00',
            }]}],
        }, format='json')
        self.assertEqual(amendment.status_code, 404, amendment.data)

    def test_member_and_guest_bookmarks_stop_working_after_archive(self):
        self.customer_class.status = 'ready'
        self.customer_class.save(update_fields=['status'])
        member = APIClient()
        member.force_authenticate(self.owner)
        prefix = '/booking/archive-fixture/'
        member_payment = {'reservation_group': self.group.pk}
        self.assertEqual(member.get(prefix + 'api/payment-info/', member_payment).status_code, 200)
        member_routes = (
            f'api/member-amendments/{self.group.pk}/',
            f'api/member-cancellations/{self.group.pk}/',
        )
        for route in member_routes:
            with self.subTest(live=route):
                self.assertEqual(member.get(prefix + route).status_code, 200)

        guest = APIClient()
        guest_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        Reservation.objects.create(group=guest_group, status='auto_assigned', course_fee=600)
        Payment.objects.create(reservation_group=guest_group, status='unpaid')
        guest_payment = {'reservation_group': guest_group.pk, 'access_token': payment_access_token(guest_group)}
        for route in ('api/payment-info/', 'payment/'):
            self.assertEqual(guest.get(prefix + route, guest_payment).status_code, 200)

        self.apply()
        for api, params in ((member, member_payment), (guest, guest_payment)):
            for route in ('api/payment-info/', 'payment/'):
                with self.subTest(archived=route, guest=api is guest):
                    self.assertEqual(api.get(prefix + route, params).status_code, 404)
            result = api.post(prefix + 'api/process-payment/', {
                'reservation_group_id': params['reservation_group'], 'payment_type': 'bank_transfer',
                'sender_account': '12345', 'access_token': params.get('access_token', ''),
            }, format='json')
            self.assertEqual(result.status_code, 404)
        for route in member_routes:
            self.assertEqual(member.get(prefix + route).status_code, 404)
            self.assertEqual(member.post(prefix + route, {}, format='json').status_code, 404)

    def test_coach_evaluation_payroll_and_albums_hide_archived_orders(self):
        api = APIClient()
        api.force_authenticate(self.coach_user)
        prefix = '/api/admin/archive-fixture/coach/'
        evaluation = f'{prefix}evaluations/{self.evaluation.pk}/'
        payroll = f'{prefix}payroll/{self.payroll.pk}/'
        album = f'{prefix}course-albums/{self.booking.pk}/'
        self.assertEqual(api.get(evaluation).status_code, 200)
        self.assertEqual(api.get(payroll).status_code, 200)
        self.assertEqual(api.get(album).data['data']['assets'][0]['id'], self.album.pk)

        self.apply()
        self.assertEqual(api.get(evaluation).status_code, 404)
        self.assertEqual(api.get(payroll).status_code, 404)
        self.assertEqual(api.post(payroll + 'confirm/', {}, format='json').status_code, 404)
        self.assertEqual(api.get(album).status_code, 404)
        with patch('API.payroll_documents.signature_response', return_value=HttpResponse('fixture')):
            self.assertEqual(api.get(payroll + 'signature-file/').status_code, 404)
            api.force_authenticate(self.owner)
            self.assertEqual(api.get(payroll + 'signature-file/').status_code, 403)
        albums = api.get('/booking/archive-fixture/api/course-albums/')
        self.assertEqual(albums.data['albums'], [])

    def test_legacy_member_detail_route_keeps_archived_rows_unchanged(self):
        live_group = ReservationGroup.objects.create(client=self.other, user=self.owner)
        live_reservation = Reservation.objects.create(group=live_group)
        self.client.force_login(self.owner)
        path = '/booking/api/member_detail/'
        payload = {'user_id': self.owner.pk, 'members_data': [{'age_range': '19-24y'}]}
        live = self.client.post(path, {**payload, 'reservation_pk': live_reservation.pk},
                                content_type='application/json')
        self.assertEqual(live.status_code, 200)
        self.apply()
        archived = self.client.post(path, {**payload, 'reservation_pk': self.reservation.pk},
                                    content_type='application/json')
        self.assertEqual(archived.status_code, 404)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'completed')
        self.assertEqual(self.reservation.course_fee, 900)
        self.assertEqual(MemberDetail.all_objects.filter(reservation=self.reservation).count(), 2)

    def test_order_list_export_and_vehicle_desk_show_only_active_records(self):
        self.group.order_number = 'QA-ARCHIVED-ORDER'
        self.group.save(update_fields=['order_number'])
        self.apply()
        live = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner,
                                               order_number='QA-LIVE-ORDER')
        reservation = Reservation.objects.create(group=live, course_fee=300, status='completed')
        Booking.objects.create(reservation=reservation, date=self.day, start_time=time(10), end_time=time(11))
        Payment.objects.create(reservation_group=live, status='paid')
        trip = VehicleTrip.objects.create(campus=self.campus, driver=self.coach, purpose='lesson',
                                          starts_at=self.trip.starts_at, ends_at=self.trip.ends_at)
        api = APIClient()
        api.force_authenticate(self.staff)
        prefix = '/api/admin/archive-fixture/'
        orders = api.get(prefix + 'orders/').data['data']
        self.assertEqual(orders['total'], 1)
        self.assertContains(api.get(prefix + 'orders/'), live.order_number)
        self.assertNotContains(api.get(prefix + 'orders/'), self.group.order_number)
        api.force_authenticate(self.actor)
        export = api.get(prefix + 'orders/export/', {'date_basis': 'lesson', 'start': self.day, 'end': self.day})
        self.assertContains(export, live.order_number)
        self.assertNotContains(export, self.group.order_number)
        self.assertEqual([row['id'] for row in api.get(prefix + 'vehicles/').data['data']['trips']], [trip.pk])
        result = api.post(prefix + 'vehicles/', {'action': 'approve', 'trip': self.trip.pk}, format='json')
        self.assertEqual(result.status_code, 404, result.data)

    def test_financial_statements_hide_detail_and_signed_snapshot_keep_original_totals(self):
        self.payroll.document_snapshot = {'lines': [{'description': 'archive-fixture-secret'}]}
        self.payroll.signature_file = 'private/fixture-signature.png'
        self.payroll.signed_at = timezone.now()
        self.payroll.total_amount = 900
        self.payroll.save()
        self.incentive.total_amount = 90
        self.incentive.save()
        ReservationGroup.all_objects.filter(pk=self.group.pk).update(is_deleted=True)
        api = APIClient()
        api.force_authenticate(self.actor)
        prefix = '/api/admin/archive-fixture/'
        payroll_path = f'{prefix}payroll-statements/{self.payroll.pk}/'
        payroll = api.get(payroll_path).data
        self.assertEqual(payroll['total_amount'], 900)
        self.assertEqual(payroll['lines'], [])
        self.assertEqual(payroll['document_snapshot']['lines'], [])
        self.assertEqual(payroll['signature_file_url'], '')
        self.assertTrue(payroll['includes_archived_lines'])
        self.assertEqual(api.get(payroll_path + 'signature-file/').status_code, 404)
        incentive = api.get(f'{prefix}staff-incentive-statements/{self.incentive.pk}/').data
        self.assertEqual(incentive['total_amount'], 90)
        self.assertEqual(incentive['lines'], [])
        self.assertTrue(incentive['includes_archived_lines'])
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.document_snapshot['lines'][0]['description'], 'archive-fixture-secret')

    def test_primary_console_queries_exclude_archived_ancestors_and_children(self):
        api = APIClient()
        api.force_authenticate(self.actor)
        prefix = '/api/admin/archive-fixture/'
        date_range = {'start': self.day, 'end': self.day}
        bookings = prefix + 'bookings/'
        order = prefix + f'orders/{self.group.pk}/'
        routes = [bookings + f'{self.booking.pk}/', prefix + f'evaluations/{self.evaluation.pk}/',
                  prefix + f'insurance-records/{self.member.pk}/']
        for route in routes:
            self.assertEqual(api.get(route).status_code, 200, route)
        self.assertIn(self.booking.pk, [row['id'] for row in api.get(bookings, date_range).data['data']['list']])

        Booking.all_objects.filter(pk=self.booking.pk).update(is_deleted=True)
        self.assertEqual(api.get(routes[0]).status_code, 404)
        self.assertNotIn(self.booking.pk, [row['id'] for row in api.get(bookings, date_range).data['data']['list']])
        self.assertEqual(api.get(order).status_code, 200)
        Booking.all_objects.filter(pk=self.booking.pk).update(is_deleted=False)

        # Archive only the parent. Descendants keep their own flags and must
        # still disappear from viewsets whose root models are different.
        ReservationGroup.all_objects.filter(pk=self.group.pk).update(is_deleted=True)
        for route in [order, *routes]:
            self.assertEqual(api.get(route).status_code, 404, route)
        self.assertNotIn(self.booking.pk, [row['id'] for row in api.get(bookings, date_range).data['data']['list']])

    def test_payroll_settlement_snapshot_hides_archived_vehicle_references_only(self):
        self.payroll.document_snapshot = {'lines': [{'description': 'fixture-original'}]}
        active_trip = VehicleTrip.objects.create(
            campus=self.campus, driver=self.coach, purpose='lesson',
            starts_at=self.trip.starts_at, ends_at=self.trip.ends_at,
        )
        original = {'vehicle_deductions': [
            {'trip_id': self.trip.pk, 'amount': 20},
            {'trip_id': active_trip.pk, 'amount': 30},
        ], 'vehicle_deduction_amount': 50, 'net_after_vehicle': 850, 'note': 'fixture-archived-vehicle'}
        self.payroll.settlement_snapshot = original
        self.payroll.save(update_fields=['settlement_snapshot', 'document_snapshot'])
        api = APIClient()
        api.force_authenticate(self.actor)
        route = f'/api/admin/archive-fixture/payroll-statements/{self.payroll.pk}/'
        self.assertEqual(api.get(route).data['settlement_snapshot'], original)
        VehicleTrip.all_objects.filter(pk=self.trip.pk).update(is_deleted=True)
        data = api.get(route).data
        self.assertTrue(data['includes_archived_lines'])
        self.assertEqual(data['document_snapshot']['lines'], [])
        self.assertEqual(data['settlement_snapshot'], {
            **original, 'vehicle_deductions': [original['vehicle_deductions'][1]], 'note': '',
        })
        self.payroll.refresh_from_db()
        self.assertEqual(self.payroll.settlement_snapshot, original)

    def test_customer_directory_hides_archive_only_accounts_until_a_live_order_exists(self):
        from Client.memberships import member_profile
        member_profile(self.owner, self.tenant)
        never_ordered = User.objects.create_user('fixture-never-ordered')
        member_profile(never_ordered, self.tenant)
        api = APIClient()
        api.force_authenticate(self.actor)
        url = '/api/admin/archive-fixture/customers/'
        initial = api.get(url)
        self.assertContains(initial, self.owner.username)
        self.assertContains(initial, never_ordered.username)
        ReservationGroup.all_objects.filter(pk=self.group.pk).update(is_deleted=True)
        archived = api.get(url)
        self.assertNotContains(archived, self.owner.username)
        self.assertContains(archived, never_ordered.username)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.is_active)
        ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner)
        self.assertContains(api.get(url), self.owner.username)

    def test_jobs_skip_archived_deliveries_evaluations_and_payroll(self):
        from booking.email_dispatch import NOT_BEFORE_ENV
        from booking.management.commands.process_snowland_jobs import Command as JobsCommand
        from booking.operations import payment_confirmation_timestamp

        overdue = timezone.now() - timedelta(days=2)
        PayrollStatement.objects.filter(pk=self.payroll.pk).update(
            status='review', review_token=uuid4(), confirmation_deadline=overdue.date(), published_at=overdue,
        )
        manual_template = NotificationTemplate.objects.create(
            client=self.tenant, name='Manual fixture', event='manual', channel='in_app', manual_key=uuid4(),
        )
        NotificationDelivery.objects.filter(pk=self.manual.pk).update(
            template=manual_template, status='sent', sent_at=overdue,
        )
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=1) as send:
            self.apply()
            group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.owner)
            reservation = Reservation.objects.create(group=group, status='completed')
            booking = Booking.objects.create(reservation=reservation, date=self.day, start_time=time(9), end_time=time(11))
            member = MemberDetail.objects.create(reservation=reservation, user=self.owner)
            template = NotificationTemplate.objects.create(client=self.tenant, name='Live fixture',
                                                          channel='email', event='payment_confirmed')
            Payment.objects.create(reservation_group=group, user=self.owner, status='paid')
            live = NotificationDelivery.objects.create(
                template=template, group=group, recipient='archive-fixture@example.test', scheduled_at=overdue,
                payload={'payment_confirmed_at_us': payment_confirmation_timestamp(overdue)},
            )
            with patch.dict('os.environ', {NOT_BEFORE_ENV: (overdue - timedelta(days=1)).isoformat()}):
                self.assertEqual(JobsCommand()._deliver_due(self.delivery.pk, timezone.now(), dry_run=False), (0, 0))
                output = StringIO()
                call_command('process_snowland_jobs', stdout=output)
        self.assertIn('evaluations=1', output.getvalue())
        send.assert_called_once()
        self.assertTrue(CourseEvaluation.objects.filter(booking=booking, member=member).exists())
        self.assertEqual(CourseEvaluation.all_objects.filter(booking=self.booking).count(), 1)
        live.refresh_from_db()
        self.delivery.refresh_from_db()
        self.manual.refresh_from_db()
        self.payroll.refresh_from_db()
        self.assertEqual((live.status, self.delivery.status, self.payroll.status), ('sent', 'scheduled', 'review'))
        self.assertEqual((self.manual.status, self.manual.sent_at), ('sent', overdue))

    def test_active_relation_rollups_exclude_flagged_children_and_ancestors(self):
        self.assertEqual(self.customer_class.registered_students, 3)
        self.assertEqual(charge_balance(self.charge), 90)
        self.deduction.is_deleted = True
        self.deduction.save(update_fields=['is_deleted'])
        self.assertEqual(charge_balance(self.charge), 100)
        Payment.objects.create(reservation_group=self.group, status='refunded', is_deleted=True)
        api = APIClient()
        api.force_authenticate(self.actor)
        url = '/api/admin/archive-fixture/orders/'
        self.assertEqual(api.get(url, {'payment_status': 'refunded'}).data['data']['total'], 0)
        self.assertEqual(api.get(url, {'payment_status': 'paid'}).data['data']['total'], 1)
        self.group.is_deleted = True
        self.group.save(update_fields=['is_deleted'])
        self.assertEqual(self.customer_class.registered_students, 0)
        self.assert_live(self.booking, False)
        self.assert_live(self.invitation, False)
        self.assert_live(self.delivery, False)
        self.assert_live(self.manual, True)

    def test_refund_and_schedule_use_active_courses_and_sessions(self):
        date_of_lesson = timezone.localdate() + timedelta(days=21)
        self.booking.date = date_of_lesson
        self.booking.save(update_fields=['date'])
        self.reservation.status = 'manually_assigned'
        self.reservation.save(update_fields=['status'])
        Booking.objects.create(reservation=self.reservation, date=date_of_lesson - timedelta(days=10),
                               start_time=time(8), end_time=time(9), is_deleted=True)
        Reservation.objects.create(group=self.group, course_fee=1200, is_deleted=True)
        refund = calculate_refund(self.group)
        self.assertEqual(refund['original_amount'], 900)
        self.assertEqual(refund['days_before'], 21)
        self.assertEqual(get_booked_slots(self.coach), [{'date': date_of_lesson, 'start_time': '09:00', 'end_time': '11:00'}])

    def test_balance_events_and_member_unread_count_follow_archive_visibility(self):
        revision = OrderRevision.objects.create(group=self.group, version=2)
        OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid4(),
            previous_total=900, new_total=1200, difference_amount=300, balance_amount=300, is_deleted=True)
        OrderAmendmentEvent.objects.create(amendment=self.amendment, request_key=uuid4(), is_deleted=True)
        balances = group_balances(self.group, staff=True)
        self.assertEqual(len(balances), 1)
        self.assertEqual(len(balances[0]['events']), 1)
        NotificationTemplate.objects.filter(pk=self.notification_template.pk).update(event='manual', manual_key=uuid4())
        NotificationDelivery.objects.update(status='sent', sent_at=timezone.now())
        unread = member_notification_queryset(self.tenant, self.owner)
        self.assertEqual(notification_unread_count(unread), 2)
        ReservationGroup.all_objects.filter(pk=self.group.pk).update(is_deleted=True)
        self.assertEqual(notification_unread_count(unread), 1)

    def test_discount_uses_distinct_checkouts_and_rebuilds_on_apply_and_restore(self):
        rule = DiscountCode.objects.create(client=self.tenant, code='ARCHIVE', used_count=2)
        later = Reservation.objects.create(group=self.group)
        Reservation.objects.create(group=self.group, discount_amount=10, discount_code='ARCHIVE')
        with transaction.atomic():
            rebuild_discount_usage(self.tenant)
            record_checkout_discount_usage(self.tenant, {self.reservation.pk: {rule.pk}, later.pk: {rule.pk}})
        rule.refresh_from_db()
        self.assertEqual(rule.used_count, 3)
        self.apply()
        rule.refresh_from_db()
        self.assertEqual(rule.used_count, 0)
        self.command('--restore', '--batch', str(TenantOrderArchiveBatch.objects.get().pk))
        rule.refresh_from_db()
        self.assertEqual(rule.used_count, 3)

    def test_discount_history_retains_rule_identity_after_rule_removal(self):
        rule = DiscountCode.objects.create(client=self.tenant, code='RETIRED')
        rule_id = rule.pk
        record_checkout_discount_usage(self.tenant, {self.reservation.pk: {rule_id}})
        rule.delete()
        self.assertTrue(OrderDiscountUsage.objects.filter(reservation=self.reservation, rule_id=rule_id).exists())

    def test_private_media_album_and_qr_links_hide_archived_orders(self):
        self.group.line_group_qr = 'archive-qr.png'
        self.group.save(update_fields=['line_group_qr'])
        self.client.force_login(self.owner)
        for name, kwargs, handler in (
            ('api_class_group_qr_client', {'group_id': self.group.pk}, 'booking.class_group_qr.private_file_response'),
            ('api_course_media_file_client', {'media_id': self.media.pk}, 'booking.api_views.private_file_response'),
            ('api_course_album_file_client', {'asset_id': self.album.pk}, 'booking.learning_views.private_file_response'),
        ):
            route = reverse(f'booking:{name}', kwargs={'client_code': self.tenant.internal_code, **kwargs})
            with self.subTest(name=name), patch(handler, return_value=HttpResponse('fixture')) as response:
                self.assertContains(self.client.get(route), 'fixture')
                response.assert_called_once()
        self.apply()
        for user in (self.owner, self.coach_user, self.actor):
            self.client.force_login(user)
            for route in (
                reverse('booking:api_class_group_qr_client', args=[self.tenant.internal_code, self.group.pk]),
                reverse('booking:api_course_media_file_client', args=[self.tenant.internal_code, self.media.pk]),
                reverse('booking:api_course_album_file_client', args=[self.tenant.internal_code, self.album.pk]),
                f'/api/admin/{self.tenant.internal_code}/course-albums/{self.booking.pk}/',
            ):
                if user == self.owner and '/course-albums/' in route and route.startswith('/api/admin/'):
                    continue
                if user == self.coach_user and route.startswith('/api/admin/'):
                    continue
                with self.subTest(user=user.pk, route=route):
                    self.assertEqual(self.client.get(route).status_code, 404)

    def test_late_callback_and_expiry_never_mutate_archived_order(self):
        self.payment.status = 'unpaid'
        self.payment.expires_at = timezone.now() - timedelta(days=1)
        self.payment.save(update_fields=['status', 'expires_at'])
        self.apply()
        request = RequestFactory().post('/callback/?client_code=archive-fixture', {
            'MerchantID': 'fixture-merchant', 'TradeInfo': 'fixture-body', 'TradeSha': 'A' * 64,
        })
        payload = {'Status': 'SUCCESS', 'Result': {'MerchantOrderNo': str(self.group.pk), 'Amt': '900'}}
        with patch('booking.call_back.gateway_settings', return_value={
            'MerchantID': 'fixture-merchant', 'HashKey': 'fixture-key', 'HashIV': 'fixture-iv',
        }), patch('booking.call_back.sha256_hash', return_value='A' * 64), patch(
            'booking.call_back.aes256_cbc_decrypt', return_value=json.dumps(payload),
        ):
            self.assertEqual(call_back(request, 'NewebPay').status_code, 409)
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (0, 0))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.payment.DataJSON, {})
