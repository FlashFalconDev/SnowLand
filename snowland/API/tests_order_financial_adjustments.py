from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendment_confirm as fixtures
from API.admin_permissions import DEFAULT_ALL_ADMIN_PERMISSIONS
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach, PayrollLine, PayrollStatement, StaffIncentiveRule
from Coach.staff_incentives import calculate_staff_incentive, confirm_staff_incentive, mark_staff_incentive_paid
from Control.models import TenantStaffMembership
from booking.amendment_workflow import available_refund
from booking.assessment import COACH_DRAFT_KEY
from booking.capacity import Slot, occupied_count
from booking.currency import settlement_summary
from booking.insurance_ledger_models import InsuranceLedgerEntry, InsurancePrepaidAccount
from booking.loyalty import DEFAULT_RULES, sync_order_loyalty
from booking.models import (Booking, CancellationRequest, CourseEvaluation, MemberDetail, MemberLoyaltyAccount,
                            OrderAmendment, OrderAmendmentEvent, OrderLoyalty, Payment, Reservation, SharedCourseClass)
from booking.operations import order_snapshot, record_order_revision, request_cancellation
from booking.scheduler import manual_assignment_occupancy


class OrderFinancialAdjustmentsTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentConfirmTests.setUp(self)
        self.order_url = self.url.removesuffix('amendment-quote/')
        self.cash_url = self.order_url + 'amendment-balances/'
        self.quote_url = self.order_url + 'partial-cancellation-quote/'
        self.confirm_url = self.order_url + 'partial-cancellation-confirm/'
        self.finance, self.finance_api = self.staff('qa-finance', ['order_payments', 'order_balance_waive'])
        self.freeze_receipt()

    def staff(self, name, permissions, role='hq_admin'):
        user = User.objects.create_user(name)
        TenantStaffMembership.objects.create(client=self.tenant, user=user, role=role, is_manager=True,
                                             all_campuses=True, admin_permissions=permissions)
        api = APIClient()
        api.force_authenticate(user)
        return user, api

    def freeze_receipt(self):
        self.payment.DataJSON = {'settlement': {**settlement_summary(self.group), 'confirmed_at': timezone.now().isoformat()}}
        self.payment.save(update_fields=['DataJSON'])

    def original_payment(self):
        return Payment.objects.filter(reservation_group=self.group).values().get()

    def add_group(self, *, status='created', day=None, fee=6000):
        row = Reservation.objects.create(group=self.group, course_template=self.template, course_type=self.template.course_type,
                                         resort=self.resort_a, number_of_people=1, course_fee=fee, status=status)
        Booking.objects.create(reservation=row, course_template=self.template, date=day or self.day + timedelta(days=1),
                               start_time=self.booking.start_time, end_time=self.booking.end_time)
        self.freeze_receipt()
        return row

    def pending_topup(self):
        before = order_snapshot(self.group)
        previous = settlement_summary(self.group)['base_amount']
        self.reservation.course_fee += 1200
        self.reservation.save()
        revision = record_order_revision(self.group, previous_total=previous)
        return OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid4(), previous_total=previous,
                                             new_total=previous + 1200, difference_amount=1200, balance_amount=1200,
                                             status='topup_due', before_snapshot=before)

    def waiver_payload(self, row, **overrides):
        return {'amendment_id': row.pk, 'action': 'waive_topup', 'expected_updated_at': row.updated_at.isoformat(),
                'request_key': str(uuid4()), 'note': 'QA 核准免補原因', **overrides}

    def preview(self, *, api=None, expected=200, **overrides):
        response = (api or self.api).post(self.quote_url, {'reservation_id': self.reservation.pk, **overrides}, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.data['data'] if expected == 200 else response.data

    def confirmation(self, quote, **overrides):
        return {'reservation_id': quote['reservation_id'], 'quote_token': quote['quote_token'],
                'refund_amount': quote['refund_amount'], 'request_key': str(uuid4()), 'reason': 'QA 取消及退費原因', **overrides}

    def confirm(self, payload, expected=201):
        response = self.api.post(self.confirm_url, payload, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.data.get('data', response.data)

    def reports(self, expected_amount, expected_orders):
        month = timezone.localdate().replace(day=1)
        response = self.api.get('/api/admin/snowland/dashboard/', {'date_basis': 'completed'})
        self.assertEqual(response.status_code, 200, response.data)
        stats = response.data['data']['stats']
        self.assertEqual((stats['revenue'], stats['completed_orders']), (expected_amount, expected_orders))
        StaffIncentiveRule.objects.get_or_create(user=self.finance, campus=self.campus_a,
                                                 defaults={'completed_order_percent': 10})
        statement = calculate_staff_incentive(user=self.finance, campus=self.campus_a, month=month)
        self.assertEqual((statement.revenue, statement.earned_amount), (expected_amount, expected_amount // 10))
        return statement

    def test_waiver_preserves_cash_and_audits_approval_with_updated_revenue(self):
        self.reservation.status = 'completed'
        self.reservation.save(update_fields=['status'])
        self.booking.date = timezone.localdate()
        self.booking.save(update_fields=['date'])
        account = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.manager)
        loyalty = OrderLoyalty.objects.create(group=self.group, account=account, policy_revision=1,
                                              rules={**DEFAULT_RULES, 'earn_on': 'paid', 'points_per_twd': '1'})
        sync_order_loyalty(self.group, confirmed_base=9500)
        row = self.pending_topup()
        self.reports(10700, 1)
        before = self.original_payment()
        payload = self.waiver_payload(row)
        result = self.finance_api.post(self.cash_url, payload, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        retry = self.finance_api.post(self.cash_url, payload, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertTrue(retry.data['duplicate'])
        self.assertEqual(self.original_payment(), before)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.payment_amount, self.reservation.discount_amount), (9500, 1700))
        amendment = self.group.amendments.latest('pk')
        self.assertEqual((amendment.status, amendment.balance_amount, amendment.settled_at), ('no_difference', 0, None))
        row.refresh_from_db()
        self.assertEqual((row.status, row.settled_at, row.settled_by_id), ('superseded', None, None))
        event = OrderAmendmentEvent.objects.get(amendment=row)
        self.assertEqual((event.action, event.actor, event.payload['note']), ('waive_topup', self.finance, payload['note']))
        self.assertNotIn('settlement', event.payload)
        history = self.api.get(self.order_url).data['data']['revisions'][0]
        details = history['adjustment_details']
        self.assertEqual([details[key] for key in ('previous_total', 'waived_amount', 'new_total', 'original_received', 'remaining_due')],
                         [10700, 1200, 9500, 9500, 0])
        self.assertEqual((history['reason'], details['approved_by'], details['approved_by_id']),
                         (payload['note'], self.finance.username, self.finance.pk))
        self.assertTrue(details['approved_at'])
        sync_order_loyalty(self.group)
        loyalty.refresh_from_db()
        self.assertEqual((loyalty.paid_base, loyalty.points_earned, available_refund(self.group, self.payment, 'TWD')), (9500, 9500, 9500))
        self.reports(9500, 1)

    def test_waiver_sends_only_when_opted_in_and_replay_cannot_change_selection(self):
        from booking.models import NotificationDelivery

        self.manager.email = 'qa-waiver-notice@example.test'
        self.manager.save(update_fields=['email'])
        for choice in (False, True):
            with self.subTest(notify_customer=choice):
                self.reservation.refresh_from_db()
                row = self.pending_topup()
                payload = self.waiver_payload(row, notify_customer=choice)
                with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
                    result = self.finance_api.post(self.cash_url, payload, format='json')
                    self.assertEqual(result.status_code, 200, result.data)
                    replay = self.finance_api.post(self.cash_url, {**payload, 'notify_customer': not choice}, format='json')
                    self.assertEqual(replay.status_code, 200, replay.data)
                    self.assertTrue(replay.data['duplicate'])
                    self.assertEqual(transport.call_count, int(choice))
                deliveries = NotificationDelivery.objects.filter(payload__amendment_id=row.pk)
                self.assertEqual(deliveries.filter(template__channel='email').count(), int(choice))
                self.assertTrue(deliveries.filter(template__channel='in_app', status='sent').exists())

    def test_waiver_requires_explicit_permission_and_eligible_balance(self):
        row = self.pending_topup()
        for name, grants, role in (
            ('default-hq', None, 'hq_admin'), ('all-pages', DEFAULT_ALL_ADMIN_PERMISSIONS, 'hq_admin'),
            ('only-finance', ['order_payments'], 'hq_admin'), ('only-waiver', ['order_balance_waive'], 'hq_admin'),
            ('campus-role', ['order_payments', 'order_balance_waive'], 'campus_principal'),
        ):
            with self.subTest(name=name):
                _, api = self.staff(name, grants, role)
                self.assertEqual(api.post(self.cash_url, self.waiver_payload(row), format='json').status_code, 403)
        self.assertEqual(self.finance_api.post(self.cash_url, self.waiver_payload(row, note=' '), format='json').status_code, 400)
        for status, wording in (('no_difference', '沒有可折讓'), ('topup_reported', '完成核對或退回')):
            row.status = status
            row.save(update_fields=['status'])
            response = self.finance_api.post(self.cash_url, self.waiver_payload(row), format='json')
            self.assertEqual(response.status_code, 409, response.data)
            self.assertIn(wording, str(response.data))
        self.payment.status = 'refunded'
        self.payment.save(update_fields=['status'])
        self.assertEqual(self.finance_api.post(self.cash_url, self.waiver_payload(row), format='json').status_code, 409)
        self.assertFalse(OrderAmendmentEvent.objects.exists())

    def test_waiver_rejects_active_refund_and_legacy_allocation_with_no_evidence(self):
        self.add_group()
        row = self.pending_topup()
        revision = record_order_revision(self.group)
        refund = OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid4(), previous_total=1000,
                                               new_total=900, difference_amount=-100, balance_amount=-100, status='refund_due')
        OrderAmendmentEvent.objects.create(amendment=refund, request_key=uuid4(), actor=self.finance, action='approve_refund',
                                           previous_status='refund_due', status='refund_due')
        result = self.finance_api.post(self.cash_url, self.waiver_payload(row), format='json')
        self.assertEqual(result.status_code, 409, result.data)
        self.assertIn('退款申請或核准', str(result.data))
        refund.status = 'superseded'
        refund.save(update_fields=['status'])
        row.before_snapshot = {}
        row.save(update_fields=['before_snapshot'])
        result = self.finance_api.post(self.cash_url, self.waiver_payload(row), format='json')
        self.assertEqual(result.status_code, 409, result.data)
        self.assertIn('人工核對逐組應收', str(result.data))

    def test_partial_cancellation_mail_only_when_customer_notice_is_checked(self):
        from unittest.mock import patch
        from booking.amendment_notifications import dispatch_pending_amendment_notices
        from booking.models import NotificationDelivery, NotificationTemplate
        self.manager.email = 'qa-partial-notice@example.test'
        self.manager.save(update_fields=['email'])
        self.add_group()
        template = NotificationTemplate.objects.create(
            client=self.tenant, event='pre_course', channel='email', name='課前提醒',
            subject='課前提醒', body='課前提醒', days_before=1, is_active=True,
        )
        expired = NotificationDelivery.objects.create(
            template=template, group=self.group, status='scheduled',
            recipient='qa-old-recipient@example.test', scheduled_at=timezone.now(),
        )
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            payload = self.confirmation(self.preview())  # no notify_customer: default is off
            data = self.confirm(payload)
            self.assertEqual(data['notification']['email'], 'not_requested')
            self.assertEqual(data['notification']['in_app'], 'sent')
            expired.refresh_from_db()
            self.assertEqual(expired.status, 'cancelled')
            self.assertFalse(NotificationDelivery.objects.filter(template__channel='email').exclude(status='cancelled').exists())
            self.assertEqual(dispatch_pending_amendment_notices(), (0, 0))
            replay = self.confirm({**payload, 'notify_customer': True}, expected=200)
            self.assertTrue(replay['duplicate'])
            self.assertFalse(NotificationDelivery.objects.filter(template__channel='email').exclude(status='cancelled').exists())
            transport.assert_not_called()

    def test_partial_cancellation_checked_sends_one_mail_and_replay_does_not_resend(self):
        from unittest.mock import patch
        from booking.models import NotificationDelivery
        self.manager.email = 'qa-partial-notice@example.test'
        self.manager.save(update_fields=['email'])
        self.add_group()
        with patch('booking.scheduler.send_gmail', return_value='ok') as transport:
            payload = self.confirmation(self.preview(), notify_customer=True)
            self.assertEqual(self.confirm(payload)['notification']['email'], 'sent')
            self.confirm({**payload, 'notify_customer': False}, expected=200)
            self.assertEqual(NotificationDelivery.objects.filter(template__channel='email', status='sent').count(), 1)
            self.assertEqual(transport.call_count, 1)

    def test_partial_cancellation_releases_only_target_capacity_and_preserves_payment(self):
        remaining = self.add_group()
        coach = Coach.objects.create(client=self.tenant, name='QA 課程教練')
        self.reservation.preferred_coach = coach
        self.reservation.status = 'manually_assigned'
        self.reservation.save(update_fields=['preferred_coach', 'status'])
        self.booking.is_scheduled = True
        self.booking.save(update_fields=['is_scheduled'])
        CourseEvaluation.objects.create(
            booking=self.booking, member=self.member, coach=coach,
            coach_notes='改期後的草稿', coach_assessment={COACH_DRAFT_KEY: True},
        )
        slot = Slot(self.template, self.booking.date, self.booking.start_time, self.booking.end_time, self.resort_a.pk)
        self.assertEqual(occupied_count(slot), 1)
        self.assertTrue(manual_assignment_occupancy({coach.pk}, {self.day})[coach.pk])
        quote = self.preview()
        self.assertEqual((quote['lesson_count'], quote['target_amount'], quote['default_refund_amount'], quote['original_received']),
                         (1, 9500, 9500, 15500))
        self.assertEqual(quote['remaining_groups'], [{'id': remaining.pk, 'amount': 6000}])
        before = self.original_payment()
        payload = self.confirmation(quote)
        data = self.confirm(payload)
        self.assertEqual((data['balance_amount'], data['status']), (-9500, 'refund_account_due'))
        self.assertTrue(self.confirm(payload, expected=200)['duplicate'])
        self.assertEqual(self.original_payment(), before)
        self.reservation.refresh_from_db()
        remaining.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.status, self.reservation.payment_amount, remaining.status), ('cancelled', 9500, 'created'))
        self.assertFalse(self.booking.is_scheduled)
        self.assertFalse(MemberDetail.all_objects.get(pk=self.member.pk).is_active)
        self.assertEqual(occupied_count(slot), 0)
        self.assertFalse(manual_assignment_occupancy({coach.pk}, {self.day})[coach.pk])
        self.assertEqual(self.api.get(self.order_url).data['data']['total_fee'], 6000)
        self.reports(0, 0)
        remaining.status = 'completed'
        remaining.save(update_fields=['status'])
        remaining.bookings.update(date=timezone.localdate())
        statement = self.reports(6000, 1)
        self.assertEqual(self.api.get('/api/admin/snowland/dashboard/', {'date_basis': 'completed'}).data['data']['stats']['teaching_hours'], 3)
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=32)):
            statement = mark_staff_incentive_paid(confirm_staff_incentive(statement, actor=self.finance), actor=self.finance)
        with self.assertRaisesMessage(ValueError, '不能重新計算'):
            calculate_staff_incentive(user=self.finance, campus=self.campus_a, month=statement.month)
        statement.refresh_from_db()
        self.assertEqual((statement.revenue, statement.earned_amount), (6000, 600))

    def test_partial_adjusted_refund_legacy_gaps_and_existing_refund_permissions(self):
        self.add_group()
        Reservation.objects.filter(pk=self.reservation.pk).update(course_fee=0, total_fee=0, addon_fee=None)
        self.preview(refund_amount=9501, expected=400)
        quote = self.preview(refund_amount=3200)
        self.confirm(self.confirmation(quote, reason=''), expected=400)
        result = self.confirm(self.confirmation(quote))
        self.assertEqual((result['balance_amount'], result['adjustment_details']['retained_cancellation_amount']), (-3200, 6300))
        row = OrderAmendment.objects.get(group=self.group)
        row.status = 'refund_due'
        row.refund_bank = {'bank_name': 'QA Bank', 'account_number': 'QA-ONLY', 'account_holder': 'QA user'}
        row.save(update_fields=['status', 'refund_bank'])
        before = self.original_payment()
        payload = self.waiver_payload(row, action='confirm_refund', confirmed=True)
        self.assertEqual(self.finance_api.post(self.cash_url, payload, format='json').status_code, 403)
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA 預約')
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={'order_refund_charge_enabled': True})
        _, requester = self.staff('qa-requester', ['order_payments', 'order_amendment_refund_request'])
        _, reviewer = self.staff('qa-reviewer', ['order_payments', 'order_amendment_refund_review'])
        for action, operator, extra in (('request_refund', requester, {}), ('approve_refund', reviewer, {}),
                                         ('record_refund', reviewer, {'external_reference': 'QA-REFUND', 'confirmed': True})):
            row.refresh_from_db()
            payload = self.waiver_payload(row, action=action, currency='TWD', expected_amount=3200, **extra)
            result = operator.post(self.order_url + 'amendment-workflow/', payload, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.original_payment(), before)
        self.assertEqual(available_refund(self.group, self.payment, 'TWD'), 12300)

    def test_unpaid_partial_cancellation_can_finish_with_direct_whole_order_cancellation(self):
        remaining = self.add_group()
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid', DataJSON={})
        quote = self.preview()
        self.assertEqual((quote['refund_amount'], quote['max_refund_amount']), (0, 0))
        partial = self.confirm(self.confirmation(quote))
        self.assertEqual((partial['balance_amount'], partial['status']), (0, 'included_in_order'))
        remaining.refresh_from_db()
        self.assertEqual(remaining.status, 'created')
        self.assertFalse(self.group.cancellation_requests.exists())
        self.assertIn('取消整張訂單', str(self.preview(reservation_id=remaining.pk, expected=409)))

        result = self.api.post(self.order_url + 'cancel/', {
            'reason': 'schedule', 'cancellation_mode': 'direct',
        }, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        remaining.refresh_from_db()
        self.assertEqual(remaining.status, 'cancelled')
        self.assertFalse(self.group.cancellation_requests.exists())
        self.assertEqual(self.group.amendments.get().status, 'included_in_order')

    def test_partial_cancel_rejects_last_group_and_protects_pending_changes(self):
        self.assertIn('取消整張訂單', str(self.preview(expected=409)))
        self.add_group()
        quote = self.preview()
        row = self.pending_topup()
        self.assertIn('未結差額', str(self.confirm(self.confirmation(quote), expected=409)))
        row.status = 'refund_due'
        row.balance_amount = -1200
        row.save(update_fields=['status', 'balance_amount'])
        self.assertIn('未結差額', str(self.preview(expected=409)))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'created')

    def test_partial_cancel_rejects_started_completed_evaluation_payroll_and_shared_group(self):
        self.add_group()
        self.booking.date = self.day - timedelta(days=30)
        self.booking.save(update_fields=['date'])
        self.assertIn('已開始', str(self.preview(expected=409)))
        self.booking.date = self.day
        self.booking.save(update_fields=['date'])
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        self.assertIn('已完課', str(self.preview(expected=409)))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='created')
        evaluation = CourseEvaluation.objects.create(booking=self.booking, member=self.member)
        self.assertIn('評量或薪資', str(self.preview(expected=409)))
        evaluation.delete()
        coach = Coach.objects.create(client=self.tenant, name='QA 教練')
        payroll = PayrollStatement.objects.create(coach=coach, campus=self.campus_a, period_start=self.day, period_end=self.day, status='paid')
        line = PayrollLine.objects.create(statement=payroll, booking=self.booking, line_type='course', description='QA 既有薪資')
        self.assertIn('評量或薪資', str(self.preview(expected=409)))
        self.assertTrue(PayrollLine.objects.filter(pk=line.pk).exists())
        line.delete()
        shared = SharedCourseClass.objects.create(client=self.tenant, campus=self.campus_a, resort=self.resort_a,
                                                  template=self.template, date=self.day, start_time=self.booking.start_time,
                                                  end_time=self.booking.end_time, ability_level='no_exp')
        Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
        self.assertIn('跨訂單團體班', str(self.preview(expected=409)))

    def test_whole_order_cancellation_still_cancels_all_live_groups(self):
        remaining = self.add_group()
        archived = self.add_group(status='cancelled')
        bank = {'bank_name': 'QA Bank', 'account_number': 'QA-ONLY', 'account_holder': 'QA user'}
        cancellation = request_cancellation(self.group, reason='schedule', bank=bank)
        self.assertIn('整張訂單取消', str(self.preview(expected=409)))
        response = self.api.post(f'/api/admin/snowland/cancellations/{cancellation.pk}/process/', {'status': 'approved'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertCountEqual(list(self.group.reservations.values_list('pk', 'status')),
                              [(self.reservation.pk, 'cancelled'), (remaining.pk, 'cancelled'), (archived.pk, 'cancelled')])
        self.assertEqual(self.original_payment()['status'], 'paid')

    def test_partial_cancel_requires_order_edit_and_verified_legacy_receipt(self):
        self.add_group()
        self.preview(api=self.finance_api, expected=403)
        self.payment.DataJSON = {}
        self.payment.save(update_fields=['DataJSON'])
        self.assertIn('原實收缺少', str(self.preview(expected=409)))
        self.assertFalse(CancellationRequest.objects.exists())

    def test_partial_cancel_caps_refund_to_verified_cash_and_leaves_insurance_charge_for_review(self):
        survivor = self.add_group()
        self.payment.DataJSON['settlement']['amount'] = 10000
        self.payment.DataJSON['settlement']['base_amount'] = 10000
        self.payment.save(update_fields=['DataJSON'])
        insurance = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD', balance=500)
        deduction = InsuranceLedgerEntry.objects.create(
            account=insurance, kind=InsuranceLedgerEntry.Kind.DEDUCTION, sequence=1, amount=100, balance_after=500,
            member=self.member, member_record_id=self.member.pk, order_id=self.group.pk, actor=self.superuser,
        )
        quote = self.preview()
        self.assertEqual((quote['default_refund_amount'], quote['max_refund_amount'], quote['refund_allowed']), (9500, 4000, False))
        self.assertTrue(quote['insurance_review_required'])
        self.preview(refund_amount=4001, expected=400)
        result = self.confirm(self.confirmation(self.preview(refund_amount=4000)))
        self.assertIn('保險預付帳本', result['notice'])
        self.assertEqual(result['balance_amount'], -4000)
        self.assertEqual(Reservation.objects.get(pk=survivor.pk).payment_amount, 6000)
        self.assertEqual(list(insurance.entries.values_list('pk', 'kind')), [(deduction.pk, 'deduction')])
        insurance.refresh_from_db()
        self.assertEqual(insurance.balance, 500)
