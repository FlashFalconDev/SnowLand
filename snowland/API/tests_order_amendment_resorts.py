from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendments as fixtures
from booking.tests_pricing_modes import add_pool_coaches
from API.tests_insurance_ledger import premium_data
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coach.vehicle_models import VehicleTrip
from Coach.vehicle_payroll import JAPAN_TIME
from Control.models import TenantStaffMembership
from Coursekit.models import CoursePricing, CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot, PaymentAccount, ResortFee, Resorts
from booking.amendment_notifications import _content
from booking.assessment import COACH_DRAFT_KEY
from booking.capacity import Slot, checkout_booking_conflicts, group_capacity_conflicts, occupied_by_interval, occupied_count
from booking.currency import settlement_summary
from booking.insurance_ledger import Kind, append_entry
from booking.models import (
    Booking, BookingClosure, CourseEvaluation, InsuranceLedgerEntry, InsurancePrepaidAccount, MemberDetail, OrderAmendment,
    OrderAmendmentEvent, Payment, Reservation, ReservationGroup, SharedCourseClass, StaffBookingLink, StaffLinkCapacityHold,
)
from booking.operations import record_order_revision


class OrderAmendmentResortTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentQuoteTests.setUp(self)
        self.target = Resorts.objects.create(client=self.tenant, name='destination', display_name='QA 目標雪場')
        self.campus_a.resorts.add(self.target)
        self.template.resorts.add(self.target)
        self.target_pricing = CoursePricing.objects.create(
            resort=self.target, base_price_off_peak=14000, peak_season_surcharge=0,
            additional_person_fee=2000, max_capacity=4,
        )
        self.target_pricing.templates.add(self.template)
        add_pool_coaches(self.tenant, self.target, self.template.course_type)
        self.url_options = self.url.replace('amendment-quote/', 'amendment-options/')
        self.url_confirm = self.url.replace('amendment-quote/', 'amendment-confirm/')

    def draft(self, **changes):
        return fixtures.OrderAmendmentQuoteTests.draft(
            self, **{'number_of_people': 1, 'equipment': None, 'resort_id': self.target.pk, **changes},
        )

    def preview(self, draft):
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def confirm(self, draft, quote, **fields):
        return self.api.post(self.url_confirm, {
            **draft, 'quote_token':quote['quote_token'], 'request_key': str(uuid4()),
            'reason':'QA 更換上課地點', 'confirmed':True, **fields,
        }, format='json')

    def coach(self, *resorts):
        coach = Coach.objects.create(client=self.tenant, name='QA 教練', languages=['zh'], customer_selectable=True)
        coach.campuses.add(self.campus_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type, ability_levels=['no_exp'])
        for resort in resorts:
            CoachResort.objects.create(coach=coach, resort=resort)
        return coach

    def competing_booking(self, resort, coach=None):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        reservation = Reservation.objects.create(
            group=group, resort=resort, course_type=self.template.course_type, course_template=self.template,
            preferred_coach=coach, status='manually_assigned' if coach else 'created',
        )
        return Booking.objects.create(
            reservation=reservation, date=self.day, start_time=time(9), end_time=time(12), is_scheduled=bool(coach),
        )

    def assert_unchanged(self):
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(self.reservation.resort_id, self.resort_a.pk)
        self.assertEqual(self.booking.date, self.day)
        self.assertFalse(self.group.revisions.exists())
        self.assertFalse(self.group.amendments.exists())

    def assert_preserve_rejected(self, draft):
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(str(response.data['changes']),
                         '保價換雪場時不可同時變更計價條件。請拆成兩次改單，或勾選「依目標雪場另計差額」。')

    def add_lesson(self, draft):
        courses = draft['changes'][0]['courses']
        courses.append({**courses[0], 'booking_id': None, 'date': str(self.day + timedelta(days=1))})

    def paid_with_receipt(self, amount=9500):
        self.coach(self.target)
        return Payment.objects.create(reservation_group=self.group, status='paid', DataJSON={
            'settlement': {**settlement_summary(self.group, base_amount=amount), 'confirmed_at': timezone.now().isoformat()},
        })

    def negotiated_draft(self, amount=0, **changes):
        return self.draft(negotiated_difference={'amount': amount, 'reason': 'QA內部協商原因'}, **changes)

    def staff(self, name, permissions, *, role='hq_admin', campus=None):
        user = User.objects.create_user(name)
        profile = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, role=role, is_manager=True,
            all_campuses=campus is None, admin_permissions=permissions,
        )
        if campus:
            profile.campuses.add(campus)
        api = APIClient()
        api.force_authenticate(user)
        return api

    def test_included_assistance_resort_change_needs_no_target_equipment_pricing(self):
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.target, label='QA協助', lesson_duration='half_day')
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.need_equipment = True
        self.reservation.equipment_rental_fee = 0
        self.reservation.addon_fee = 1200
        self.reservation.save()
        self.booking.fee_snapshot = {'course': 10000, 'coach': 0, 'coach_fee_known': True}
        self.booking.save()
        Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                               DataJSON={'amount': self.reservation.payment_amount, 'import_fingerprint': 'qa-addon'})
        self.coach(self.target)
        draft = self.draft(equipment='purchaseAssistanceTime', reprice_resort=True)
        draft['changes'][0]['equipment_assistance_time_slot_id'] = slot.pk
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        self.assertEqual(response.data['data']['items'][0]['equipment_fee'], 0)

    def test_negotiation_requires_both_permissions_and_existing_order_scope(self):
        self.paid_with_receipt()
        draft = self.negotiated_draft()
        both = ['order_edit', 'order_payments']
        editor = self.staff('qa-negotiated-editor', ['order_edit'], campus=self.campus_a)
        finance = self.staff('qa-negotiated-finance', ['order_payments'], campus=self.campus_a)
        principal = self.staff('qa-negotiated-principal', both, role='campus_principal', campus=self.campus_a)
        outside = self.staff('qa-negotiated-outside', both, campus=self.campus_b)
        authorized = self.staff('qa-negotiated-dual', both, campus=self.campus_a)
        self.assertNotIn('negotiated_difference_available', editor.get(self.url_options).data['data'])
        self.assertTrue(authorized.get(self.url_options).data['data']['negotiated_difference_available'])
        regular = editor.post(self.url, self.draft(), format='json')
        self.assertEqual(regular.status_code, 200, regular.data)
        self.assertNotIn('negotiated_difference', regular.data['data'])
        preview = authorized.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        body = {**draft, 'quote_token': preview.data['data']['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA換場', 'confirmed': True, 'resort_operations_reviewed': True}
        for api, status in ((editor, 403), (finance, 403), (principal, 403), (outside, 404)):
            with self.subTest(status=status):
                for url, data in ((self.url, draft), (self.url_confirm, body)):
                    response = api.post(url, data, format='json')
                    self.assertEqual(response.status_code, status, response.data)
        self.assertEqual(authorized.post(self.url.replace('/snowland/', '/other/'), draft, format='json').status_code, 403)
        self.assert_unchanged()
        saved = authorized.post(self.url_confirm, body, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        TenantStaffMembership.objects.filter(user__username='qa-negotiated-dual', client=self.tenant).update(
            admin_permissions=['order_edit'],
        )
        retry = authorized.post(self.url_confirm, body, format='json')
        self.assertEqual(retry.status_code, 403, retry.data)
        self.assertEqual(self.group.amendments.count(), 1)

    def test_negotiation_rejects_bad_amount_and_reason_on_both_endpoints(self):
        self.paid_with_receipt()
        quote = self.preview(self.negotiated_draft())
        for override in (
            {'reason': 'QA'}, {'amount': 0}, {'amount': 0, 'reason': '  '},
            {'amount': 0, 'reason': 12}, {'amount': 1.5, 'reason': 'QA'}, {'amount': 1.0, 'reason': 'QA'},
            {'amount': True, 'reason': 'QA'}, {'amount': '5', 'reason': 'QA'},
            {'amount': 2147483648, 'reason': 'QA'}, {'amount': -2147483649, 'reason': 'QA'}, None, [],
        ):
            with self.subTest(negotiated=override):
                draft = self.draft(negotiated_difference=override)
                for response in (self.api.post(self.url, draft, format='json'), self.confirm(draft, quote)):
                    self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.preview(self.negotiated_draft(2147483647))['balance_amount'], 2147483647)
        self.assert_unchanged()

    def test_negotiation_only_for_paid_twd_and_one_simple_move(self):
        draft = self.negotiated_draft()
        for status in (None, 'unpaid'):
            if status:
                Payment.objects.create(reservation_group=self.group, status=status)
            unpaid = self.api.post(self.url, draft, format='json')
            self.assertEqual(unpaid.status_code, 400, unpaid.data)
            self.assertIn('已付款', str(unpaid.data))
            self.assertFalse(self.api.get(self.url_options).data['data']['negotiated_difference_available'])
        self.paid_with_receipt()
        self.group.currency_snapshot = {'currency': 'JPY', 'rate': '4'}
        self.group.save(update_fields=['currency_snapshot'])
        foreign = self.api.post(self.url, draft, format='json')
        self.assertEqual(foreign.status_code, 400, foreign.data)
        self.assertIn('台幣', str(foreign.data))
        self.assertFalse(self.api.get(self.url_options).data['data']['negotiated_difference_available'])
        self.group.currency_snapshot = {}
        self.group.save(update_fields=['currency_snapshot'])
        added = self.negotiated_draft()
        self.add_lesson(added)
        changed_date = self.negotiated_draft()
        changed_date['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))
        another = self.competing_booking(self.resort_a).reservation
        another.group = self.group
        another.save(update_fields=['group'])
        multi = self.negotiated_draft()
        multi['changes'].append({**self.draft()['changes'][0], 'reservation_id': another.pk})
        for rejected, message in (
            (self.negotiated_draft(reprice_resort=True), '只能選一種'),
            (self.negotiated_draft(resort_id=self.resort_a.pk), '單一課程組'),
            (multi, '單一課程組'), (added, '其他課程條件'), (changed_date, '其他課程條件'),
            (self.negotiated_draft(number_of_people=2), '其他課程條件'),
            (self.negotiated_draft(language='en'), '其他課程條件'),
            (self.negotiated_draft(equipment='ownWithoutAssistance'), '其他課程條件'),
            (self.negotiated_draft(retained_member_ids=[]), '其他課程條件'),
        ):
            with self.subTest(message=message, change=rejected):
                result = self.api.post(self.url, rejected, format='json')
                self.assertEqual(result.status_code, 400, result.data)
                self.assertIn(message, str(result.data))
        self.assert_unchanged()

    def test_negotiation_posts_positive_negative_and_zero_outside_course_prices(self):
        from django.db import transaction

        self.paid_with_receipt()
        PaymentAccount.objects.create(client=self.tenant, name='QA收款', bank_name='QA銀行',
                                      account_number='QA-12345', account_holder='QA戶名', is_default=True)
        for amount, status, label in ((1200, 'topup_due', '本次協商補款'), (-1200, 'refund_account_due', '本次協商退款'),
                                      (0, 'no_difference', '本次協商不收退')):
            with self.subTest(amount=amount), transaction.atomic():
                draft = self.negotiated_draft(amount)
                preview = self.preview(draft)
                self.assertEqual(preview['negotiated_difference'], {'system_amount': 0, 'amount': amount})
                self.assertEqual(preview['balance_amount'], amount)
                self.assertNotIn('preserved_balances', preview)
                self.assertEqual(preview['items'][0]['resort_change']['standard_difference'], 4000)
                key = str(uuid4())
                saved = self.confirm(draft, preview, request_key=key, resort_operations_reviewed=True)
                self.assertEqual(saved.status_code, 201, saved.data)
                row = self.group.amendments.get()
                self.assertEqual((row.previous_total, row.new_total, row.difference_amount), (9500, 9500, 0))
                self.assertEqual((row.balance_amount, row.status), (amount, status))
                self.assertEqual(Reservation.objects.get(pk=self.reservation.pk).payment_amount, 9500)
                details = row.revision.snapshot['adjustment_details']
                self.assertEqual(saved.data['data']['adjustment_details'], details)
                self.assertEqual(details['kind'], 'resort_negotiated_difference')
                self.assertEqual((details['actor_id'], details['reason'], details['currency']),
                                 (self.superuser.pk, 'QA內部協商原因', 'TWD'))
                self.assertIsNotNone(datetime.fromisoformat(details['recorded_at']).tzinfo)
                notice = _content(row)[1]
                self.assertIn(label, notice)
                self.assertNotIn('QA內部協商原因', notice)
                retry = self.confirm(draft, preview, request_key=key, resort_operations_reviewed=True)
                self.assertEqual(retry.status_code, 200, retry.data)
                self.assertTrue(retry.data['data']['duplicate'])
                self.assertEqual((self.group.amendments.count(), self.group.revisions.count()), (1, 2))
                transaction.set_rollback(True)

    def test_existing_move_guard_rejects_zero_and_unsettled_changes_after_quote(self):
        self.paid_with_receipt()
        draft = self.negotiated_draft()
        preview = self.preview(draft)
        previous = OrderAmendment.objects.create(
            group=self.group, revision=record_order_revision(self.group), request_key=uuid4(),
            previous_total=9500, new_total=9500, difference_amount=0, balance_amount=1000, status='topup_due',
        )
        for status in ('topup_due', 'topup_reported', 'refund_account_due', 'refund_due'):
            with self.subTest(status=status):
                OrderAmendment.objects.filter(pk=previous.pk).update(status=status)
                blocked = self.api.post(self.url, draft, format='json')
                self.assertEqual(blocked.status_code, 409, blocked.data)
                self.assertIn('結清原有差額', str(blocked.data))
        rejected = self.confirm(draft, preview)
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertEqual(self.group.amendments.count(), 1)
        self.assertEqual(Reservation.objects.get(pk=self.reservation.pk).resort_id, self.resort_a.pk)

    def test_negotiated_topup_cannot_be_waived_or_merged_and_private_details_are_filtered(self):
        self.paid_with_receipt()
        PaymentAccount.objects.create(client=self.tenant, name='QA收款', bank_name='QA銀行',
                                      account_number='QA-12345', account_holder='QA戶名', is_default=True)
        draft = self.negotiated_draft(1000)
        saved = self.confirm(draft, self.preview(draft), resort_operations_reviewed=True)
        self.assertEqual(saved.status_code, 201, saved.data)
        row = self.group.amendments.get()
        order_url = self.url.removesuffix('amendment-quote/')
        balance_url = order_url + 'amendment-balances/'
        finance = self.staff('qa-waive', ['order_payments', 'order_balance_waive', 'order_view'])
        refused = finance.post(balance_url, {
            'amendment_id': row.pk, 'action': 'waive_topup', 'expected_updated_at': row.updated_at.isoformat(),
            'request_key': str(uuid4()), 'note': 'QA嘗試折讓',
        }, format='json')
        self.assertEqual(refused.status_code, 400, refused.data)
        self.assertIn('手動協商差額不能使用', str(refused.data))
        self.assertFalse(OrderAmendmentEvent.objects.exists())
        row.refresh_from_db()
        self.assertEqual((row.status, row.balance_amount), ('topup_due', 1000))
        reprice = self.api.post(self.url, self.draft(number_of_people=2), format='json')
        self.assertEqual(reprice.status_code, 409, reprice.data)
        self.assertIn('會合併待結差額', str(reprice.data))
        ordinary = self.preview(self.draft())
        self.assertEqual(ordinary['preserved_balances'], [{'amount': 1000, 'currency': 'TWD'}])
        for url in (order_url, order_url + 'revisions/', balance_url):
            with self.subTest(url=url):
                private = self.api.get(url)
                restricted = finance.get(url)
                self.assertEqual(private.status_code, 200, private.data)
                self.assertEqual(restricted.status_code, 200, restricted.data)
                self.assertIn('QA內部協商原因', str(private.data))
                self.assertIn('system_amount', str(private.data))
                self.assertNotIn('QA內部協商原因', str(restricted.data))
                self.assertNotIn('system_amount', str(restricted.data))
        member = APIClient()
        member.force_authenticate(self.manager)
        public = member.get(f'/booking/snowland/api/member-amendments/{self.group.pk}/')
        self.assertEqual(public.status_code, 200, public.data)
        self.assertEqual((public.data['items'][0]['balance_amount'], public.data['items'][0]['is_resort_negotiated']), (1000, True))
        self.assertNotIn('adjustment_details', public.data['items'][0])

    def test_same_campus_preserves_negotiated_total_and_versions_destination_template(self):
        target_template = CourseTemplate.objects.create(
            course_type=self.template.course_type, name='QA 目標模板', duration_hours=3, max_capacity=4,
        )
        target_template.resorts.add(self.target)
        self.target_pricing.templates.set([target_template])
        options = self.api.get(self.url_options).data['data']['items'][0]['resort_options']
        self.assertEqual([row['id'] for row in options], [self.target.pk])
        self.assertEqual([row['id'] for row in options[0]['templates']], [target_template.pk])
        draft = self.draft()
        draft['changes'][0]['courses'][0]['template_id'] = target_template.pk
        Reservation.objects.filter(pk=self.reservation.pk).update(payment_amount=9000)
        quote = self.preview(draft)
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (9000, 9000, 0))
        self.assertEqual(quote['items'][0]['price_mode'], 'preserve')
        self.assertEqual(quote['items'][0]['resort_change']['standard_difference'], 4500)
        self.assert_unchanged()
        saved = self.confirm(draft, quote)
        self.assertEqual(saved.status_code, 201, saved.data)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        row = OrderAmendment.objects.get(group=self.group)
        self.assertEqual((self.reservation.resort_id, self.reservation.course_template_id, self.booking.course_template_id),
                         (self.target.pk, target_template.pk, target_template.pk))
        self.assertEqual((self.reservation.payment_amount, self.reservation.discount_amount), (9000, 500))
        self.assertIsNone(self.reservation.preferred_coach_id)
        self.assertEqual(row.before_snapshot['reservations'][0]['resort_id'], self.resort_a.pk)
        self.assertFalse(row.before_snapshot['resort_changes'][0]['reprice'])
        self.assertEqual(row.revision.snapshot['reservations'][0]['resort_id'], self.target.pk)
        self.assertIn(self.target.display_name, _content(row)[1])

    def test_preserve_rejects_increasing_people(self):
        self.assert_preserve_rejected(self.draft(number_of_people=4))

    def test_preserve_rejects_decreasing_people(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(number_of_people=2)
        self.assert_preserve_rejected(self.draft(number_of_people=1))

    def test_preserve_rejects_adding_lesson(self):
        draft = self.draft()
        self.add_lesson(draft)
        self.assert_preserve_rejected(draft)

    def test_preserve_rejects_removing_lesson(self):
        second = Booking.objects.create(reservation=self.reservation, date=self.day + timedelta(days=1),
                                        start_time=time(9), end_time=time(12))
        self.assert_preserve_rejected(self.draft(removed_booking_ids=[second.pk]))

    def test_preserve_rejects_language_or_equipment_change(self):
        for changes in ({'language': 'en'}, {'equipment': 'ownWithoutAssistance'}):
            with self.subTest(changes=changes):
                self.assert_preserve_rejected(self.draft(**changes))

    def test_preserve_rejects_equipment_slot_change_with_same_equipment(self):
        original = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA 原時段')
        target = EquipmentAssistanceTimeSlot.objects.create(resort=self.target, label='QA 新時段')
        Reservation.objects.filter(pk=self.reservation.pk).update(
            equipment='purchaseAssistanceTime', equipment_assistance_time_slot=original,
        )
        ResortFee.objects.create(resort=self.target, fee_type='equipment_1to3', price=500)
        self.assert_preserve_rejected(self.draft(equipment='purchaseAssistanceTime',
                                                 equipment_assistance_time_slot_id=target.pk))

    def test_preserve_rejects_designation_change(self):
        coach = self.coach(self.target)
        ResortFee.objects.create(resort=self.target, fee_type='coach_general', price=1200)
        self.assert_preserve_rejected(self.draft(is_preferred_coach=True, preferred_coach_id=coach.pk))

    def test_preserve_rejects_date_or_duration_change(self):
        full = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA 全天',
                                             duration_hours=6, max_capacity=4)
        full.resorts.add(self.target)
        self.target_pricing.templates.add(full)
        for changes in ({'date': str(self.day + timedelta(days=1))}, {'template_id': full.pk, 'end_time': '15:00'}):
            with self.subTest(changes=changes):
                draft = self.draft()
                draft['changes'][0]['courses'][0].update(changes)
                self.assert_preserve_rejected(draft)

    def test_corrected_order_topup_account_and_billing_resort_stay_on_the_original_resort(self):
        """A corrected order (billed under resort A) amended to a third resort: top-up uses A's account, billing stays A."""
        self.paid_with_receipt()
        account = PaymentAccount.objects.create(client=self.tenant, name='QA 原雪場帳戶', bank_name='QA銀行',
                                                account_number='QA-ORIGIN', account_holder='QA戶名')
        account.resorts.add(self.resort_a)  # the target resort has no account at all
        Reservation.objects.filter(pk=self.reservation.pk).update(billing_resort=self.resort_a, billing_resort_fixed=True)
        draft = self.negotiated_draft(1200)
        preview = self.preview(draft)
        saved = self.confirm(draft, preview, resort_operations_reviewed=True)
        self.assertEqual(saved.status_code, 201, saved.data)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.resort_id, self.target.pk)  # actual resort recorded
        self.assertEqual((self.reservation.billing_resort_id, self.reservation.billing_resort_fixed), (self.resort_a.pk, True))
        self.assertEqual(self.group.amendments.get().bank_snapshot['account_number'], 'QA-ORIGIN')

    def test_uncorrected_order_topup_account_still_follows_the_new_resort(self):
        self.paid_with_receipt()
        origin = PaymentAccount.objects.create(client=self.tenant, name='QA 原', bank_name='QA銀行',
                                               account_number='QA-ORIGIN', account_holder='QA戶名')
        origin.resorts.add(self.resort_a)
        target = PaymentAccount.objects.create(client=self.tenant, name='QA 目標', bank_name='QA銀行',
                                               account_number='QA-TARGET', account_holder='QA戶名')
        target.resorts.add(self.target)
        draft = self.negotiated_draft(1200)
        saved = self.confirm(draft, self.preview(draft), resort_operations_reviewed=True)
        self.assertEqual(saved.status_code, 201, saved.data)
        self.assertEqual(self.group.amendments.get().bank_snapshot['account_number'], 'QA-TARGET')
        self.reservation.refresh_from_db()
        self.assertFalse(self.reservation.billing_resort_fixed)

    def test_explicit_reprice_charges_added_people_and_lesson_in_original_currency(self):
        self.coach(self.target)
        self.group.currency_snapshot = {'currency': 'JPY', 'rate': '4.50000000', 'bank_info': {
            'bank_name': 'QA Bank', 'bank_account_number': 'QA-ONLY', 'bank_account_holder': 'QA Account',
        }}
        self.group.save(update_fields=['currency_snapshot'])
        Payment.objects.create(reservation_group=self.group, status='paid')
        people = self.draft(number_of_people=4, reprice_resort=True)
        lesson = self.draft(reprice_resort=True)
        self.add_lesson(lesson)
        for draft, total, difference in ((people, 19500, 10000), (lesson, 27500, 18000)):
            with self.subTest(total=total):
                quote = self.preview(draft)
                self.assertEqual(quote['items'][0]['price_mode'], 'standard')
                self.assertEqual((quote['new_total'], quote['difference_amount']), (total, difference))
                self.assertEqual((quote['settlement']['currency'], quote['settlement']['difference_amount']),
                                 ('JPY', int(difference * Decimal('4.5'))))
        saved = self.confirm(lesson, self.preview(lesson), resort_operations_reviewed=True)
        self.assertEqual(saved.status_code, 201, saved.data)
        self.assertEqual(self.reservation.bookings.live().count(), 2)
        self.assertEqual(self.group.amendments.get().currency_snapshot['balance_amount'], 81000)

    def test_paid_reprice_keeps_native_currency_payment_history_discount_and_addon(self):
        self.coach(self.target)
        self.reservation.addon_fee = 800
        self.reservation.save()
        self.booking.fee_snapshot = {'course':10000, 'coach':0, 'coach_fee_known':True, 'addon':800}
        self.booking.save()
        self.group.currency_snapshot = {'currency':'JPY', 'rate':'4.50000000', 'bank_info':{
            'bank_name':'QA Bank','bank_account_number':'QA-ONLY','bank_account_holder':'QA Account',
        }}
        self.group.save(update_fields=['currency_snapshot'])
        payment = Payment.objects.create(reservation_group=self.group, status='paid', DataJSON={
            'import_fingerprint':'qa', 'amount':46350,
        })
        draft = self.draft(reprice_resort=True)
        quote = self.preview(draft)
        self.assertEqual(quote['difference_amount'], 4000)
        self.assertEqual(quote['settlement']['difference_amount'], 18000)
        self.assertEqual(self.confirm(draft, quote).status_code, 400)
        saved = self.confirm(draft, quote, resort_operations_reviewed=True)
        self.assertEqual(saved.status_code, 201, saved.data)
        row = OrderAmendment.objects.get(group=self.group)
        payment.refresh_from_db()
        self.booking.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual((row.status, row.currency_snapshot['balance_amount']), ('topup_due', 18000))
        self.assertEqual((payment.status, payment.DataJSON['amount']), ('paid', 46350))
        self.assertEqual((self.reservation.discount_amount, self.reservation.addon_fee, self.booking.fee_snapshot['addon']),
                         (500, 800, 800))
        self.assertTrue(self.booking.is_scheduled)
        self.assertTrue(row.before_snapshot['resort_changes'][0]['reprice'])

    def test_rejects_cross_campus_cancelled_started_and_shared_orders(self):
        self.assertEqual(self.api.post(self.url, self.draft(resort_id=self.resort_b.pk), format='json').status_code, 400)
        self.assertEqual(self.api.post(self.url, self.draft(resort_id=self.other_resort.pk), format='json').status_code, 400)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 409)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='created')
        prior = Booking.objects.create(reservation=self.reservation, date=timezone.localdate()-timedelta(days=1),
                                       start_time=time(9), end_time=time(12))
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 409)
        prior.delete()
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus_a, resort=self.resort_a, template=self.template,
            date=self.day, start_time=time(9), end_time=time(12), minimum_students=1, max_capacity=4,
            ability_level='no_exp',
        )
        Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 409)

    def test_resort_move_ignores_draft_but_blocks_legacy_evaluation(self):
        evaluation = CourseEvaluation.objects.create(
            booking=self.booking, member=self.member, coach_notes='改期後的草稿',
            coach_assessment={COACH_DRAFT_KEY: True},
        )
        self.preview(self.draft())
        evaluation.coach_assessment = {}
        evaluation.save(update_fields=['coach_assessment'])
        blocked = self.api.post(self.url, self.draft(), format='json')
        self.assertEqual(blocked.status_code, 409, blocked.data)
        self.assertIn('評量', str(blocked.data))

    def test_refuses_unresolved_finance_import_history_and_mismatched_unpaid_account(self):
        payment = Payment.objects.create(reservation_group=self.group, status='refunded')
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 409)
        payment.status = 'unpaid'
        payment.DataJSON = {'import_fingerprint':'qa'}
        payment.save()
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 400)
        payment.DataJSON = {'import_photo_addons':[{'booking_id':self.booking.pk}]}
        payment.save()
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 400)
        payment.DataJSON = {}
        payment.save()
        account = PaymentAccount.objects.create(client=self.tenant, name='QA 舊帳戶')
        account.resorts.add(self.resort_a)
        self.assertEqual(self.api.post(self.url, self.draft(), format='json').status_code, 409)
        self.assert_unchanged()

    def test_destination_capacity_rechecked_after_quote_without_cross_resort_counts(self):
        Coach.objects.filter(name__startswith=f'QA 基本教練 {self.target.pk}-').delete()  # this test builds a one-coach pool
        pool_coach = Coach.objects.create(client=self.tenant, name='唯一合格教練', languages=['zh'], availability_status='active')
        CoachResort.objects.create(coach=pool_coach, resort=self.target)
        CoachCourseLevel.objects.create(coach=pool_coach, course_type=self.template.course_type, ability_levels=['no_exp'], price_level='Lv1')
        draft = self.draft()
        previous_slot = Slot(self.template, self.day, time(9), time(12), self.resort_a.pk)
        target_slot = Slot(self.template, self.day, time(9), time(12), self.target.pk)
        self.assertEqual((occupied_count(previous_slot), occupied_count(target_slot)), (1, 0))
        quote = self.preview(draft)
        competitor = self.competing_booking(self.target)
        self.assertEqual(self.confirm(draft, quote).status_code, 409)
        self.assert_unchanged()
        competitor.delete()
        self.assertEqual(self.confirm(draft, quote).status_code, 201)
        self.assertEqual((occupied_count(previous_slot), occupied_count(target_slot)), (0, 1))
        self.assertEqual(occupied_by_interval(self.template, [self.day], resort_id=self.target.pk)[self.day,time(9),time(12)], 1)
        slots = [(previous_slot, self.resort_a.name, None), (target_slot, self.target.name, None)]
        self.assertEqual(len(checkout_booking_conflicts(self.tenant, slots, check_capacity=True)), 1)
        self.assertFalse(group_capacity_conflicts(self.group))

    def test_target_hold_rechecks_even_when_ordinary_capacity_rechecks_are_disabled(self):
        Coach.objects.filter(name__startswith=f'QA 基本教練 {self.target.pk}-').delete()  # this test builds a one-coach pool
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name':'QA'})
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={'booking_capacity_recheck_enabled':False})
        pool_coach = Coach.objects.create(client=self.tenant, name='唯一合格教練', languages=['zh'], availability_status='active')
        CoachResort.objects.create(coach=pool_coach, resort=self.target)
        CoachCourseLevel.objects.create(coach=pool_coach, course_type=self.template.course_type, ability_levels=['no_exp'], price_level='Lv1')
        expires = timezone.now() + timedelta(days=1)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus_a, created_by=self.superuser, expires_at=expires,
        )
        hold = StaffLinkCapacityHold.objects.create(
            client=self.tenant, staff_link=link, course_template=self.template, resort=self.resort_a, date=self.day,
            start_time=time(9), end_time=time(12), expires_at=expires,
        )
        draft = self.draft()
        preview = self.preview(draft)
        StaffLinkCapacityHold.objects.filter(pk=hold.pk).update(resort=self.target)
        self.assertEqual(self.confirm(draft, preview).status_code, 409)
        self.assert_unchanged()

    def test_destination_closure_rechecked_with_the_same_template_and_time(self):
        draft = self.draft()
        quote = self.preview(draft)
        BookingClosure.objects.create(
            client=self.tenant, resort=self.target, course_template=self.template,
            date_from=self.day, date_to=self.day,
        )
        self.assertEqual(self.confirm(draft, quote).status_code, 409)
        self.assert_unchanged()

    def test_scheduled_coach_conflict_after_quote_rolls_back_and_vehicle_is_manual(self):
        old_coach = self.coach(self.resort_a)
        new_coach = self.coach(self.target)
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=old_coach, status='manually_assigned')
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True)
        trip = VehicleTrip.objects.create(
            campus=self.campus_a, driver=old_coach, resort=self.resort_a, purpose='lesson', status='approved',
            starts_at=datetime.combine(self.day,time(8),JAPAN_TIME), ends_at=datetime.combine(self.day,time(13),JAPAN_TIME),
        )
        draft = self.draft()
        quote = self.preview(draft)
        move = quote['items'][0]['resort_change']
        self.assertEqual(move['coach_id'], new_coach.pk)
        self.assertEqual([row['id'] for row in move['vehicle']['trips']], [trip.pk])
        self.assertTrue(move['vehicle']['target_needs_vehicle'])
        self.assertEqual(self.confirm(draft, quote).status_code, 400)
        booking = self.competing_booking(self.resort_a, new_coach)
        self.assertEqual(self.confirm(draft, quote, resort_operations_reviewed=True).status_code, 409)
        self.assert_unchanged()
        self.assertEqual(self.reservation.preferred_coach_id, old_coach.pk)
        booking.delete()
        saved = self.confirm(draft, quote, resort_operations_reviewed=True)
        self.assertEqual(saved.status_code, 201, saved.data)
        trip.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual((trip.resort_id, trip.status), (self.resort_a.pk, 'approved'))
        self.assertEqual(self.reservation.preferred_coach_id, new_coach.pk)

    def test_resort_move_never_auto_picks_a_support_coach(self):
        CoachResort.objects.filter(resort=self.target).delete()
        old_coach = self.coach(self.resort_a)
        support = self.coach(self.target)
        Coach.objects.filter(pk=support.pk).update(is_support_coach=True)
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=old_coach, status='manually_assigned')
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True)
        draft = self.draft()
        blocked = self.api.post(self.url, draft, format='json')
        self.assertNotEqual(blocked.status_code, 200, blocked.data)
        own = self.coach(self.target)
        quote = self.preview(draft)
        self.assertEqual(quote['items'][0]['resort_change']['coach_id'], own.pk)

    def test_resort_move_without_an_employed_coach_explains_employment_dates(self):
        CoachResort.objects.filter(resort=self.target).delete()
        original = self.coach(self.resort_a)
        candidate = self.coach(self.target)
        Coach.objects.filter(pk=candidate.pk).update(employment_end=self.day - timedelta(days=1))
        Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=original, status='manually_assigned')
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True)

        response = self.api.post(self.url, self.draft(), format='json')
        self.assertNotEqual(response.status_code, 200, response.data)
        self.assertIn('到離職日期', str(response.data))

    def test_location_only_resigns_and_rechecks_without_bypassing_identity_guard(self):
        MemberDetail.objects.filter(pk=self.member.pk).update(
            insurance_data={'id_number':'QA-LEGACY'}, waiver_signature='QA', insurance_processing_status='insured',
            insurance_premium_amount=300, insurance_premium_currency='JPY',
        )
        draft = self.draft()
        quote = self.preview(draft)
        item = quote['items'][0]
        self.assertTrue(item['course_documents_changed'])
        self.assertEqual((item['waiver_resign_count'], item['insurance_recheck_count']), (1,1))
        self.assertEqual(self.confirm(draft, quote).status_code, 201)
        self.member.refresh_from_db()
        self.assertTrue(self.member.waiver_resign_required)
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        archive = self.member.course_document_revisions.get().snapshot
        self.assertEqual(archive['insurance_premium_amount'], '300.00')
        self.assertEqual(archive['previous_courses'][0]['resort_id'], self.resort_a.pk)
        self.assertEqual(archive['new_courses'][0]['resort_id'], self.target.pk)
        detail = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        self.assertEqual(self.api.post(detail+'complete/', {'field':'insurance'}, format='json').status_code, 409)
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name':'QA'})
        ModuleSetting.objects.create(client=self.tenant, module=module,
                                     settings={'insurance_ledger_enabled':True, 'insurance_ledger_currency':'JPY'})
        stamp = self.member.insurance_processing_updated_at.isoformat()
        for data in (premium_data(None, status='insured', expected=stamp, confirm_insured=True),
                     premium_data('5', expected=stamp)):
            self.assertEqual(self.api.post(detail+'processing/', data, format='json').status_code, 400)
        self.assertFalse(InsuranceLedgerEntry.objects.exists())

    def test_unpaid_review_and_equipment_slot_use_target_configuration(self):
        Payment.objects.create(reservation_group=self.group, status='unpaid')
        EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA 舊裝備時段')
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.target, label='QA 新裝備時段')
        ResortFee.objects.create(resort=self.target, fee_type='equipment_1to3', price=500)
        draft = self.draft(equipment='purchaseAssistanceTime', equipment_assistance_time_slot_id=slot.pk, reprice_resort=True)
        quote = self.preview(draft)
        self.assertTrue(quote['payment_review_required'])
        self.assertEqual(self.confirm(draft, quote).status_code, 400)
        self.assertEqual(self.confirm(draft, quote, resort_operations_reviewed=True).status_code, 201)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.equipment_assistance_time_slot_id, slot.pk)
        self.assertTrue(self.reservation.need_equipment)

    def test_ineligible_with_prior_premium_keeps_ledger_and_respects_paused_guard(self):
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='JPY')
        append_entry(account, Kind.OPENING, Decimal('500'), self.superuser)
        entry = append_entry(account, Kind.DEDUCTION, Decimal('300'), self.superuser, member=self.member)
        MemberDetail.objects.filter(pk=self.member.pk).update(
            insurance_processing_status='ineligible', insurance_premium_amount=300,
            insurance_premium_currency='JPY', insurance_premium_ledger_key=entry.idempotency_key,
        )
        draft = self.draft()
        quote = self.preview(draft)
        self.assertEqual(self.confirm(draft, quote).status_code, 400)
        self.assert_unchanged()
        self.assertFalse(self.member.course_document_revisions.exists())
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name':'QA'})
        ModuleSetting.objects.create(client=self.tenant, module=module,
                                     settings={'insurance_ledger_enabled':True, 'insurance_ledger_currency':'JPY'})
        self.assertEqual(self.confirm(draft, self.preview(draft)).status_code, 201)
        self.member.refresh_from_db()
        account.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertEqual(self.member.course_document_revisions.get().snapshot['insurance_premium_ledger_key'],
                         str(entry.idempotency_key))
        self.assertEqual((account.balance, account.entries.count()), (Decimal('200'), 2))
