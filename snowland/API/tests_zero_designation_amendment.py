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
            for booking in (self.booking, self.second)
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

    def test_website_people(self):
        self.check_fee('website', 'people')

    def test_website_add(self):
        self.check_fee('website', 'add')

    def test_import_dates(self):
        self.check_fee('import', 'date')

    def test_import_people(self):
        self.check_fee('import', 'people')

    def test_import_add(self):
        self.check_fee('import', 'add')
        options = self.api.get(self.url + 'amendment-options/').data['data']['items'][0]
        self.assertFalse(options['coach_fee_known'])
        self.assertFalse(options['can_charge_original_zero_coach_fee'])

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

    def test_payroll_waits_for_topup_then_awards_once(self):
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
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        self.assertEqual(self.calculate().specified_fees, 0)
        self.assertEqual(amendment.events.count(), 0)
        # Guest orders can use the administrative bank reconciliation workflow.
        module = ModuleInfo.objects.create(module_sid='booking', module_name='QA')
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={'order_refund_charge_enabled': True})
        TenantStaffMembership.objects.create(
            client=self.tenant, user=amendment.created_by, role='hq_admin', is_manager=True,
            admin_permissions=['order_charge_operate'],
        )
        response = self.api.post(self.url + 'amendment-workflow/', {
            'amendment_id': amendment.pk, 'action': 'record_topup', 'request_key': str(uuid4()),
            'expected_updated_at': amendment.updated_at.isoformat(), 'currency': 'TWD',
            'expected_amount': 2000, 'note': 'QA bank match', 'external_reference': 'synthetic receipt',
            'confirmed': True,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        statement = self.calculate()
        self.assertEqual(statement.specified_fees, 500)
        self.assertEqual(statement.lines.filter(line_type='specified').count(), 1)

    def test_existing_specified_fee_with_verified_receipt(self):
        self.order('website', fee=1000)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        self.assertEqual(self.calculate().specified_fees, 500)

    def test_payment_label_without_cash_does_not_unlock_payroll(self):
        self.order('website', fee=1000)
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={})
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        self.assertEqual(self.calculate().specified_fees, 0)
