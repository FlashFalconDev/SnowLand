import csv
import io
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import IntegrityError, connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations
from Client.memberships import member_profile
from Client.models import Client
from Coach.models import Coach, CoachPayRule, PayrollStatement
from Coach.payroll import add_payroll_adjustment, calculate_payroll_statement
from Coach.payroll_review import publish_statement
from Control.models import TenantStaffMembership
from Resorts.models import Campus
from booking.api_views import CreateReservationAPI
from booking.loyalty import DEFAULT_RULES, checkout_rewards, start_order_loyalty
from booking.models import Booking, MemberLoyaltyPolicy, Payment, Reservation, ReservationGroup, StaffBookingLink


class ReferralFeeTests(TestCase):
    report_url = '/api/admin/snowland/orders/referral-fees/'

    def setUp(self):
        tests_operations.OperationsTests.setUp(self)
        self.rule = CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', hourly_rate=1000, referral_percent=10)
        self.finance, self.actor = self.staff('finance', ['order_view', 'referral_fees'])
        self.other_campus = Campus.objects.create(client=self.client_tenant, name='其他校區', code='other')
        self.order_url = f'/api/admin/snowland/orders/{self.group.pk}/'
        self.referral_url = self.order_url + 'referral/'

    def staff(self, username, permissions, *, role='hq_admin', superuser=False):
        user = User.objects.create_user(username, is_superuser=superuser)
        membership = TenantStaffMembership.objects.create(
            client=self.client_tenant, user=user, role=role, is_manager=True,
            admin_permissions=permissions, all_campuses=False,
        )
        membership.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(user)
        return api, user

    def rows(self, **filters):
        response = self.finance.get(self.report_url, filters)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['list']

    def set_referrer(self, user_id, reason='補登核對紀錄', *, api=None, url=None):
        return (api or self.finance).put(url or self.referral_url, {'referral_user_id': user_id, 'reason': reason}, format='json')

    def audit(self):
        return LogEntry.objects.filter(user=self.actor, object_id=str(self.group.pk)).order_by('pk')

    def calculate(self, *, start=None, end=None, coach=None):
        return calculate_payroll_statement(
            coach=coach or self.coach, campus=self.campus,
            period_start=start or self.booking_1.date, period_end=end or self.booking_2.date,
        )

    def test_staff_link_order_waits_for_completion_then_uses_payroll_amount(self):
        self.group.referral_user = None
        self.group.save(update_fields=['referral_user'])
        link = StaffBookingLink.objects.create(
            client=self.client_tenant, campus=self.campus, created_by=self.coach_user,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        group = CreateReservationAPI()._create_order_group(
            self.user, {'resort': self.resort.name}, self.client_tenant,
            {'name': '合成訂單', 'staff_link_token': str(link.token)},
        )
        self.reservation.group = group
        self.reservation.status = 'manually_assigned'
        self.reservation.save()
        self.assertEqual(group.referral_user_id, self.coach_user.pk)
        pending, = self.rows()
        self.assertEqual((pending['referrer'], pending['last_date'], pending['status']),
                         (self.coach.name, self.booking_2.date, 'awaiting_completion'))
        self.assertIsNone(pending['calculated_amount'])
        self.assertIsNone(pending['saved_amount'])
        self.reservation.status = 'completed'
        self.reservation.save()
        row, = self.rows(campus=self.campus.pk, referrer=self.coach_user.pk,
                         start=self.booking_2.date, end=self.booking_2.date, status='unsettled')
        self.assertEqual((row['order_id'], row['base'], Decimal(row['percent']), row['calculated_amount']),
                         (group.pk, 9000, Decimal('10'), 900))
        self.assertEqual(len(row['details']), 1)
        self.assertEqual(self.rows(end=self.booking_1.date), [])
        self.assertEqual(self.calculate().referral_commission, 900)
        draft, = self.rows(status='draft')
        self.assertEqual(draft['saved_amount'], 900)
        self.assertIsNone(draft['calculated_amount'])

    def test_only_explicit_headquarters_authorized_and_campus_scoped(self):
        no_grant, _ = self.staff('hq-no-grant', ['order_view', 'order_edit', 'payroll_statements'])
        campus_manager, _ = self.staff('campus-manager', ['order_view', 'referral_fees'], role='campus_manager')
        platform, _ = self.staff('platform-without-finance', None, superuser=True)
        for api in [no_grant, campus_manager, platform]:
            with self.subTest(api=api):
                self.assertEqual(self.set_referrer(None, api=api).status_code, 403)
                self.assertEqual(api.get(self.report_url).status_code, 403)
                self.assertEqual(api.get(self.report_url, {'export': 'csv'}).status_code, 403)
                self.assertEqual(api.get(self.referral_url).status_code, 403)
        self.assertNotIn('referral', no_grant.get(self.order_url).data['data'])
        group = ReservationGroup.objects.create(client=self.client_tenant, campus=self.other_campus, referral_user=self.coach_user)
        Reservation.objects.create(group=group, status='completed')
        self.assertEqual(self.set_referrer(None, url=f'/api/admin/snowland/orders/{group.pk}/referral/').status_code, 404)
        self.assertEqual(self.rows(campus=self.other_campus.pk), [])
        self.assertEqual(self.finance.get(self.report_url, HTTP_X_CAMPUS_ID=str(self.other_campus.pk)).status_code, 403)
        self.assertFalse(self.audit().exists())

    def test_manual_set_clear_and_retry_audit_only_real_changes(self):
        self.group.referral_user = None
        self.group.save(update_fields=['referral_user'])
        self.assertEqual(self.rows(), [])
        for payload in ({'referral_user_id': self.coach_user.pk}, {'referral_user_id': self.coach_user.pk, 'reason': '  '}):
            self.assertEqual(self.finance.put(self.referral_url, payload, format='json').status_code, 400)
        response = self.set_referrer(self.coach_user.pk, '  已核對轉介  ')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.set_referrer(self.coach_user.pk).status_code, 200)
        self.assertEqual(self.finance.get(self.order_url).data['data']['referral']['referral_user_id'], self.coach_user.pk)
        self.assertEqual(self.set_referrer(None, '撤銷誤登').status_code, 200)
        self.assertEqual([json.loads(log.change_message) for log in self.audit()], [
            {'field': 'referral_user', 'old': None, 'new': self.coach_user.pk, 'reason': '已核對轉介'},
            {'field': 'referral_user', 'old': self.coach_user.pk, 'new': None, 'reason': '撤銷誤登'},
        ])

    def test_eligible_candidates_and_ineligible_staff_link_are_handled_separately(self):
        inactive = User.objects.create_user('inactive', is_active=False)
        no_rules = User.objects.create_user('no-pay-rules')
        outside = User.objects.create_user('outside')
        tenant = Client.objects.create(name='其他租戶', internal_code='outside')
        Coach.objects.create(client=self.client_tenant, user=no_rules)
        for client, user in [(self.client_tenant, inactive), (tenant, outside)]:
            coach = Coach.objects.create(client=client, user=user)
            CoachPayRule.objects.create(coach=coach, discipline='snowboard')
        response = self.finance.get(self.referral_url)
        self.assertEqual(response.data['data']['candidates'], [{'id': self.coach_user.pk, 'name': self.coach.name}])
        for user in (inactive, no_rules, outside, self.user):
            self.assertEqual(self.set_referrer(user.pk).status_code, 400)
        link = StaffBookingLink.objects.create(client=self.client_tenant, campus=self.campus, created_by=no_rules,
                                               expires_at=timezone.now() + timedelta(hours=1))
        group = CreateReservationAPI()._create_order_group(
            self.user, {'resort': self.resort.name}, self.client_tenant,
            {'name': '合成舊連結訂單', 'staff_link_token': str(link.token)},
        )
        self.reservation.group = group
        self.reservation.save(update_fields=['group'])
        row, = self.rows()
        self.assertEqual(group.referral_user_id, no_rules.pk)
        self.assertEqual(row['status'], 'needs_review')
        self.assertIsNone(row['calculated_amount'])

    def test_reassign_recalculates_both_drafts_and_preserves_adjustments(self):
        receiver = Coach.objects.create(client=self.client_tenant, user=User.objects.create_user('new-referrer'), name='教練 B')
        CoachPayRule.objects.create(coach=receiver, discipline='snowboard', referral_percent=20)
        original = self.calculate()
        replacement = self.calculate(coach=receiver)
        add_payroll_adjustment(statement=original, description='既有調整', amount=100)
        PayrollStatement.objects.filter(pk__in=[original.pk, replacement.pk]).update(settlement_snapshot={'base_amount': 0})
        result = self.set_referrer(receiver.user_id)
        self.assertEqual(result.status_code, 200, result.data)
        original.refresh_from_db()
        replacement.refresh_from_db()
        self.assertEqual((original.referral_commission, replacement.referral_commission), (0, 1800))
        self.assertEqual(original.adjustment, 100)
        self.assertEqual((original.settlement_snapshot, replacement.settlement_snapshot), ({}, {}))
        self.assertEqual(len(self.rows()), 1)

    def test_sent_statements_reject_changes_from_and_to_affected_recipient(self):
        statement = self.calculate()
        for status in ('review', 'confirmed', 'paid'):
            with self.subTest(status=status):
                PayrollStatement.objects.filter(pk=statement.pk).update(status=status)
                self.assertEqual(self.set_referrer(None).status_code, 409)
        self.group.referral_user = None
        self.group.save(update_fields=['referral_user'])
        statement.lines.all().delete()
        self.assertEqual(self.set_referrer(self.coach_user.pk).status_code, 409)
        self.group.refresh_from_db()
        self.assertIsNone(self.group.referral_user_id)
        self.assertFalse(self.audit().exists())

    def test_audit_failure_rolls_back_attribution_and_draft_recalculation(self):
        self.group.referral_user = None
        self.group.save(update_fields=['referral_user'])
        statement = self.calculate()
        old_lines = list(statement.lines.values_list('id', flat=True))
        with patch('API.referral_fees.LogEntry.objects.create', side_effect=IntegrityError):
            with self.assertRaises(IntegrityError):
                self.set_referrer(self.coach_user.pk)
        self.group.refresh_from_db()
        self.assertIsNone(self.group.referral_user_id)
        self.assertEqual(list(statement.lines.values_list('id', flat=True)), old_lines)

    def test_member_rewards_and_test_cancelled_or_archived_orders_are_excluded(self):
        rules = {**DEFAULT_RULES, 'enabled': True}
        MemberLoyaltyPolicy.objects.create(client=self.client_tenant, revision=1, rules=rules)
        referral = member_profile(self.coach_user, self.client_tenant)
        first_time_buyer = User.objects.create_user('first-time-buyer')
        group = CreateReservationAPI()._create_order_group(
            first_time_buyer, {'resort': self.resort.name}, self.client_tenant, {'name': '會員紅利單', 'referral_source': '朋友介紹'},
        )
        revision, rules, allocations, _ = checkout_rewards(
            self.client_tenant, first_time_buyer, {'item_subtotals': [1000], 'item_discount_amounts': [0]}, 0, referral.referral_code,
        )
        self.assertEqual(start_order_loyalty(group, revision, rules, **allocations[0]).referrer.user_id, self.coach_user.pk)
        group.refresh_from_db()
        self.assertIsNone(group.referral_user_id)
        Reservation.objects.create(group=group, status='completed')
        for flags, status in [({'is_test': True}, 'completed'), ({'is_deleted': True}, 'completed'), ({}, 'cancelled'), ({}, 'deleted')]:
            excluded = ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus,
                                                        referral_user=self.coach_user, **flags)
            Reservation.objects.create(group=excluded, status=status)
        self.assertEqual([row['order_id'] for row in self.rows()], [self.group.pk])

    def test_payroll_calculates_each_referral_order_once(self):
        additional = Reservation.objects.create(group=self.group, status='completed', course_fee=21)
        final_date = self.booking_2.date + timedelta(days=2)
        Booking.objects.create(reservation=additional, date=final_date, start_time='09:00',
                               end_time='11:00', course_name='雙板')
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', referral_percent=Decimal('50.00'))

        if connection.vendor == 'mysql':
            # Reproduce the affected plan independently of preceding tests and table statistics.
            with connection.cursor() as cursor:
                cursor.execute('SELECT @@SESSION.optimizer_switch')
                previous_switch = cursor.fetchone()[0]
                cursor.execute("SET SESSION optimizer_switch = 'firstmatch=off,loosescan=off,materialization=off'")
                try:
                    statement = self.calculate(end=final_date)
                finally:
                    cursor.execute('SET SESSION optimizer_switch = %s', [previous_switch])
        else:
            statement = self.calculate(end=final_date)

        self.assertEqual(statement.referral_commission, 911)
        amounts = statement.lines.filter(line_type='referral').values_list('total_amount', flat=True)
        self.assertCountEqual(amounts, [900, 11])

    def test_snapshot_and_csv_show_mixed_rates_and_flag_refund_without_reclaim(self):
        additional = Reservation.objects.create(group=self.group, status='completed', course_fee=21)
        final_date = self.booking_2.date + timedelta(days=2)
        final_booking = Booking.objects.create(reservation=additional, date=final_date, start_time='09:00',
                                               end_time='11:00', course_name='雙板')
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', referral_percent=Decimal('50.00'))
        row, = self.rows()
        self.assertEqual((row['base'], row['percent'], row['calculated_amount'], row['mixed_percent']), (9021, None, 911, True))
        self.assertEqual([line['amount'] for line in row['details']], [900, 11])
        statement = self.calculate(end=final_date)
        PayrollStatement.objects.filter(pk=statement.pk).update(status='paid')
        self.coach.name = '較新的姓名'
        self.coach.save(update_fields=['name'])
        self.rule.referral_percent = 90
        self.rule.save()
        self.reservation.course_fee = 35000
        self.reservation.save()
        final_booking.date = final_date + timedelta(days=20)
        final_booking.save()
        Payment.objects.create(reservation_group=self.group, status='refunded')
        row, = self.rows(status='paid', start=final_date, end=final_date)
        self.assertEqual((row['referrer'], row['saved_amount'], row['calculated_amount'], row['last_date']), ('教練 A', 911, None, final_date))
        self.assertIn('請財務核對介紹費更正', row['note'])
        result = self.finance.get(self.report_url, {'export': 'csv', 'status': 'paid'})
        self.assertEqual(result.status_code, 200)
        record, = csv.DictReader(io.StringIO(b''.join(result.streaming_content).decode('utf-8-sig')))
        self.assertEqual((record['訂單編號'], record['比例'], record['薪資單保存介紹費（台幣）']),
                         (row['order_number'], '依堂次', '911'))
        self.assertEqual(record['試算介紹費（台幣）'], '')
        self.assertIn('10.00%', record['課程明細'])
        self.assertIn('50.00%', record['課程明細'])
        later = self.calculate(start=final_booking.date, end=final_booking.date)
        self.assertEqual(later.referral_commission, 0)

    def test_legacy_import_awaits_split_review_and_cannot_publish_old_draft_line(self):
        existing = self.calculate()
        Payment.objects.create(reservation_group=self.group, status='paid', DataJSON={'import_source': 'legacy'})
        row, = self.rows(status='needs_review')
        self.assertIn('加購或指定費', row['note'])
        with self.assertRaisesMessage(ValueError, '待核對的舊匯入介紹費'):
            publish_statement(existing, self.booking_2.date + timedelta(days=2))
        self.assertEqual(self.calculate().referral_commission, 0)
        row, = self.rows(status='needs_review')
        self.assertIsNone(row['calculated_amount'])

    def test_same_tenant_cross_campus_referral_can_enter_order_campus_payroll(self):
        self.coach.campuses.set([self.other_campus])
        api, _ = self.staff('payroll', ['payroll_statements'])
        coaches = api.get('/api/admin/snowland/coach-pay-rules/coaches/', {'include_referrals': 1}).data['data']['list']
        self.assertEqual(coaches[0]['referral_campus_ids'], [self.campus.pk])
        result = api.post('/api/admin/snowland/payroll-statements/calculate/', {
            'coach': self.coach.pk, 'campus': self.campus.pk,
            'period_start': self.booking_1.date.isoformat(), 'period_end': self.booking_2.date.isoformat(),
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['data']['referral_commission'], 900)
