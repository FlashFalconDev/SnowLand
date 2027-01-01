from datetime import timedelta
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from API import tests_order_assignment_scope
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import CoachPayRule
from Coach.payroll import calculate_payroll_statement
from Control.models import TenantStaffMembership
from Coursekit.models import CoursePricing
from Resorts.models import PaymentAccount, ResortFee
from booking.currency import settlement_summary
from booking.lesson_coach_fees import SNAPSHOT_KEY, fee_decision
from booking.models import Booking, OrderAmendment, Payment, Reservation
from booking.tests_pricing_modes import add_pool_coaches


class ZeroDesignationAmendmentTests(TestCase):
    coach = tests_order_assignment_scope.OrderAssignmentScopeTests.coach

    def setUp(self):
        tests_order_assignment_scope.OrderAssignmentScopeTests.setUp(self)
        self.designated = self.coach()
        self.template.max_capacity = 4
        self.template.save(update_fields=['max_capacity'])
        price = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=10000, peak_season_surcharge=0,
            additional_person_fee=1000, max_capacity=4,
        )
        price.templates.add(self.template)
        for coach in add_pool_coaches(self.tenant, self.resort, self.kind):
            coach.campuses.add(self.campus)
        for fee_type in ('coach_general', 'coach_lv2', 'coach_director'):
            ResortFee.objects.create(resort=self.resort, fee_type=fee_type, price=1000)
        PaymentAccount.objects.create(
            client=self.tenant, name='QA', bank_name='QA', account_number='QA', account_holder='QA',
            is_default=True,
        )
        CoachPayRule.objects.create(
            coach=self.designated, course_type=self.kind, discipline='snowboard',
            hourly_rate=1000, specified_fee=500,
        )

    def order(self, origin, fee=0):
        Reservation.objects.filter(pk=self.reservation.pk).update(
            number_of_people=2, course_fee=22000, coach_fee=2 * fee,
            total_fee=22000 + 2 * fee, payment_amount=22000 + 2 * fee,
            preferred_coach=self.designated, is_preferred_coach=True, status='manually_assigned',
        )
        snapshot = {'course': 11000, 'coach': fee}
        if origin == 'import':
            snapshot['coach_fee_known'] = False
        if origin in ('template', 'staff_link'):
            snapshot.update(coach_fee_known=True, **{SNAPSHOT_KEY: fee_decision('waive', source=origin)})
            module = ModuleInfo.objects.create(module_sid='booking', module_name='QA')
            ModuleSetting.objects.create(client=self.tenant, module=module, settings={
                'lesson_coach_fees': {'enabled': True, 'templates': {str(self.template.pk): 'waive'}},
            })
        self.booking.fee_snapshot = snapshot
        self.booking.is_scheduled = True
        self.booking.save(update_fields=['fee_snapshot', 'is_scheduled'])
        self.second = Booking.objects.create(
            reservation=self.reservation, course_template=self.template,
            date=self.booking.date + timedelta(days=1),
            start_time=self.booking.start_time, end_time=self.booking.end_time,
            is_scheduled=True, fee_snapshot=snapshot,
        )
        receipt = {'settlement': {**settlement_summary(self.group, base_amount=22000 + 2 * fee),
                                  'confirmed_at': '2026-01-01T00:00:00Z'}}
        if origin == 'import':
            receipt.update(import_fingerprint='synthetic', amount=22000 + 2 * fee)
        Payment.objects.filter(pk=self.payment.pk).update(status='paid', DataJSON=receipt)

    def draft(self, action):
        courses = [
            dict(booking_id=booking.pk, template_id=self.template.pk, date=str(booking.date),
                 start_time='09:00', end_time='13:00')
            for booking in self.reservation.bookings.live().order_by('date', 'pk')
        ]
        change = {'reservation_id': self.reservation.pk, 'courses': courses}
        date = str(self.booking.date + timedelta(days=7))
        if action == 'date':
            courses[1]['date'] = date
        if action == 'people':
            change.update(number_of_people=3, ability_level_counts={'no_exp': 3})
        if action == 'add':
            courses.append({**courses[0], 'booking_id': None, 'date': date})
        if action == 'remove':
            change['removed_booking_ids'] = [courses.pop()['booking_id']]
        return {'changes': [change]}

    def quote(self, draft):
        response = self.api.post(self.url + 'amendment-quote/', draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def confirm_body(self, draft, quote):
        return {
            **draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA', 'confirmed': True,
        }

    def confirm(self, draft, quote):
        response = self.api.post(self.url + 'amendment-confirm/', self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def check_fee(self, origin, action, original=0, expected=0):
        self.order(origin, fee=original)
        draft = self.draft(action)
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_fee'], expected)
        self.confirm(draft, quote)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.coach_fee, expected)

    def test_website_dates(self):
        self.check_fee('website', 'date')
        self.assert_no_specified_payroll()

    def test_website_people(self):
        self.check_fee('website', 'people')
        self.assert_no_specified_payroll()

    def test_website_add(self):
        self.check_fee('website', 'add')
        self.assert_no_specified_payroll()

    def test_import_dates(self):
        self.check_fee('import', 'date')

    def test_import_people(self):
        self.check_fee('import', 'people')

    def test_import_add(self):
        self.check_fee('import', 'add')
        options = self.api.get(self.url + 'amendment-options/').data['data']['items'][0]
        self.assertFalse(options['coach_fee_known'])
        self.assertFalse(options['can_charge_original_zero_coach_fee'])

    def old_order_without_snapshots(self, *, list_import=False):
        self.order('website')
        self.reservation.bookings.update(fee_snapshot=None)
        if list_import:
            Payment.objects.filter(pk=self.payment.pk).update(DataJSON={
                'import_source': '2627_訂單清單表_匯入系統', 'source_order_number': 'QA-LIST-IMPORT', 'amount': 22000,
            })

    def assert_original_fee_options(self, *, known, can_charge):
        response = self.api.get(self.url + 'amendment-options/')
        self.assertEqual(response.status_code, 200, response.data)
        options = response.data['data']['items'][0]
        self.assertEqual(options['coach_fee_known'], known)
        self.assertEqual(options['can_charge_original_zero_coach_fee'], can_charge)

    def test_legacy_website_zero_without_snapshots_can_explicitly_charge(self):
        self.old_order_without_snapshots()
        self.assert_original_fee_options(known=True, can_charge=True)
        draft = self.draft('same')
        draft['changes'][0]['charge_original_zero_coach_fee'] = True
        quote = self.quote(draft)
        self.assertEqual(quote['difference_amount'], 2000)
        self.confirm(draft, quote)
        amendment = OrderAmendment.objects.get(group=self.group)
        self.assertEqual(amendment.before_snapshot['zero_coach_fee_charges'], [{
            'reservation_id': self.reservation.pk, 'actor_id': amendment.created_by_id, 'amount': 2000,
        }])

    def legacy_website_after_moving_date(self):
        self.old_order_without_snapshots()
        draft = self.draft('date')
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_fee'], 0)
        self.confirm(draft, quote)
        self.assert_original_fee_options(known=True, can_charge=True)

    def test_legacy_website_can_reprice_new_coach_after_moving_date(self):
        self.legacy_website_after_moving_date()
        draft = self.draft('same')
        draft['changes'][0].update(preferred_coach_id=self.coach().pk, reprice_coach_fee=True)
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_fee'], 2000)
        self.confirm(draft, quote)

    def test_legacy_website_can_change_coach_and_date_after_moving_date(self):
        self.legacy_website_after_moving_date()
        draft = self.draft('date')
        draft['changes'][0]['courses'][1]['date'] = str(self.booking.date + timedelta(days=8))
        draft['changes'][0]['preferred_coach_id'] = self.coach().pk
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_fee'], 2000)
        self.confirm(draft, quote)

    def test_list_import_paid_designation_can_change_coach_and_date(self):
        self.order('website', fee=1000)
        self.reservation.bookings.update(fee_snapshot=None)
        receipt = {'import_source': '2627_訂單清單表_匯入系統', 'source_order_number': 'QA-LIST-PAID', 'amount': 24000}
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON=receipt)
        replacement = self.coach()
        draft = self.draft('date')
        draft['changes'][0]['preferred_coach_id'] = replacement.pk
        quote = self.quote(draft)
        self.assertEqual((quote['items'][0]['coach_fee'], quote['difference_amount']), (2000, 0))
        self.confirm(draft, quote)
        self.reservation.refresh_from_db()
        self.second.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertEqual(str(self.second.date), draft['changes'][0]['courses'][1]['date'])
        self.assertEqual((self.reservation.coach_fee, self.reservation.payment_amount), (2000, 24000))
        self.assertEqual((self.payment.status, self.payment.DataJSON), ('paid', receipt))

    def test_list_import_zero_date_keeps_zero_and_unknown_snapshot_protection(self):
        self.old_order_without_snapshots(list_import=True)
        self.assert_original_fee_options(known=True, can_charge=False)
        draft = self.draft('date')
        quote = self.quote(draft)
        self.assertEqual((quote['items'][0]['coach_fee'], quote['difference_amount']), (0, 0))
        self.confirm(draft, quote)
        self.reservation.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, self.designated.pk)
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertEqual(str(self.second.date), draft['changes'][0]['courses'][1]['date'])
        self.assertEqual((self.reservation.coach_fee, self.reservation.payment_amount), (0, 22000))
        self.assert_original_fee_options(known=False, can_charge=False)

    def test_list_import_new_designated_coach_can_use_existing_reprice(self):
        self.old_order_without_snapshots(list_import=True)
        self.payment.refresh_from_db()
        receipt = self.payment.DataJSON
        replacement = self.coach()
        draft = self.draft('same')
        draft['changes'][0].update(preferred_coach_id=replacement.pk, reprice_coach_fee=True)
        quote = self.quote(draft)
        self.assertEqual((quote['items'][0]['coach_fee'], quote['difference_amount']), (2000, 2000))
        self.confirm(draft, quote)
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        amendment = OrderAmendment.objects.get(group=self.group)
        self.assertEqual(self.reservation.preferred_coach_id, replacement.pk)
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertEqual((self.reservation.coach_fee, self.reservation.payment_amount), (2000, 24000))
        self.assertEqual((self.payment.status, self.payment.DataJSON), ('paid', receipt))
        self.assertEqual((amendment.previous_total, amendment.new_total, amendment.balance_amount), (22000, 24000, 2000))
        self.assertEqual(amendment.status, 'topup_due')
        self.assertNotIn('zero_coach_fee_charges', amendment.before_snapshot)

    def test_legacy_list_import_without_snapshots_remains_unknown_after_amendment(self):
        self.old_order_without_snapshots(list_import=True)
        self.assert_original_fee_options(known=True, can_charge=False)
        draft = self.draft('date')
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_fee'], 0)
        self.confirm(draft, quote)
        self.assert_original_fee_options(known=False, can_charge=False)
        change = self.draft('same')
        change['changes'][0]['charge_original_zero_coach_fee'] = True
        self.assertEqual(self.api.post(self.url + 'amendment-quote/', change, format='json').status_code, 400)
        change['changes'][0].pop('charge_original_zero_coach_fee')
        change['changes'][0].update(preferred_coach_id=self.coach().pk, reprice_coach_fee=True)
        self.assertEqual(self.api.post(self.url + 'amendment-quote/', change, format='json').status_code, 400)
        backfill = self.draft('same')
        backfill['changes'][0]['original_coach_fee'] = {'amount': 0, 'reason': 'QA 核對原費用'}
        self.confirm(backfill, self.quote(backfill))
        self.assert_original_fee_options(known=True, can_charge=True)

    def test_template_dates(self):
        self.check_fee('template', 'date')

    def test_template_people(self):
        self.check_fee('template', 'people')

    def test_template_add(self):
        self.check_fee('template', 'add')
        added = self.reservation.bookings.order_by('date').last()
        self.assertEqual(added.fee_snapshot[SNAPSHOT_KEY]['mode'], 'waive')

    def test_staff_link_add(self):
        self.check_fee('staff_link', 'add')

    def test_mixed_legacy_zero_and_template_waiver_allow_follow_up_amendments(self):
        self.order('website')
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA')
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={
            'lesson_coach_fees': {'enabled': True, 'templates': {str(self.template.pk): 'waive'}},
        })
        for index, action in enumerate(('add', 'people', 'date', 'add')):
            with self.subTest(action=action, step=index):
                draft = self.draft(action)
                if action == 'date':
                    draft['changes'][0]['courses'][1]['date'] = str(self.booking.date + timedelta(days=8))
                if index == 3:
                    draft['changes'][0]['courses'][-1]['date'] = str(self.booking.date + timedelta(days=10))
                quote = self.quote(draft)
                self.assertEqual(quote['items'][0]['coach_fee'], 0)
                self.confirm(draft, quote)
                self.reservation.refresh_from_db()
                self.assertEqual(self.reservation.coach_fee, 0)
                self.assertEqual(self.reservation.bookings.live().filter(
                    fee_snapshot__lesson_coach_fee__mode='waive',
                ).count(), 2 if index == 3 else 1)

    def test_mixed_zero_with_explicit_charge_keeps_repricing_guard(self):
        self.order('website')
        self.booking.refresh_from_db()
        self.booking.fee_snapshot[SNAPSHOT_KEY] = fee_decision('charge', source='rule')
        self.booking.save(update_fields=['fee_snapshot'])
        response = self.api.post(self.url + 'amendment-quote/', self.draft('date'), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('已有逐堂指定費紀錄', str(response.data))

    def test_cannot_override_waiver(self):
        self.order('template')
        draft = self.draft('add')
        draft['changes'][0]['charge_original_zero_coach_fee'] = True
        response = self.api.post(self.url + 'amendment-quote/', draft, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_zero_unchanged_and_removed_do_not_create_designation_fees(self):
        self.order('website')
        unchanged = self.draft('same')
        quote = self.quote(unchanged)
        self.assertEqual(quote['difference_amount'], 0)
        self.confirm(unchanged, quote)
        removed = self.draft('remove')
        quote = self.quote(removed)
        self.assertEqual((quote['difference_amount'], quote['items'][0]['coach_fee']), (-11000, 0))
        self.confirm(removed, quote)

    def test_change_designated_coach_still_uses_old_reprice_flow(self):
        self.order('website')
        draft = self.draft('same')
        draft['changes'][0].update(preferred_coach_id=self.coach().pk, reprice_coach_fee=True)
        quote = self.quote(draft)
        self.assertEqual(quote['items'][0]['coach_fee'], 2000)
        self.confirm(draft, quote)

    def test_signed_choice_rejects_changed_draft_and_changed_price(self):
        self.order('website')
        option = self.api.get(self.url + 'amendment-options/').data['data']['items'][0]
        self.assertTrue(option['can_charge_original_zero_coach_fee'])
        draft = self.draft('same')
        quote = self.quote(draft)
        draft['changes'][0]['charge_original_zero_coach_fee'] = True
        response = self.api.post(self.url + 'amendment-confirm/', self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 409, response.data)
        quote = self.quote(draft)
        ResortFee.objects.filter(resort=self.resort).update(price=950)
        response = self.api.post(self.url + 'amendment-confirm/', self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertFalse(OrderAmendment.objects.filter(group=self.group).exists())

    def test_charge_requires_reconciliation_permission(self):
        self.order('website')
        editor = User.objects.create_user('qa-editor')
        TenantStaffMembership.objects.create(
            client=self.tenant, user=editor, role='hq_admin', is_manager=True,
            all_campuses=True, admin_permissions=['order_edit'],
        )
        api = APIClient()
        api.force_authenticate(editor)
        options = api.get(self.url + 'amendment-options/')
        self.assertEqual(options.status_code, 200, options.data)
        self.assertFalse(options.data['data']['items'][0]['can_charge_original_zero_coach_fee'])
        draft = self.draft('same')
        draft['changes'][0]['charge_original_zero_coach_fee'] = True
        response = api.post(self.url + 'amendment-quote/', draft, format='json')
        self.assertEqual(response.status_code, 403, response.data)
        body = self.confirm_body(draft, self.quote(draft))
        response = api.post(self.url + 'amendment-confirm/', body, format='json')
        self.assertEqual(response.status_code, 403, response.data)

    def test_paid_dates(self):
        self.check_fee('website', 'date', original=1000, expected=2000)

    def test_paid_people(self):
        self.check_fee('website', 'people', original=1000, expected=2000)

    def test_paid_add(self):
        self.check_fee('website', 'add', original=1000, expected=3000)

    def test_paid_remove(self):
        self.check_fee('website', 'remove', original=1000, expected=1000)

    def test_paid_unchanged(self):
        self.check_fee('website', 'same', original=1000, expected=2000)

    def calculate(self):
        return calculate_payroll_statement(
            coach=self.designated, campus=self.campus,
            period_start=self.booking.date, period_end=self.booking.date + timedelta(days=20),
        )

    def complete_and_calculate(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        return self.calculate()

    def assert_no_specified_payroll(self):
        statement = self.complete_and_calculate()
        self.assertEqual(statement.specified_fees, 0)
        self.assertFalse(statement.lines.filter(line_type='specified').exists())

    def test_explicit_charge_records_actor_once_and_uses_existing_payroll_rule(self):
        self.order('website')
        draft = self.draft('same')
        draft['changes'][0]['charge_original_zero_coach_fee'] = True
        quote = self.quote(draft)
        self.assertEqual(quote['difference_amount'], 2000)
        body = self.confirm_body(draft, quote)
        response = self.api.post(self.url + 'amendment-confirm/', body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        replay = self.api.post(self.url + 'amendment-confirm/', body, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        amendment = OrderAmendment.objects.get(group=self.group)
        self.assertEqual(amendment.status, 'topup_due')
        self.assertEqual(amendment.before_snapshot['zero_coach_fee_charges'], [{
            'reservation_id': self.reservation.pk, 'actor_id': amendment.created_by_id, 'amount': 2000,
        }])
        self.assertEqual(amendment.events.count(), 0)
        statement = self.complete_and_calculate()
        self.assertEqual(statement.specified_fees, 500)
        self.assertEqual(list(statement.lines.filter(line_type='specified').values_list('total_amount', flat=True)), [500])

    def test_legacy_paid_label_without_receipt_keeps_specified_payroll(self):
        self.order('website', fee=1000)
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={})
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, self.payment.DataJSON), ('paid', {}))
        statement = self.complete_and_calculate()
        self.assertEqual(statement.specified_fees, 500)
        self.assertEqual(list(statement.lines.filter(line_type='specified').values_list('total_amount', flat=True)), [500])
