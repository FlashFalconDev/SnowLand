import uuid
from datetime import date, timedelta
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import signing
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendments as fixtures
from Client.tests_insurance_rollout_settings import set_minor_insurance_rollout
from Resorts.models import EquipmentAssistanceTimeSlot, EquipmentPricingTier, PaymentAccount, ResortFee, Resorts
from booking.assessment import COACH_DRAFT_KEY
from booking.currency import settlement_summary
from booking.models import Booking, BookingClosure, CancellationRequest, CourseEvaluation, MemberDetail, OrderAmendment, Payment, Reservation, ReservationGroup
from booking.operations import record_order_revision
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coach.payroll import specified_payroll_fee
from Coursekit.models import CoursePricing, CourseTemplate, SeasonSetting


class OrderAmendmentConfirmTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentQuoteTests.setUp(self)
        self.payment=Payment.objects.create(reservation_group=self.group,user=self.manager,status='paid')
        self.bank=PaymentAccount.objects.create(client=self.tenant,name='QA收款',bank_name='QA銀行',account_number='QA-12345',account_holder='QA戶名',is_default=True)
        self.url_confirm=self.url.replace('amendment-quote/','amendment-confirm/')

    def body(self, **changes):
        draft=fixtures.OrderAmendmentQuoteTests.draft(self,**changes)
        people=draft['changes'][0]['number_of_people']
        draft['changes'][0]['ability_level_counts']={'no_exp':people}
        preview=self.api.post(self.url,draft,format='json')
        self.assertEqual(preview.status_code,200,getattr(preview,'data',None))
        return {**draft,'quote_token':preview.data['data']['quote_token'],'request_key':str(uuid.uuid4()),'reason':'QA客人要求修改','confirmed':True}

    def designation_backfill_draft(self, amount=1100, **changes):
        original = self.make_designation_coach('QA原指定')
        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = original
        self.reservation.save()
        self.booking.course_template = self.template
        self.booking.fee_snapshot = {'course': 10000, 'coach': 0, 'coach_fee_known': False}
        self.booking.save()
        self.payment.DataJSON = {'amount': 9500, 'import_fingerprint': 'qa-original-fee'}
        self.payment.save(update_fields=['DataJSON'])
        return fixtures.OrderAmendmentQuoteTests.draft(
            self, **{'number_of_people': 1, 'equipment': self.reservation.equipment,
                     'is_preferred_coach': True, 'preferred_coach_id': original.pk,
                     'original_coach_fee': {'amount': amount, 'reason': '核對 QA 原收據'},
                     **changes},
        )

    def make_designation_coach(self, name):
        coach = Coach.objects.create(client=self.tenant, name=name, languages=['zh'], customer_selectable=True)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type,
                                       price_level='Lv1', ability_levels=['no_exp'])
        return coach

    def test_backfill_then_reprice_uses_verified_original_fee_and_preserves_receipt(self):
        next_coach = self.make_designation_coach('QA新指定')
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=700)
        draft = self.designation_backfill_draft(preferred_coach_id=next_coach.pk)
        change = draft['changes'][0]
        change['courses'][0].update(start_time='10:00', end_time='13:00')
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (9500, 9500, 0))
        self.assertEqual(quote['items'][0]['original_coach_fee']['course_fee'], 8900)
        self.booking.refresh_from_db()
        self.assertFalse(self.booking.fee_snapshot['coach_fee_known'])
        self.assertFalse(self.group.amendments.exists())

        body = self.confirm_body(draft, quote)
        changed = {**change, 'original_coach_fee': {'amount': 0, 'reason': '不同原據'}}
        self.assertEqual(self.api.post(self.url_confirm, {**body, 'changes': [changed]}, format='json').status_code, 409)
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['order']['id'], self.group.pk)
        audit, = response.data['data']['original_coach_fee_backfills']
        self.assertEqual((audit['amount'], audit['reason'], audit['actor_id']), (1100, '核對 QA 原收據', self.superuser.pk))
        self.assertEqual(audit['lessons'], [{'booking_id': self.booking.pk, 'course_fee': 8900, 'coach_fee': 1100}])
        self.assertEqual(self.group.amendments.get().before_snapshot['original_coach_fee_backfills'], [audit])
        saved_versions = self.group.revisions.count()
        duplicate = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.data['data']['duplicate'])
        self.assertEqual(self.group.revisions.count(), saved_versions)
        self.assertEqual(self.group.amendments.count(), 1)
        self.assertEqual(self.api.post(self.url, draft, format='json').status_code, 400)

        # A later amendment uses the saved basis even though the first amendment switched coaches.
        third_coach = self.make_designation_coach('QA第二次指定')
        change.pop('original_coach_fee')
        change.update(preferred_coach_id=third_coach.pk, reprice_coach_fee=True)
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual(quote['items'][0]['coach_fee_change'], {
            'previous_fee': 1100, 'new_fee': 700, 'difference_amount': -400,
        })
        response = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee,
                          self.reservation.payment_amount), (8900, 700, 9100))
        self.assertEqual(self.booking.fee_snapshot, {'course': 8900, 'coach': 700, 'coach_fee_known': True})
        self.assertEqual(self.payment.DataJSON['amount'], 9500)

    def test_time_and_designation_reprice_uses_native_difference_and_keeps_included_assistance(self):
        next_coach = self.make_designation_coach('QA新指定')
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=700)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助', lesson_duration='half_day')
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.equipment_assistance_time_slot = slot
        self.reservation.addon_fee = 1500
        draft = self.designation_backfill_draft(preferred_coach_id=next_coach.pk, reprice_coach_fee=True,
                                                equipment_assistance_time_slot_id=slot.pk)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        self.group.currency_snapshot = {'currency': 'JPY', 'rate': '4.5'}
        self.group.save(update_fields=['currency_snapshot'])
        receipt = {**settlement_summary(self.group, base_amount=10800), 'confirmed_at': timezone.now().isoformat()}
        self.payment.DataJSON = {**self.payment.DataJSON, 'settlement': receipt}
        self.payment.save(update_fields=['DataJSON'])
        # Legacy stored payable predates the current course/discount total.
        Reservation.objects.filter(pk=self.reservation.pk).update(payment_amount=10800)
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertTrue(quote['items'][0]['addon_already_included'])
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (10800, 10400, -400))
        self.assertEqual(quote['settlement']['difference_amount'], -1800)
        response = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual((self.reservation.payment_amount, self.reservation.equipment_rental_fee), (10400, 0))
        self.assertEqual(self.payment.DataJSON['settlement'], receipt)
        self.assertEqual(response.data['data']['settlement']['balance_amount'], -1800)

    def test_backfill_missing_basis_is_preview_only_and_known_zero_cannot_be_overwritten(self):
        draft = self.designation_backfill_draft(amount=0)
        # A conflicting original split cannot support a supplement, even when the claimed fee is zero.
        Booking.objects.filter(pk=self.booking.pk).update(fee_snapshot={'course': 9999, 'coach': 0, 'coach_fee_known': False})
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertIsNone(quote['quote_token'])
        self.assertIn('核對原單', quote['items'][0]['fee_review_blocker'])
        response = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(self.group.revisions.exists())

        Booking.objects.filter(pk=self.booking.pk).update(fee_snapshot={'course': 10000, 'coach': 0, 'coach_fee_known': True})
        self.assertEqual(self.api.post(self.url, draft, format='json').status_code, 400)
        draft['changes'][0].pop('original_coach_fee')
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['items'][0]['coach_fee'], 0)

    def test_zero_backfill_uses_post_and_csrf_and_is_known_on_second_amendment(self):
        draft = self.designation_backfill_draft(amount=0)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        body = self.confirm_body(draft, preview.data['data'])
        api = APIClient(enforce_csrf_checks=True)
        api.force_login(self.superuser)
        self.assertEqual(api.get(self.url_confirm).status_code, 405)
        self.assertEqual(api.post(self.url_confirm, body, format='json').status_code, 403)
        self.assertFalse(self.group.amendments.exists())

        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['original_coach_fee_backfills'][0]['amount'], 0)
        options = self.api.get(self.url.replace('amendment-quote/', 'amendment-options/'))
        self.assertTrue(options.data['data']['items'][0]['coach_fee_known'])
        self.assertTrue(options.data['data']['items'][0]['can_charge_original_zero_coach_fee'])
        self.assertEqual(self.api.post(self.url, draft, format='json').status_code, 400)
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=700)
        change = draft['changes'][0]
        del change['original_coach_fee']
        change['charge_original_zero_coach_fee'] = True
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['items'][0]['coach_fee'], quote['difference_amount']), (700, 700))
        confirmed = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
        self.assertEqual(confirmed.status_code, 201, confirmed.data)

    def historical_price_draft(self):
        coach = Coach.objects.create(client=self.tenant, name='QA教練', languages=['zh'], customer_selectable=True)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.reservation.course_type,
            price_level='Lv1', ability_levels=['no_exp'])
        self.coach_fee = ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=700)
        self.reservation.course_fee = 22400
        self.reservation.language_fee = 215
        self.reservation.equipment_rental_fee = 300
        self.reservation.discount_amount = 1000
        self.reservation.discount_name = 'QA歷史折抵'
        self.reservation.save()
        self.booking.fee_snapshot = {'course': 12000, 'coach': 0}
        self.booking.course_name = 'QA歷史課程名稱'
        self.booking.save()
        second_day = self.day + timedelta(days=1)
        self.second_booking = Booking.objects.create(reservation=self.reservation, course_template=self.template,
            date=second_day, start_time='09:00', end_time='12:00', fee_snapshot={'course': 10400, 'coach': 0})
        self.pricing.base_price_off_peak = 8700
        self.pricing.peak_season_surcharge = 115
        self.pricing.save()
        SeasonSetting.objects.create(name='QA旺季', season_type='peak', start_date=second_day, end_date=second_day)
        self.payment.DataJSON = {'amount': 20915}
        self.payment.save()
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment=self.reservation.equipment,
            is_preferred_coach=True, preferred_coach_id=coach.pk)
        draft['changes'][0]['courses'].append({**draft['changes'][0]['courses'][0],
            'booking_id': self.second_booking.pk, 'date': str(second_day)})
        return draft

    def confirm_body(self, draft, quote):
        return {**draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid.uuid4()),
            'reason': 'QA客人指定教練', 'confirmed': True}

    def test_imported_photography_time_and_equally_priced_template_keep_original_price_on_confirm(self):
        draft = fixtures.OrderAmendmentQuoteTests.photography_draft(self, switch_template=True)
        self.payment.DataJSON = {'amount': 12000, 'import_fingerprint': 'qa-photo'}
        self.payment.save(update_fields=['DataJSON'])
        snapshot = self.booking.fee_snapshot
        target = CourseTemplate.objects.get(pk=draft['changes'][0]['courses'][0]['template_id'])

        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        item = quote['items'][0]
        self.assertEqual((item['price_mode'], item['new_amount'], quote['difference_amount']), ('preserve', 12000, 0))
        self.assertFalse(item['price_basis_changed'])
        self.assertEqual(item['courses'][0]['fee_snapshot'], snapshot)

        body = {**self.confirm_body(draft, quote), 'reason': 'QA攝影換時段'}
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        amendment = self.group.amendments.get()
        self.assertEqual((amendment.status, amendment.difference_amount, amendment.balance_amount), ('no_difference', 0, 0))
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.payment_amount), (12000, 12000))
        self.assertEqual(self.reservation.course_type_id, target.course_type_id)
        self.assertEqual(self.reservation.course_template_id, target.pk)
        self.assertEqual(self.booking.course_template_id, target.pk)
        self.assertEqual(self.booking.course_type, target.course_type.name)
        self.assertEqual((str(self.booking.start_time), str(self.booking.end_time)), ('12:00:00', '13:00:00'))
        self.assertEqual(self.booking.fee_snapshot, snapshot)

    def test_saving_only_a_new_time_keeps_the_stored_payable_even_if_fee_fields_differ(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(payment_amount=9000)
        draft = fixtures.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment,
        )
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')

        self.confirm_fee_change(draft, 9000, 0, 'QA改時間')
        self.booking.refresh_from_db()
        self.assertEqual(str(self.booking.start_time), '10:00:00')
        self.assertEqual(self.reservation.course_fee, 10000)

    def test_time_only_rescheduling_restores_stored_prices_before_assignment(self):
        original_payable, original_total = 9000, 9900
        Reservation.objects.filter(pk=self.reservation.pk).update(payment_amount=original_payable, total_fee=original_total)
        coach = Coach.objects.create(client=self.tenant, name='QA排課教練', languages=['zh'], auto_assignment_enabled=True)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.reservation.course_type,
            price_level='Lv1', ability_levels=['no_exp'])
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment=self.reservation.equipment)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')

        save_booking = Booking.save

        def save_booking_with_fee_recalculation(booking, *args, **kwargs):
            save_booking(booking, *args, **kwargs)
            if kwargs.get('update_fields') is None:
                # Simulate a recalculation after saving the new time and before the scheduler reads the fees.
                Reservation.objects.get(pk=booking.reservation_id).save()

        with patch.object(Booking, 'save', autospec=True, side_effect=save_booking_with_fee_recalculation):
            self.confirm_fee_change(draft, original_payable, 0, 'QA只改時間並排課', reschedule=True)
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.payment_amount, self.reservation.total_fee), (original_payable, original_total))
        self.assertEqual(self.reservation.preferred_coach_id, coach.pk)
        self.assertTrue(self.booking.is_scheduled)
        self.assertEqual(str(self.booking.start_time), '10:00:00')

    def test_time_only_preserves_pending_topup_before_and_after_report(self):
        revision = record_order_revision(self.group, user=self.superuser)
        outstanding = OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid.uuid4(),
            previous_total=8500, new_total=9500, difference_amount=1000, balance_amount=1000, status='topup_due',
            bank_snapshot={'bank_name': 'QA原銀行', 'account_number': 'QA-9000', 'account_holder': 'QA原戶名'})
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment=self.reservation.equipment)
        expected_balance = [{'amount': 1000, 'currency': 'TWD'}]
        payment_before = Payment.objects.filter(pk=self.payment.pk).values().get()

        for status, reference, start, end in (
            ('topup_due', '', '10:00', '13:00'), ('topup_reported', '12345', '11:00', '14:00'),
        ):
            with self.subTest(status=status):
                OrderAmendment.objects.filter(pk=outstanding.pk).update(status=status, topup_reference=reference)
                balance_before = OrderAmendment.objects.filter(pk=outstanding.pk).values().get()
                draft['changes'][0]['courses'][0].update(start_time=start, end_time=end)
                preview = self.api.post(self.url, draft, format='json')
                self.assertEqual(preview.status_code, 200, preview.data)
                quote = preview.data['data']
                self.assertEqual((quote['items'][0]['price_mode'], quote['difference_amount']), ('preserve', 0))
                self.assertEqual(quote['preserved_balances'], expected_balance)

                response = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
                self.assertEqual(response.status_code, 201, response.data)
                saved = response.data['data']
                self.assertEqual((saved['status'], saved['difference_amount'], saved['balance_amount']), ('no_difference', 0, 0))
                self.assertEqual(saved['preserved_balances'], expected_balance)
                self.assertEqual(OrderAmendment.objects.filter(pk=outstanding.pk).values().get(), balance_before)
                self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), payment_before)
                self.booking.refresh_from_db()
                self.assertEqual(str(self.booking.start_time), f'{start}:00')

    def negotiated_refund_draft(self, amount):
        target = Resorts.objects.create(client=self.tenant, name='qa-destination', display_name='QA雪場')
        self.campus_a.resorts.add(target)
        self.template.resorts.add(target)
        pricing = CoursePricing.objects.create(
            resort=target, base_price_off_peak=13000, peak_season_surcharge=0, additional_person_fee=0, max_capacity=4,
        )
        pricing.templates.add(self.template)
        coach = Coach.objects.create(client=self.tenant, name='QA教練', languages=['zh'], customer_selectable=True)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=target)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type, ability_levels=['no_exp'])
        receipt = {**settlement_summary(self.group, base_amount=9500), 'confirmed_at': timezone.now().isoformat()}
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'settlement': receipt})
        return fixtures.OrderAmendmentQuoteTests.draft(
            self, resort_id=target.pk, number_of_people=1, equipment=None,
            negotiated_difference={'amount': amount, 'reason': 'QA 內部原因'},
        )

    def test_negotiated_quote_binds_amount_and_exact_reason_and_rechecks_receipt_in_confirm(self):
        draft = self.negotiated_refund_draft(-3000)
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        body = self.confirm_body(draft, preview.data['data'])
        change = draft['changes'][0]
        for override in ({'amount': -4000}, {'reason': 'QA 不同原因'}, {'reason': 'QA 內部原因 '}):
            with self.subTest(override=override):
                updated = {**change, 'negotiated_difference': {**change['negotiated_difference'], **override}}
                refused = self.api.post(self.url_confirm, {**body, 'changes': [updated]}, format='json')
                self.assertEqual(refused.status_code, 409, refused.data)

        # A receipt source can change without writing a new payment version.
        receipt = {**settlement_summary(self.group, base_amount=2000), 'confirmed_at': timezone.now().isoformat()}
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'settlement': receipt})
        for url, payload in ((self.url, draft), (self.url_confirm, body)):
            exceeded = self.api.post(url, payload, format='json')
            self.assertEqual(exceeded.status_code, 400, exceeded.data)
            self.assertIn('超過可確認的實收餘額', str(exceeded.data))
        self.assertFalse(self.group.amendments.exists())
        self.assertFalse(self.group.revisions.exists())

    def test_imported_addon_fee_without_assistance_evidence_confirm_charges_assistance(self):
        EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=2, price=350)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助', lesson_duration='half_day')
        self.reservation.addon_fee = 1200
        self.reservation.save()
        self.payment.DataJSON = {'amount': self.reservation.payment_amount, 'import_fingerprint': 'qa-addon'}
        self.payment.save(update_fields=['DataJSON'])
        before = self.reservation.payment_amount
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment='purchaseAssistanceTime')
        draft['changes'][0]['equipment_assistance_time_slot_id'] = slot.pk
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertFalse(quote['items'][0]['addon_already_included'])
        self.assertEqual(quote['difference_amount'], 350)
        response = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        amendment = self.group.amendments.get()
        self.assertNotEqual(amendment.status, 'no_difference')
        self.assertEqual(amendment.difference_amount, 350)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.equipment, self.reservation.need_equipment, self.reservation.equipment_rental_fee,
                          self.reservation.addon_fee), ('purchaseAssistanceTime', True, 350, 1200))
        self.assertEqual(self.reservation.payment_amount, before + 350)

    def imported_assistance_coverage_draft(self):
        EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=2, price=1200)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA 原服務', lesson_duration='half_day')
        self.reservation.addon_fee = 1200
        self.reservation.save()
        self.payment.DataJSON = {'amount': self.reservation.payment_amount, 'import_fingerprint': 'qa-original-bundle'}
        self.payment.save(update_fields=['DataJSON'])
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment='purchaseAssistanceTime')
        change = draft['changes'][0]
        change['equipment_assistance_time_slot_id'] = slot.pk
        change['original_equipment_coverage'] = {'booking_id': self.booking.pk, 'slot_id': slot.pk,
            'reference': 'QA-原收據', 'reason': '原加購含這一段協助'}
        return draft

    def test_verified_imported_assistance_marks_one_service_without_rebilling(self):
        draft = self.imported_assistance_coverage_draft()
        change = draft['changes'][0]
        mark = change['original_equipment_coverage']
        self.reservation.discount_amount = 500
        self.reservation.save()
        self.payment.DataJSON['amount'] = self.reservation.payment_amount
        self.payment.save(update_fields=['DataJSON'])
        payments = list(Payment.all_objects.filter(reservation_group=self.group).values())
        original = self.reservation.payment_amount
        without_mark = {key: value for key, value in change.items() if key != 'original_equipment_coverage'}
        preview = self.api.post(self.url, {'changes': [without_mark]}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        baseline = preview.data['data']
        self.assertEqual((baseline['difference_amount'], baseline['items'][0]['addon_fee'],
                          baseline['items'][0]['equipment_fee']), (1200, 1200, 1200))
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        self.assertEqual((quote['difference_amount'], quote['items'][0]['addon_fee'],
                          quote['items'][0]['equipment_fee']), (0, 1200, 0))
        self.assertFalse(self.group.amendments.exists())
        body = self.confirm_body(draft, quote)
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        amendment = self.group.amendments.get()
        recorded, = amendment.before_snapshot['original_equipment_coverages']
        self.assertEqual((recorded['reference'], recorded['reason'], recorded['actor_id']),
                         (mark['reference'], mark['reason'], self.superuser.pk))
        self.assertEqual(amendment.status, 'no_difference')
        self.assertEqual(list(Payment.all_objects.filter(reservation_group=self.group).values()), payments)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.payment_amount, self.reservation.addon_fee,
                          self.reservation.equipment_rental_fee, self.reservation.discount_amount), (original, 1200, 0, 500))
        self.booking.refresh_from_db()
        charge, = [entry for entry in self.booking.one_time_charge_allocations if entry['kind'] == 'assistance']
        self.assertEqual((charge['amount'], charge['included_addon']), (0, 1200))
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 200)
        self.assertEqual(self.group.amendments.count(), 1)

    def save_coverage_change(self, draft, *, equipment_fee=0, difference=0, **confirm_fields):
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['items'][0]['equipment_fee'], quote['difference_amount']),
                         (equipment_fee, difference))
        response = self.api.post(self.url_confirm, {**self.confirm_body(draft, quote), **confirm_fields}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.reservation.refresh_from_db()

    def mark_assistance_for_later_change(self):
        draft = self.imported_assistance_coverage_draft()
        Booking.objects.filter(pk=self.booking.pk).update(
            course_template=self.template, fee_snapshot={'course': 10000, 'coach': 0, 'coach_fee_known': True, 'addon': 1200},
        )
        self.save_coverage_change(draft)
        draft['changes'][0].pop('original_equipment_coverage')
        return draft, self.covered_assistance_key(draft['changes'][0]['equipment_assistance_time_slot_id'])

    def covered_assistance_key(self, slot_id):
        from booking.one_time_charges import recorded_equipment
        (booking_id, charge), = recorded_equipment(self.reservation.bookings.live())
        self.assertEqual((booking_id, charge['amount'], charge['included_addon'],
                          charge['service']['equipment_assistance_time_slot_id']),
                         (self.booking.pk, 0, 1200, slot_id))
        return charge['key']

    def test_covered_assistance_keeps_its_charge_when_only_service_slot_changes(self):
        draft, key = self.mark_assistance_for_later_change()
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA 前一天服務',
            lesson_duration='half_day', session_period='morning', day_type='previous_day')
        draft['changes'][0]['equipment_assistance_time_slot_id'] = slot.pk
        self.save_coverage_change(draft)
        self.assertEqual(self.covered_assistance_key(slot.pk), key)

    def test_covered_assistance_keeps_its_charge_when_lesson_moves_to_afternoon(self):
        draft, key = self.mark_assistance_for_later_change()
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA 下午服務',
            lesson_duration='half_day', session_period='afternoon')
        change = draft['changes'][0]
        change['equipment_assistance_time_slot_id'] = slot.pk
        change['courses'][0].update(start_time='14:00', end_time='17:00')
        self.save_coverage_change(draft)
        self.assertEqual(self.covered_assistance_key(slot.pk), key)

    def test_covered_assistance_keeps_its_charge_when_resort_is_repriced(self):
        from booking.tests_pricing_modes import add_pool_coaches

        draft, key = self.mark_assistance_for_later_change()
        target = Resorts.objects.create(client=self.tenant, name='qa-bundle-target', display_name='QA 另一雪場')
        self.campus_a.resorts.add(target)
        self.template.resorts.add(target)
        for coach in add_pool_coaches(self.tenant, target, self.template.course_type):
            coach.campuses.add(self.campus_a)
        pricing = CoursePricing.objects.create(resort=target, base_price_off_peak=14000, peak_season_surcharge=0,
                                               additional_person_fee=0, max_capacity=4)
        pricing.templates.add(self.template)
        EquipmentPricingTier.objects.create(resort=target, min_people=1, max_people=2, price=1200)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=target, label='QA 新雪場協助', lesson_duration='half_day')
        draft['changes'][0].update(resort_id=target.pk, reprice_resort=True, equipment_assistance_time_slot_id=slot.pk)
        self.save_coverage_change(draft, difference=4000, resort_operations_reviewed=True)
        self.assertEqual(self.reservation.resort_id, target.pk)
        self.assertEqual(self.covered_assistance_key(slot.pk), key)

    def merge_another_addon_into_covered_assistance(self):
        from API.order_group_merge import merge_reservations

        draft, key = self.mark_assistance_for_later_change()
        source = Reservation.objects.create(
            group=self.group, resort=self.resort_a, course_type=self.template.course_type,
            course_template=self.template, number_of_people=1, language='zh', course_fee=10000, addon_fee=300,
        )
        second = Booking.objects.create(reservation=source, course_template=self.template, date=self.day + timedelta(days=1),
            start_time='09:00', end_time='12:00', fee_snapshot={'course': 10000, 'coach': 0, 'addon': 300})
        merge_reservations(tenant=self.tenant, user=self.superuser, group_id=self.group.pk,
                           source_id=source.pk, target_id=self.reservation.pk)
        change = draft['changes'][0]
        change['courses'].append({'booking_id': second.pk, 'template_id': self.template.pk,
                                  'date': str(self.day + timedelta(days=2)), 'start_time': '09:00', 'end_time': '12:00'})
        return draft, key

    def test_covered_assistance_survives_merge_with_an_independent_addon_then_date_edit(self):
        draft, key = self.merge_another_addon_into_covered_assistance()
        self.save_coverage_change(draft)
        self.assertEqual(self.reservation.addon_fee, 1500)
        self.assertEqual(self.covered_assistance_key(draft['changes'][0]['equipment_assistance_time_slot_id']), key)

    def test_removing_the_covered_lesson_explains_how_to_move_assistance_to_another_day(self):
        draft, _ = self.merge_another_addon_into_covered_assistance()
        change = draft['changes'][0]
        change['courses'].pop(0)
        change['removed_booking_ids'] = [self.booking.pk]
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('先退協助、拿掉那堂、再改標另一堂', str(response.data))

    def test_covered_assistance_unchanged_save_keeps_zero_balance_and_original_key(self):
        draft, key = self.mark_assistance_for_later_change()
        self.save_coverage_change(draft)
        self.assertEqual(self.covered_assistance_key(draft['changes'][0]['equipment_assistance_time_slot_id']), key)

    def test_cancelling_covered_assistance_keeps_addon_but_a_new_purchase_can_be_charged(self):
        from booking.one_time_charges import recorded_equipment

        draft, _ = self.mark_assistance_for_later_change()
        change = draft['changes'][0]
        slot_id = change['equipment_assistance_time_slot_id']
        change.update(equipment='ownWithoutAssistance', equipment_assistance_time_slot_id=None)
        self.save_coverage_change(draft)
        self.assertEqual(self.reservation.addon_fee, 1200)
        self.assertEqual(recorded_equipment(self.reservation.bookings.live()), [])
        change.update(equipment='purchaseAssistanceTime', equipment_assistance_time_slot_id=slot_id)
        self.save_coverage_change(draft, equipment_fee=1200, difference=1200)
        self.assertEqual((self.reservation.addon_fee, self.reservation.equipment_rental_fee), (1200, 1200))

    def test_revision_shows_equipment_coverage_evidence_only_to_authorised_staff(self):
        from Control.models import TenantStaffMembership

        draft, _ = self.mark_assistance_for_later_change()
        mark_amendment = self.group.amendments.get()
        order_url = self.url.replace('amendment-quote/', '')
        detail = self.api.get(order_url)
        versions = self.api.get(order_url + 'revisions/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(versions.status_code, 200, versions.data)
        expected = [{'booking_id': self.booking.pk, 'reference': 'QA-原收據', 'reason': '原加購含這一段協助'}]
        for rows in (detail.data['data']['revisions'], versions.data['data']['list']):
            revision = next(row for row in rows if row['id'] == mark_amendment.revision_id)
            self.assertEqual(revision['snapshot'].get('original_equipment_coverages'), expected)

        user = User.objects.create_user('qa-readonly-bundle-history')
        TenantStaffMembership.objects.create(client=self.tenant, user=user, role='assistant', is_manager=True,
            all_campuses=True, admin_permissions=['order_view', 'order_edit'])
        self.api.force_authenticate(user)
        for url in (order_url, order_url + 'revisions/'):
            denied = self.api.get(url)
            self.assertEqual(denied.status_code, 200, denied.data)
            self.assertNotIn('原加購含這一段協助', str(denied.data))
            self.assertNotIn('QA-原收據', str(denied.data))

    def test_imported_assistance_requires_permission_evidence_and_confirm_rechecks(self):
        from Control.models import TenantStaffMembership

        draft = self.imported_assistance_coverage_draft()
        change = draft['changes'][0]
        mark = change['original_equipment_coverage']
        for delta in ({'reference': ' '}, {'reason': ''}, {'booking_id': self.booking.pk + 999},
                      {'slot_id': mark['slot_id'] + 999}):
            with self.subTest(delta=delta):
                forged = {**change, 'original_equipment_coverage': {**mark, **delta}}
                self.assertEqual(self.api.post(self.url, {'changes': [forged]}, format='json').status_code, 400)
        operator = User.objects.create_user('qa-bundle-order-only')
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=operator, role='assistant',
            is_manager=True, all_campuses=False, admin_permissions=['order_view', 'order_edit'])
        membership.campuses.add(self.campus_a)
        api = APIClient()
        api.force_authenticate(operator)
        self.assertEqual(api.post(self.url, draft, format='json').status_code, 403)
        options = api.get(self.url.replace('amendment-quote/', 'amendment-options/'))
        self.assertEqual(options.status_code, 200, options.data)
        self.assertNotIn('original_equipment_coverage', str(options.data))
        membership.admin_permissions = ['order_view', 'order_edit', 'order_payments']
        membership.save(update_fields=['admin_permissions'])
        preview = api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        body = self.confirm_body(draft, preview.data['data'])
        membership.admin_permissions = ['order_view', 'order_edit']
        membership.save(update_fields=['admin_permissions'])
        self.assertEqual(api.post(self.url_confirm, body, format='json').status_code, 403)
        self.assertFalse(self.group.amendments.exists())

    def test_imported_assistance_does_not_hide_previously_charged_and_discounted_equipment(self):
        draft = self.imported_assistance_coverage_draft()
        self.reservation.equipment_rental_fee = 1200
        self.reservation.discount_amount = 1200
        self.reservation.save()
        before = self.reservation.payment_amount
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('差額回報與核對', str(response.data))
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.payment_amount, self.reservation.discount_amount), (before, 1200))
        self.assertFalse(self.group.amendments.exists())

    def test_imported_assistance_confirm_rechecks_the_original_import_evidence(self):
        draft = self.imported_assistance_coverage_draft()
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        body = self.confirm_body(draft, preview.data['data'])
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'amount': self.reservation.payment_amount})
        rejected = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertFalse(self.group.amendments.exists())

    def test_negotiated_legacy_refund_checks_settled_balance_and_whole_cancellation_requires_review(self):
        draft = self.negotiated_refund_draft(-3000)
        order_url = self.url.removesuffix('amendment-quote/')
        balance_url = order_url + 'amendment-balances/'
        revision = record_order_revision(self.group)
        prior = OrderAmendment.objects.create(
            group=self.group, revision=revision, request_key=uuid.uuid4(), previous_total=9500,
            new_total=2900, difference_amount=-6600, balance_amount=-6600, status='settled', settled_at=timezone.now(),
        )
        too_much = self.api.post(self.url, draft, format='json')
        self.assertEqual(too_much.status_code, 400, too_much.data)
        self.assertIn('超過可確認的實收餘額', str(too_much.data))
        prior.delete()
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        body = self.confirm_body(draft, preview.data['data'])
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 400)
        saved = self.api.post(self.url_confirm, {**body, 'resort_operations_reviewed': True}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        row = self.group.amendments.get()
        member = APIClient()
        member.force_authenticate(self.manager)
        bank = {'bank_name': 'QA銀行', 'account_number': 'QA-REFUND', 'account_holder': 'QA會員'}
        sent = member.post(f'/booking/snowland/api/member-amendments/{self.group.pk}/', {
            'amendment_id': row.pk, 'action': 'refund_account', 'request_key': str(uuid.uuid4()),
            'expected_updated_at': row.updated_at.isoformat(), 'bank': bank,
        }, format='json')
        self.assertEqual(sent.status_code, 200, sent.data)
        row.refresh_from_db()
        body = {'amendment_id': row.pk, 'action': 'confirm_refund', 'request_key': str(uuid.uuid4()),
                'expected_updated_at': row.updated_at.isoformat(), 'confirmed': True, 'note': 'QA核對退款'}
        original = Payment.objects.get(pk=self.payment.pk).DataJSON
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={})
        refused = self.api.post(balance_url, body, format='json')
        self.assertEqual(refused.status_code, 409, refused.data)
        self.assertIn('超過可確認的實收餘額', str(refused.data))
        row.refresh_from_db()
        self.assertEqual(row.status, 'refund_due')
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON=original)
        settled = self.api.post(balance_url, body, format='json')
        self.assertEqual(settled.status_code, 200, settled.data)
        self.assertEqual(settled.data['data']['status'], 'settled')

        refund_preview = self.api.get(order_url + 'refund-preview/').data['data']
        self.assertTrue(refund_preview['requires_cash_review'])
        self.assertTrue(refund_preview['has_settled_resort_negotiations'])
        self.assertIsNone(refund_preview['refund_amount'])
        requested = self.api.post(order_url + 'cancel/', {'reason': 'schedule', 'refund_bank': bank}, format='json')
        self.assertEqual(requested.status_code, 200, requested.data)
        cancellation = CancellationRequest.objects.get(group=self.group)
        self.assertTrue(cancellation.requires_cash_review)
        self.assertEqual(cancellation.cash_review_snapshot['settled_resort_negotiations'], [
            {'id': row.pk, 'balance_amount': -3000},
        ])
        process_url = f'/api/admin/snowland/cancellations/{cancellation.pk}/process/'
        review = {'status': 'approved', 'actual_received_amount': 6500, 'cash_review_note': 'QA核對實收',
                  'confirmed_received': True}
        self.assertEqual(self.api.post(process_url, {**review, 'refund_amount': 6501}, format='json').status_code, 400)
        self.assertEqual(self.api.post(process_url, {**review, 'refund_amount': 6500}, format='json').status_code, 200)

    def confirm_fee_change(self, draft, previous_total, difference, reason, *, reschedule=False):
        payment_before = Payment.objects.filter(pk=self.payment.pk).values().get()
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        totals = ('previous_total', 'new_total', 'difference_amount')
        expected = (previous_total, previous_total + difference, difference)
        self.assertEqual(tuple(quote[key] for key in totals), expected)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.payment_amount, previous_total)

        body = {**self.confirm_body(draft, quote), 'reason': reason, 'reschedule': reschedule}
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(tuple(response.data['data'][key] for key in totals), expected)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.payment_amount, expected[1])
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), payment_before)
        amendment = self.group.amendments.get(pk=response.data['data']['id'])
        self.assertEqual((amendment.reason, amendment.revision.reason), (reason, reason))

    def test_discounted_equipment_purchase_keeps_agreed_price(self):
        self.reservation.course_fee = 28600
        self.reservation.discount_amount = 2000
        self.reservation.discount_name = 'QA原折抵'
        self.reservation.save()
        self.pricing.base_price_off_peak = 26400
        self.pricing.save()
        self.booking.fee_snapshot = {'course': 28600, 'coach': 0}
        self.booking.save()
        self.payment.DataJSON = {'amount': 26600}
        self.payment.save()
        coach = Coach.objects.create(client=self.tenant, name='QA排課教練', languages=['zh'], auto_assignment_enabled=True)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.reservation.course_type,
            price_level='Lv1', ability_levels=['no_exp'])
        tier = EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=2, price=1000)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助', lesson_duration='half_day')
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, discount_amount=2000,
            equipment='purchaseAssistanceTime', equipment_assistance_time_slot_id=slot.pk)

        self.confirm_fee_change(draft, 26600, 1000, 'QA加購協助', reschedule=True)
        self.assertEqual((self.reservation.course_fee, self.reservation.discount_amount,
                          self.reservation.discount_name, self.reservation.equipment_rental_fee),
                         (28600, 2000, 'QA原折抵', 1000))
        self.assertEqual(self.reservation.equipment_assistance_time_slot_id, slot.pk)
        self.assertTrue(self.reservation.need_equipment)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.fee_snapshot, {'course': 28600, 'coach': 0})
        self.assertTrue(self.booking.is_scheduled)

        tier.price = 1500
        tier.save(update_fields=['price'])
        other_slot = EquipmentAssistanceTimeSlot.objects.create(
            resort=self.resort_a, label='QA另一協助時段', lesson_duration='half_day')
        draft['changes'][0]['equipment_assistance_time_slot_id'] = other_slot.pk
        self.confirm_fee_change(draft, 27600, 0, 'QA更換已付協助時段')
        self.assertEqual(self.reservation.equipment_assistance_time_slot_id, other_slot.pk)
        self.assertEqual(self.reservation.equipment_rental_fee, 1000)

        draft['changes'][0]['equipment'] = 'ownWithoutAssistance'
        self.confirm_fee_change(draft, 27600, -1000, 'QA取消協助')
        self.assertIsNone(self.reservation.equipment_assistance_time_slot_id)
        self.assertFalse(self.reservation.need_equipment)
        self.assertEqual(self.reservation.equipment_rental_fee, 0)

    def test_designation_and_manual_discount_change_use_original_payable(self):
        draft = self.historical_price_draft()
        Reservation.objects.filter(pk=self.reservation.pk).update(payment_amount=22100)
        self.payment.DataJSON = {'amount': 22100}
        self.payment.save()
        draft['changes'][0].update(reprice_coach_fee=True, discount_amount=1200)

        self.confirm_fee_change(draft, 22100, 1200, 'QA另計指定費及調整折抵')
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.language_fee,
                          self.reservation.equipment_rental_fee, self.reservation.discount_amount),
                         (22400, 1400, 215, 300, 1200))
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (23300, 23300, 0))

    def test_undiscounted_equipment_purchase_charges_only_equipment_fee(self):
        self.reservation.discount_amount = 0
        self.reservation.save()
        EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=2, price=350)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助', lesson_duration='half_day')
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1,
            equipment='purchaseAssistanceTime', equipment_assistance_time_slot_id=slot.pk)

        self.confirm_fee_change(draft, 10000, 350, 'QA無折抵加購協助')

    def test_coach_change_releases_old_slot_and_preserves_price(self):
        draft = self.historical_price_draft()
        old_coach = Coach.objects.create(client=self.tenant, name='QA 原指定教練', languages=['zh'])
        self.reservation.preferred_coach = old_coach
        self.reservation.is_preferred_coach = True
        self.reservation.status = 'manually_assigned'
        self.reservation.save()
        self.reservation.bookings.update(is_scheduled=True)
        self.template.sessions.create(start_time=self.booking.start_time, end_time=self.booking.end_time)
        endpoint = '/booking/snowland/api/course-sessions/'
        query = {'template_id': self.template.pk, 'date': str(self.day), 'coach_id': old_coach.pk}
        self.assertTrue(self.api.get(endpoint, query).data[0]['is_coach_occupied'])
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        response = self.api.post(self.url_confirm, self.confirm_body(draft, preview.data['data']), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['difference_amount'], 0)
        self.assertFalse(self.api.get(endpoint, query).data[0].get('is_coach_occupied', False))
        query['coach_id'] = draft['changes'][0]['preferred_coach_id']
        self.assertTrue(self.api.get(endpoint, query).data[0]['is_coach_occupied'])

    def test_reschedule_rechecks_capacity_after_quote_and_keeps_original_slot(self):
        Coach.objects.filter(name__startswith='QA 基本教練').delete()  # this test builds a one-coach pool
        pool_coach = Coach.objects.create(client=self.tenant, name='唯一合格教練', languages=['zh'], availability_status='active')
        CoachResort.objects.create(coach=pool_coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=pool_coach, course_type=self.template.course_type, ability_levels=['no_exp'], price_level='Lv1')
        moved_date = self.day + timedelta(days=2)
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1)
        draft['changes'][0]['courses'][0]['date'] = str(moved_date)
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        competing = Reservation.objects.create(group=other_group, resort=self.resort_a, course_template=self.template)
        Booking.objects.create(reservation=competing, course_template=self.template, date=moved_date,
                               start_time=self.booking.start_time, end_time=self.booking.end_time)
        response = self.api.post(self.url_confirm, self.confirm_body(draft, preview.data['data']), format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('沒有可用教練', str(response.data))
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.date, self.day)
        self.assertFalse(self.group.amendments.exists())

    def test_coach_only_preserves_final_price_and_existing_topup(self):
        draft = self.historical_price_draft()
        revision = record_order_revision(self.group, user=self.superuser)
        outstanding = OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid.uuid4(),
            previous_total=20915, new_total=21915, difference_amount=1000, balance_amount=1000, status='topup_due',
            bank_snapshot={'bank_name': 'QA原收款帳戶'})
        expected_balance = [{'amount': 1000, 'currency': 'TWD'}]
        payment_before = Payment.objects.filter(pk=self.payment.pk).values().get()

        # Shifting the time as well triggers the catalog price, with the same number of people and lessons.
        repriced = {**draft['changes'][0], 'courses': [
            {**draft['changes'][0]['courses'][0], 'start_time': '10:00', 'end_time': '13:00'},
            draft['changes'][0]['courses'][1],
        ], 'reprice_coach_fee': True}
        catalog = self.api.post(self.url, {'changes': [repriced]}, format='json')
        self.assertEqual(catalog.status_code, 200, catalog.data)
        self.assertEqual((catalog.data['data']['new_total'], catalog.data['data']['difference_amount']), (17915, -4000))
        self.assertEqual(catalog.data['data']['items'][0]['price_mode'], 'standard')

        # Preserving the original price does not require a currently active fee schedule.
        self.coach_fee.delete()
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (21915, 21915, 0))
        self.assertEqual(quote['items'][0]['price_mode'], 'preserve')
        self.assertEqual(quote['preserved_balances'], expected_balance)

        response = self.api.post(self.url_confirm, self.confirm_body(draft, quote), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        saved = response.data['data']
        self.assertEqual((saved['new_total'], saved['difference_amount'], saved['balance_amount']), (21915, 0, 0))
        self.assertEqual(saved['preserved_balances'], expected_balance)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.second_booking.refresh_from_db()
        outstanding.refresh_from_db()
        self.assertTrue(self.reservation.is_preferred_coach)
        self.assertEqual(self.reservation.preferred_coach_id, draft['changes'][0]['preferred_coach_id'])
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.language_fee,
            self.reservation.equipment_rental_fee, self.reservation.discount_amount, self.reservation.payment_amount),
            (22400, 0, 215, 300, 1000, 21915))
        self.assertEqual(self.reservation.discount_name, 'QA歷史折抵')
        self.assertEqual(self.booking.fee_snapshot, {'course': 12000, 'coach': 0})
        self.assertEqual(self.second_booking.fee_snapshot, {'course': 10400, 'coach': 0})
        self.assertEqual(self.booking.course_name, 'QA歷史課程名稱')
        self.assertIsNone(self.booking.course_template_id)
        self.assertEqual(Payment.objects.filter(pk=self.payment.pk).values().get(), payment_before)
        self.assertEqual((outstanding.balance_amount, outstanding.status, outstanding.bank_snapshot),
            (1000, 'topup_due', {'bank_name': 'QA原收款帳戶'}))
        self.assertEqual(specified_payroll_fee(self.booking, SimpleNamespace(specified_fee=500), set()), 0)

    def test_coach_fee_opt_in_reprices_only_coach_and_signs_choice(self):
        draft = self.historical_price_draft()
        keep = self.api.post(self.url, draft, format='json').data['data']
        draft['changes'][0]['reprice_coach_fee'] = True
        self.assertEqual(self.api.post(self.url_confirm, self.confirm_body(draft, keep), format='json').status_code, 409)
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (21915, 23315, 1400))
        self.assertEqual(quote['items'][0]['coach_fee_change'], {'previous_fee': 0, 'new_fee': 1400, 'difference_amount': 1400})

        body = self.confirm_body(draft, quote)
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['difference_amount'], 1400)
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 200)
        draft['changes'][0]['reprice_coach_fee'] = False
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 409)
        self.assertEqual(self.group.amendments.count(), 1)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.second_booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.language_fee,
            self.reservation.equipment_rental_fee, self.reservation.discount_amount, self.reservation.payment_amount),
            (22400, 1400, 215, 300, 1000, 23315))
        self.assertEqual(self.booking.fee_snapshot, {'course': 12000, 'coach': 700})
        self.assertEqual(self.second_booking.fee_snapshot, {'course': 10400, 'coach': 700})
        used, rule = set(), SimpleNamespace(specified_fee=500)
        self.assertEqual(specified_payroll_fee(self.booking, rule, used), 500)
        self.assertEqual(specified_payroll_fee(self.second_booking, rule, used), 0)

    def test_removing_designation_and_rescheduling_preserves_legacy_payable_and_open_refund(self):
        draft = self.historical_price_draft()
        coach_id = draft['changes'][0]['preferred_coach_id']
        Coach.objects.filter(pk=coach_id).update(auto_assignment_enabled=True)
        self.reservation.__class__.objects.filter(pk=self.reservation.pk).update(
            is_preferred_coach=True, preferred_coach_id=coach_id, status='manually_assigned', payment_amount=22100)
        draft['changes'][0].update(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=False)
        revision = record_order_revision(self.group, user=self.superuser)
        refund = OrderAmendment.objects.create(group=self.group, revision=revision, request_key=uuid.uuid4(),
            previous_total=23000, new_total=22100, difference_amount=-900, balance_amount=-900, status='refund_due',
            refund_bank={'bank_name': 'QA 原退款帳戶'})

        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        quote = preview.data['data']
        self.assertEqual((quote['new_total'], quote['difference_amount']), (22100, 0))
        response = self.api.post(self.url_confirm, {**self.confirm_body(draft, quote), 'reschedule': True}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['preserved_balances'], [{'amount': -900, 'currency': 'TWD'}])
        self.reservation.refresh_from_db()
        refund.refresh_from_db()
        self.assertTrue(self.reservation.bookings.filter(is_scheduled=True).exists())
        self.assertFalse(self.reservation.is_preferred_coach)
        self.assertEqual(self.reservation.payment_amount, 22100)
        self.assertEqual((refund.status, refund.balance_amount, refund.refund_bank),
            ('refund_due', -900, {'bank_name': 'QA 原退款帳戶'}))

    def test_coach_fee_quote_expires_and_new_preview_uses_current_fee(self):
        draft = self.historical_price_draft()
        draft['changes'][0]['reprice_coach_fee'] = True
        timestamp = signing.b62_encode(int(time()) - 16 * 60)
        with patch.object(signing.TimestampSigner, 'timestamp', return_value=timestamp):
            expired = self.api.post(self.url, draft, format='json').data['data']
        self.assertEqual(self.api.post(self.url_confirm, self.confirm_body(draft, expired), format='json').status_code, 409)

        old = self.api.post(self.url, draft, format='json').data['data']
        self.coach_fee.price = 800
        self.coach_fee.save()
        body = self.confirm_body(draft, old)
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 409)
        self.assertFalse(self.group.amendments.exists())
        fresh = self.api.post(self.url, draft, format='json').data['data']
        response = self.api.post(self.url_confirm, {**body, 'quote_token': fresh['quote_token']}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['difference_amount'], 1600)

    def test_editor_options_are_order_scoped_and_do_not_expose_forms(self):
        response=self.api.get(self.url.replace('amendment-quote/','amendment-options/'))
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        item=response.data['data']['items'][0]
        self.assertEqual(item['members'],[{'id':self.member.pk,'name':'QA原學員'}])
        self.assertEqual([row['id'] for row in item['templates']],[self.template.pk])
        self.assertNotIn('insurance_data',str(item));self.assertNotIn('waiver_signature',str(item))
        url=self.url.replace('amendment-quote/','amendment-options/')
        self.assertEqual(self.api.get(url,HTTP_X_CAMPUS_ID=str(self.campus_b.pk)).status_code,404)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.get(url).status_code,403)

    def test_old_editor_cannot_bypass_price_preview_by_changing_date_or_duration(self):
        from datetime import timedelta
        url=self.url.split('amendment-quote/')[0]
        for change in ({'date':str(self.day+timedelta(days=1))},{'end_time':'15:00'}):
            response=self.api.put(url,{'action':'save','payment_status':'refunded','booking_updates':[{'booking_id':self.booking.pk,**change}]},format='json')
            self.assertEqual(response.status_code,400,getattr(response,'data',None))
        self.booking.refresh_from_db();self.payment.refresh_from_db()
        self.assertEqual(self.booking.date,self.day);self.assertEqual(str(self.booking.end_time),'12:00:00');self.assertEqual(self.payment.status,'paid')

    def test_confirm_paid_increase_preserves_original_payment_and_versions(self):
        response=self.api.post(self.url_confirm,self.body(),format='json')
        self.assertEqual(response.status_code,201,getattr(response,'data',None))
        self.reservation.refresh_from_db();self.payment.refresh_from_db()
        self.assertEqual(self.reservation.number_of_people,2);self.assertEqual(self.reservation.payment_amount,11500)
        self.assertEqual(self.reservation.members.count(),2)
        self.assertIsNone(self.reservation.members.exclude(pk=self.member.pk).get().user_id)
        self.assertEqual(self.payment.status,'paid');self.assertEqual(self.group.payments.count(),1)
        row=OrderAmendment.objects.get(group=self.group)
        self.assertEqual((row.difference_amount,row.balance_amount,row.status),(2000,2000,'topup_due'))
        self.assertEqual(row.before_snapshot['reservations'][0]['payable'],9500)
        self.assertEqual(row.revision.snapshot['reservations'][0]['payable'],11500)
        self.assertEqual(self.group.revisions.count(),2)
        detail=self.api.get(self.url.split('amendment-quote/')[0])
        self.assertEqual(detail.status_code,200)
        self.assertEqual(detail.data['data']['amendment_balance'],{'amount':2000,'statuses':['topup_due']})

    def test_closure_warns_on_new_slot_without_blocking_save(self):
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, equipment=self.reservation.equipment)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        closure = BookingClosure.objects.create(
            client=self.tenant, resort=self.resort_a, course_template=self.template,
            date_from=self.day, date_to=self.day, start_time='12:00', end_time='14:00', reason='內部原因',
        )
        original = self.api.post(self.url, fixtures.OrderAmendmentQuoteTests.draft(self), format='json')
        self.assertEqual(original.data['data']['closure_warnings'], [])
        preview = self.api.post(self.url, draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        warnings = preview.data['data']['closure_warnings']
        self.assertEqual(len(warnings), 1)
        self.assertIn('已暫停接單', warnings[0])
        self.assertNotIn(closure.reason, warnings[0])
        BookingClosure.objects.create(
            client=self.tenant, resort=self.resort_a, date_from=self.day, date_to=self.day,
        )
        response = self.api.post(self.url_confirm, {
            **draft, 'quote_token': preview.data['data']['quote_token'], 'request_key': str(uuid.uuid4()),
            'reason': '依客人需求人工改期', 'confirmed': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.booking.refresh_from_db()
        self.assertEqual(str(self.booking.start_time), '10:00:00')

    def test_same_request_is_idempotent_and_different_reuse_is_rejected(self):
        body=self.body()
        first=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(first.status_code,201,getattr(first,'data',None))
        second=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(second.status_code,200,getattr(second,'data',None))
        self.assertEqual(OrderAmendment.objects.count(),1);self.assertEqual(self.reservation.members.count(),2)
        self.assertEqual(self.api.post(self.url_confirm,{**body,'reason':'different'},format='json').status_code,409)

    def test_add_and_remove_course_days_on_the_paid_order(self):
        kept = fixtures.OrderAmendmentQuoteTests.draft(self)['changes'][0]['courses'][0]
        added = {**kept, 'booking_id': None, 'date': str(self.day + timedelta(days=1))}
        self.pricing.base_price_off_peak = 14000
        self.pricing.save()
        body = self.body(number_of_people=1, equipment=self.reservation.equipment, courses=[kept, added])
        self.assertEqual(self.reservation.bookings.count(), 1)
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        new_booking = self.reservation.bookings.exclude(pk=self.booking.pk).get()
        topup = self.group.amendments.get()
        self.assertEqual((topup.balance_amount, topup.status), (14000, 'topup_due'))
        self.assertEqual(new_booking.fee_snapshot, {'course': 14000, 'coach': 0})
        topup.status = 'settled'
        topup.save(update_fields=['status'])
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 200)
        self.assertEqual(self.reservation.bookings.count(), 2)

        omitted = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1, courses=[kept])
        self.assertEqual(self.api.post(self.url, omitted, format='json').status_code, 400)
        self.pricing.base_price_off_peak = 18000
        self.pricing.save()
        evaluation = CourseEvaluation.objects.create(booking=new_booking, member=self.member, coach_notes='私人草稿')
        changes = {'number_of_people': 1, 'equipment': self.reservation.equipment, 'courses': [kept],
                   'removed_booking_ids': [new_booking.pk]}
        blocked = self.api.post(self.url, fixtures.OrderAmendmentQuoteTests.draft(self, **changes), format='json')
        self.assertEqual(blocked.status_code, 400, blocked.data)
        evaluation.coach_assessment = {COACH_DRAFT_KEY: True}
        evaluation.save(update_fields=['coach_assessment'])
        removal = self.body(**changes)
        response = self.api.post(self.url_confirm, removal, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(list(self.reservation.bookings.values_list('pk', flat=True)), [self.booking.pk])
        refund = self.group.amendments.exclude(pk=topup.pk).get()
        self.assertEqual((refund.balance_amount, refund.status), (-14000, 'refund_account_due'))
        self.assertIn(new_booking.pk, [row['id'] for row in refund.before_snapshot['reservations'][0]['bookings']])
        self.assertEqual(self.group.payments.get().pk, self.payment.pk)

    def test_started_course_cannot_be_removed_even_with_a_future_course_remaining(self):
        started = Booking.objects.create(reservation=self.reservation, date=timezone.localdate()-timedelta(days=1),
                                         start_time=self.booking.start_time, end_time=self.booking.end_time)
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, removed_booking_ids=[started.pk])
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.reservation.bookings.count(), 2)

    def test_stale_price_or_learner_state_cannot_commit(self):
        body=self.body();self.pricing.base_price_off_peak=20000;self.pricing.save()
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,409)
        self.assertEqual(OrderAmendment.objects.count(),0)
        body=self.body();self.member.insurance_data={'full_name':'QA更新資料'};self.member.save()
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,409)
        self.reservation.refresh_from_db();self.assertEqual(self.reservation.number_of_people,1)

    def test_confirmation_and_scope_are_enforced(self):
        body=self.body()
        self.assertEqual(self.api.post(self.url_confirm,{**body,'confirmed':False},format='json').status_code,400)
        self.assertEqual(self.api.post(self.url_confirm,body,format='json',HTTP_X_CAMPUS_ID=str(self.campus_b.pk)).status_code,404)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,403)
        api=APIClient(enforce_csrf_checks=True);api.force_login(self.superuser)
        self.assertEqual(api.post(self.url_confirm,body,format='json').status_code,403)
        self.assertEqual(OrderAmendment.objects.count(),0)

    def test_decrease_archives_only_unselected_members_without_deleting_signed_history(self):
        self.reservation.number_of_people=3;self.reservation.course_fee=14000;self.reservation.save()
        removed=MemberDetail.objects.create(reservation=self.reservation,insurance_data={'full_name':'QA退出學員'},waiver_signature='QA舊簽名',waiver_document_snapshot='QA舊文件')
        other=MemberDetail.objects.create(reservation=self.reservation)
        body=self.body(number_of_people=1,retained_member_ids=[self.member.pk])
        response=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(response.status_code,201,getattr(response,'data',None))
        self.assertEqual(self.reservation.members.count(),1)
        self.assertEqual(MemberDetail.all_objects.filter(reservation=self.reservation).count(),3)
        old=MemberDetail.all_objects.get(pk=removed.pk)
        self.assertFalse(old.is_active);self.assertIsNotNone(old.archived_at)
        self.assertEqual(old.waiver_signature,'QA舊簽名');self.assertEqual(old.waiver_document_snapshot,'QA舊文件')
        row=OrderAmendment.objects.get()
        self.assertEqual((row.balance_amount,row.status),(-4000,'refund_account_due'))
        self.assertEqual(set(row.participant_changes[str(self.reservation.pk)]['archived_ids']),{removed.pk,other.pk})

    def test_new_change_nets_unsettled_difference_without_collecting_twice(self):
        self.assertEqual(self.api.post(self.url_confirm,self.body(),format='json').status_code,201)
        original=OrderAmendment.objects.get()
        body=self.body(number_of_people=1,equipment=None,retained_member_ids=[self.member.pk])
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        original.refresh_from_db();latest=OrderAmendment.objects.exclude(pk=original.pk).get()
        self.assertEqual(original.status,'superseded')
        self.assertEqual((latest.difference_amount,latest.balance_amount,latest.status),(-2000,0,'no_difference'))
        self.payment.refresh_from_db();self.assertEqual(self.payment.status,'paid')

    def test_bank_snapshot_is_frozen_and_invalid_retained_member_does_not_partially_save(self):
        self.assertEqual(self.api.post(self.url_confirm,self.body(),format='json').status_code,201)
        row=OrderAmendment.objects.get()
        self.bank.account_number='CHANGED';self.bank.save()
        row.refresh_from_db();self.assertEqual(row.bank_snapshot['account_number'],'QA-12345')
        wrong=MemberDetail.objects.create(reservation=self.reservation.__class__.objects.create(group=self.group.__class__.objects.create(client=self.other_tenant)))
        body=self.body(number_of_people=1,retained_member_ids=[wrong.pk])
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,400)
        self.reservation.refresh_from_db();self.assertEqual(self.reservation.number_of_people,2)
        self.assertEqual(OrderAmendment.objects.count(),1)

    def test_unpaid_changes_stay_in_original_payment_and_pending_payment_is_not_changed(self):
        self.payment.status='unpaid';self.payment.save()
        response=self.api.post(self.url_confirm,self.body(),format='json')
        self.assertEqual(response.status_code,201,getattr(response,'data',None))
        row=OrderAmendment.objects.get()
        self.assertEqual((row.status,row.balance_amount),('included_in_order',0))
        self.payment.refresh_from_db();self.assertEqual(self.payment.status,'unpaid')
        self.payment.status='pending';self.payment.save()
        body=self.body(number_of_people=3)
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,409)
        self.reservation.refresh_from_db();self.assertEqual(self.reservation.number_of_people,2)

    def test_bad_token_and_changed_draft_do_not_modify_original(self):
        body=self.body()
        self.assertEqual(self.api.post(self.url_confirm,{**body,'quote_token':'invalid'},format='json').status_code,409)
        body['changes'][0]['number_of_people']=3
        body['changes'][0]['ability_level_counts']={'no_exp':3}
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,409)
        self.reservation.refresh_from_db();self.assertEqual(self.reservation.number_of_people,1)
        self.assertEqual(OrderAmendment.objects.count(),0)

    def test_existing_manual_coach_is_checked_against_new_student_level(self):
        coach=Coach.objects.create(client=self.tenant,name='QA原人工教練',languages=['zh'])
        coach.campuses.add(self.campus_a);CoachResort.objects.create(coach=coach,resort=self.resort_a)
        self.reservation.preferred_coach=coach;self.reservation.status='manually_assigned';self.reservation.save()
        body=self.body()
        body['changes'][0]['ability_level_counts']={'level3':2}
        preview=self.api.post(self.url,{'changes':body['changes']},format='json')
        self.assertEqual(preview.status_code,200,getattr(preview,'data',None))
        body['quote_token']=preview.data['data']['quote_token']
        with patch('booking.scheduler.get_feasible_coaches',return_value=[]) as feasible:
            response=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(response.status_code,409,getattr(response,'data',None))
        self.assertEqual(feasible.call_args.args[3],'level3')
        self.reservation.refresh_from_db();self.assertEqual(self.reservation.number_of_people,1)

    def test_legacy_foreign_company_coach_cannot_be_kept_even_with_wrong_campus_link(self):
        coach=Coach.objects.create(client=self.other_tenant,name='QA外公司誤掛教練',languages=['zh'])
        coach.campuses.add(self.campus_a)
        self.reservation.preferred_coach=coach;self.reservation.status='manually_assigned';self.reservation.save()
        body=self.body()
        with patch('booking.scheduler.get_feasible_coaches',return_value=[coach]) as feasible:
            response=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(response.status_code,409,getattr(response,'data',None))
        feasible.assert_not_called()
        self.assertEqual(OrderAmendment.objects.count(),0)

    def test_time_only_change_revalidates_equipment_slot_before_any_write(self):
        from Resorts.models import EquipmentAssistanceTimeSlot
        slot=EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a,start_time='08:00',end_time='09:00',is_active=True)
        self.reservation.equipment='purchaseAssistanceTime';self.reservation.equipment_assistance_time_slot=slot;self.reservation.equipment_rental_fee=350;self.reservation.save()
        slot.is_active=False;slot.save()
        draft=fixtures.OrderAmendmentQuoteTests.draft(self,number_of_people=1,equipment='purchaseAssistanceTime')
        draft['changes'][0]['courses'][0].update(start_time='10:00',end_time='13:00')
        response=self.api.post(self.url,draft,format='json')
        self.assertEqual(response.status_code,400,getattr(response,'data',None))
        self.assertEqual(OrderAmendment.objects.count(),0)

    def test_cancelled_history_is_retained_but_not_counted_in_revision_difference(self):
        from booking.models import Reservation
        historical=Reservation.objects.create(group=self.group,status='cancelled',course_fee=9000)
        response=self.api.post(self.url_confirm,self.body(),format='json')
        self.assertEqual(response.status_code,201,getattr(response,'data',None))
        row=OrderAmendment.objects.get()
        self.assertEqual(row.revision.difference_amount,2000)
        self.assertIn(historical.pk,[item['id'] for item in row.revision.snapshot['reservations']])

    def test_overlapping_sessions_in_same_reservation_do_not_double_book_coach(self):
        from booking.models import Booking
        coach=Coach.objects.create(client=self.tenant,name='QA人工教練',languages=['zh'])
        coach.campuses.add(self.campus_a)
        self.reservation.preferred_coach=coach;self.reservation.status='manually_assigned';self.reservation.save()
        other=Booking.objects.create(reservation=self.reservation,date=self.day,start_time='13:00',end_time='16:00',course_template=self.template)
        draft=fixtures.OrderAmendmentQuoteTests.draft(self)
        draft['changes'][0]['ability_level_counts']={'no_exp':2}
        draft['changes'][0]['courses'].append({'booking_id':other.pk,'template_id':self.template.pk,'date':str(self.day),'start_time':'10:00','end_time':'13:00'})
        preview=self.api.post(self.url,draft,format='json');self.assertEqual(preview.status_code,200)
        body={**draft,'quote_token':preview.data['data']['quote_token'],'request_key':str(uuid.uuid4()),'reason':'QA重疊時段','confirmed':True}
        with patch('booking.scheduler.get_feasible_coaches',return_value=[coach]):
            response=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(response.status_code,409,getattr(response,'data',None))
        other.refresh_from_db();self.assertEqual(str(other.start_time),'13:00:00')
        self.assertEqual(OrderAmendment.objects.count(),0)

    def test_failed_rescheduling_rolls_back_new_members_prices_and_versions(self):
        body=self.body();body['reschedule']=True
        with patch('booking.scheduler.assign_coachs',return_value=(False,{})):
            response=self.api.post(self.url_confirm,body,format='json')
        self.assertEqual(response.status_code,409,getattr(response,'data',None))
        self.reservation.refresh_from_db();self.assertEqual(self.reservation.payment_amount,9500)
        self.assertEqual(MemberDetail.all_objects.filter(reservation=self.reservation).count(),1)
        self.assertEqual(self.group.revisions.count(),0);self.assertEqual(OrderAmendment.objects.count(),0)

    def test_signed_course_date_change_archives_signature_and_requires_resign(self):
        from datetime import timedelta
        self.member.waiver_signature='QA原簽名';self.member.save()
        body=self.body();body['changes'][0]['courses'][0]['date']=str(self.day+timedelta(days=1))
        preview=self.api.post(self.url,{'changes':body['changes']},format='json');self.assertEqual(preview.status_code,200)
        body['quote_token']=preview.data['data']['quote_token']
        self.assertEqual(preview.data['data']['items'][0]['waiver_resign_count'],1)
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.member.refresh_from_db();self.assertEqual(self.member.waiver_signature,'QA原簽名')
        self.assertTrue(self.member.waiver_resign_required)
        archive=self.member.course_document_revisions.get()
        self.assertEqual(archive.snapshot['waiver_signature'],'QA原簽名')
        from booking.amendment_notifications import _content
        self.assertIn('登入自己的會員區重新簽署',_content(archive.revision.amendment)[1])
        self.assertNotIn('QA原簽名',_content(archive.revision.amendment)[1])
        self.assertEqual(archive.snapshot['previous_courses'][0]['date'],str(self.day))
        self.booking.refresh_from_db();self.assertEqual(self.booking.date,self.day+timedelta(days=1))
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,200)
        self.assertEqual(self.member.course_document_revisions.count(),1)
        listed=self.api.get('/api/admin/snowland/insurance-records/?status=all&page_size=100')
        self.assertEqual(listed.status_code,200,listed.data)
        self.assertNotIn('document_history',str(listed.data))
        from booking.legal_documents import get_current_waiver
        self.member.user=self.manager;self.member.save(update_fields=['user'])
        member_api=APIClient();member_api.force_authenticate(self.manager)
        center='/booking/snowland/api/member-center/'
        form=next(row for row in member_api.get(center).data['pre_course_forms'] if row['id']==self.member.pk)
        self.assertNotIn('document_history',str(member_api.get(center).data))
        self.assertTrue(form['waiver_resign_required']);self.assertFalse(form['waiver_completed'])
        payload={'action':'update_pre_course_form','member_id':self.member.pk,'age_range':'25-35y',
            'insurance_data':{'full_name':'QA原學員','birth_date':'1995-01-01'},'waiver_agreed':False}
        self.assertEqual(member_api.post(center,payload,format='json').status_code,200)
        self.member.refresh_from_db();self.assertTrue(self.member.waiver_resign_required)
        payload.update(waiver_agreed=True,waiver_signature='QA重新簽名',media_consent='decline',
            waiver_document_version=get_current_waiver(self.tenant)['version'])
        self.assertEqual(member_api.post(center,payload,format='json').status_code,409)
        payload['waiver_course_revision']=archive.pk
        self.assertEqual(member_api.post(center,payload,format='json').status_code,200)
        self.member.refresh_from_db();self.assertFalse(self.member.waiver_resign_required)
        archive.refresh_from_db();self.assertEqual(archive.snapshot['waiver_signature'],'QA原簽名')

    def test_insured_amendment_requires_recheck_preserves_private_history_and_cannot_mark_resigned(self):
        from datetime import timedelta
        from django.utils import timezone
        self.member.waiver_completed_at=timezone.now()
        self.member.insurance_processing_status='insured';self.member.insurance_premium_amount=300
        self.member.insurance_premium_currency='TWD';self.member.save()
        body=self.body(number_of_people=1)
        body['changes'][0]['courses'][0]['date']=str(self.day+timedelta(days=1))
        preview=self.api.post(self.url,{'changes':body['changes']},format='json')
        self.assertEqual(preview.data['data']['items'][0]['insurance_recheck_count'],1)
        body['quote_token']=preview.data['data']['quote_token']
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status,'checking')
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertTrue(self.member.waiver_resign_required)
        history=self.member.course_document_revisions.get()
        self.assertEqual(history.snapshot['insurance_processing_status'],'insured')
        self.assertEqual(history.snapshot['insurance_premium_amount'],'300.00')
        detail_url=f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        self.assertEqual(self.api.get(detail_url).data['document_history'][0]['snapshot']['insurance_processing_status'],'insured')
        self.assertEqual(self.api.post(detail_url+'complete/',{'field':'waiver'},format='json').status_code,409)
        self.assertNotIn('document_history',str(self.api.get(self.url.split('amendment-quote/')[0]).data))
        self.assertEqual(self.api.get(detail_url,HTTP_X_CAMPUS_ID=str(self.campus_b.pk)).status_code,404)

    def test_moving_insured_learner_before_fifteenth_birthday_rechecks_coverage(self):
        from API.tests_insurance_identity import NATIONAL, document_data

        set_minor_insurance_rollout(self.tenant, date(2026, 1, 1))
        self.member.insurance_data = {**document_data(NATIONAL), 'birth_date': self.day.replace(year=self.day.year - 15).isoformat()}
        self.member.insurance_processing_status = 'insured'
        self.member.insurance_premium_amount = 300
        self.member.insurance_premium_currency = 'TWD'
        self.member.save()
        detail_url = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        self.assertEqual(self.api.get(detail_url).data['insurance_qualification']['status'], 'eligible')
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1)
        draft['changes'][0]['courses'][0]['date'] = str(self.day - timedelta(days=1))
        quote = self.api.post(self.url, draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        response = self.api.post(self.url_confirm, {
            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid.uuid4()),
            'reason': 'QA 改期', 'confirmed': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertIsNone(self.member.insurance_premium_amount)
        snapshot = self.member.course_document_revisions.get().snapshot
        self.assertEqual(snapshot['insurance_processing_status'], 'insured')
        self.assertEqual(snapshot['insurance_premium_amount'], '300.00')
        self.assertEqual(self.api.get(detail_url).data['insurance_qualification']['reason'], 'eligible')

    def report_insured_minor(self, *, with_ledger=False, age=14):
        from decimal import Decimal
        from API.tests_insurance_identity import NATIONAL, document_data
        from Client.models import ModuleInfo, ModuleSetting
        from booking.insurance_ledger import append_entry
        from booking.models import InsuranceLedgerEntry, InsurancePrepaidAccount

        self.member.insurance_data = {
            'full_name': 'QA 學員', 'phone': '0900000000',
            **document_data(NATIONAL), 'birth_date': self.day.replace(year=self.day.year - age, day=1).isoformat(),
            'insurance_residency': 'resident',
        }
        if age < 18:
            self.member.insurance_data.update(
                waiver_signer_role='guardian', guardian_name='QA guardian', guardian_relationship='QA parent',
            )
        self.member.insurance_processing_status = 'insured'
        self.member.insurance_completed_at = timezone.now()
        self.member.insurance_processing_updated_at = timezone.now()
        self.member.insurance_premium_amount = Decimal('300')
        self.member.insurance_premium_currency = 'TWD'
        if with_ledger:
            self.member.insurance_premium_ledger_key = uuid.uuid4()
        self.member.save()
        if not with_ledger:
            return
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA booking'})
        ModuleSetting.objects.update_or_create(client=self.tenant, module=module, defaults={
            'settings': {'insurance_ledger_enabled': True, 'insurance_ledger_currency': 'TWD'},
        })
        account = InsurancePrepaidAccount.objects.create(client=self.tenant, currency='TWD', balance=Decimal('1000'))
        return account, append_entry(
            account, InsuranceLedgerEntry.Kind.DEDUCTION, Decimal('300'), self.manager,
            member=self.member, key=self.member.insurance_premium_ledger_key,
        )

    def amend_insurance_course_dates(self, day, *, add_day=None):
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1)
        courses = draft['changes'][0]['courses']
        courses[0]['date'] = str(day)
        if add_day:
            courses.append({'template_id': self.template.pk, 'date': str(add_day), 'start_time': '09:00', 'end_time': '12:00'})
        quote = self.api.post(self.url, draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        confirmed = self.api.post(self.url_confirm, {
            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid.uuid4()),
            'reason': 'QA 改期', 'confirmed': True,
        }, format='json')
        self.assertEqual(confirmed.status_code, 201, confirmed.data)
        self.member.refresh_from_db()

    def assert_insurance_rechecking_on(self, day):
        url = '/api/admin/snowland/insurance-records/'
        listing = self.api.get(url, {'page_size': 100, 'processing_status': 'checking', 'course_date': str(day)})
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertIn(self.member.pk, [row['id'] for row in listing.data['data']['list']])
        calendar = listing.data['data']['calendar'][str(day)]
        self.assertEqual((calendar['insured'], calendar['outstanding']), (0, 1))
        detail = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        response = self.api.get(detail)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['insurance_processing_status'], 'checking')
        self.assertEqual(response.data['insurance_qualification']['reason'], 'eligible')
        return response.data

    def test_rescheduling_an_insured_minor_preserves_ledger_history_and_reissues_idempotently(self):
        from decimal import Decimal
        from API.staff_positions import apply_position_access
        from API.tests_insurance_ledger import premium_data
        from booking.insurance_ledger import reverse_entry
        from booking.models import InsuranceLedgerEntry
        from Control.models import TenantStaffMembership, TenantStaffPosition

        account, original = self.report_insured_minor(with_ledger=True)
        set_minor_insurance_rollout(self.tenant, date(2026, 1, 1))
        original_day = self.day
        new_day = self.day + timedelta(days=1)
        self.amend_insurance_course_dates(new_day)
        detail = self.assert_insurance_rechecking_on(new_day)
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertIsNone(self.member.insurance_premium_ledger_key)
        self.assertTrue(detail['premium_policy']['retained_deduction'])
        snapshot = self.member.course_document_revisions.get().snapshot
        self.assertEqual(snapshot['insurance_processing_status'], 'insured')
        self.assertEqual(snapshot['insurance_premium_amount'], '300.00')
        self.assertEqual(snapshot['insurance_premium_ledger_key'], str(original.idempotency_key))
        self.assertEqual(snapshot['previous_courses'][0]['date'], original_day.isoformat())
        self.assertEqual(list(account.entries.values_list('pk', flat=True)), [original.pk])

        reversal = reverse_entry(account, original, self.manager, note='QA 原保單日期已作廢')
        officer = User.objects.create_user('qa-minor-insurance-officer')
        position = TenantStaffPosition.objects.create(
            client=self.tenant, name='QA Insurance', role='insurance', all_campuses=True,
            permissions=['insurance_records', 'insurance_ledger_deduct'],
        )
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=officer)
        apply_position_access(membership, [position], False)
        membership.positions.add(position)
        insurance_api = APIClient()
        insurance_api.force_authenticate(officer)
        processing = f'/api/admin/snowland/insurance-records/{self.member.pk}/processing/'
        body = premium_data('350', status='insured', currency='TWD', confirm_insured=True,
                            expected=self.member.insurance_processing_updated_at.isoformat())
        for _ in range(2):
            result = insurance_api.post(processing, body, format='json')
            self.assertEqual(result.status_code, 200, result.data)
        self.assertIn('已入帳', result.data['msg'])
        account.refresh_from_db()
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'insured')
        self.assertEqual(self.member.insurance_premium_amount, Decimal('350'))
        self.assertEqual(account.balance, Decimal('650'))
        self.assertEqual(account.entries.count(), 3)
        self.assertEqual(reversal.reverses_id, original.pk)
        self.assertEqual(account.entries.get(kind=InsuranceLedgerEntry.Kind.DEDUCTION,
                                            reversal__isnull=True).idempotency_key, self.member.insurance_premium_ledger_key)
        self.assertEqual(self.api.get(processing.removesuffix('processing/')).data['insurance_qualification']['reason'],
                         'eligible')

    def test_insured_minor_can_recheck_at_cutoff_and_after_moving_back(self):
        from API.tests_insurance_ledger import premium_data
        from booking.insurance_cutoff import insurance_cutoff_date

        self.report_insured_minor()
        original_day = self.day
        processing = f'/api/admin/snowland/insurance-records/{self.member.pk}/processing/'
        cutoff = insurance_cutoff_date(self.tenant)
        set_minor_insurance_rollout(self.tenant, cutoff)
        for moved_day in (cutoff, original_day):
            with self.subTest(moved_day=moved_day):
                self.amend_insurance_course_dates(moved_day)
                self.assert_insurance_rechecking_on(moved_day)
                done = self.api.post(processing, premium_data(
                    None, status='insured', confirm_insured=True,
                    expected=self.member.insurance_processing_updated_at.isoformat(),
                ), format='json')
                self.assertEqual(done.status_code, 200, done.data)
                self.assertEqual(done.data['data']['insurance_qualification']['status'], 'eligible')

    def test_adding_a_lesson_to_an_insured_minor_resets_coverage_for_both_days(self):
        set_minor_insurance_rollout(self.tenant, date(2026, 1, 1))
        self.report_insured_minor()
        added_day = self.day + timedelta(days=1)
        self.amend_insurance_course_dates(self.day, add_day=added_day)
        self.assert_insurance_rechecking_on(added_day)
        self.assert_insurance_rechecking_on(self.day)
        self.assertEqual(self.member.course_document_revisions.get().snapshot['insurance_processing_status'], 'insured')

    def test_insured_minor_moved_to_fifteenth_birthday_rechecks_coverage(self):
        set_minor_insurance_rollout(self.tenant, date(2026, 1, 1))
        self.report_insured_minor()
        birthday = self.day + timedelta(days=3)
        self.member.insurance_data['birth_date'] = birthday.replace(year=birthday.year - 15).isoformat()
        self.member.save(update_fields=['insurance_data'])
        self.amend_insurance_course_dates(birthday)
        self.assert_insurance_rechecking_on(birthday)

    def test_insured_course_moved_to_cutoff_can_continue_recheck_without_new_intake(self):
        from API.tests_insurance_identity import NATIONAL, document_data
        from API.tests_insurance_ledger import premium_data
        from booking.insurance_cutoff import insurance_cutoff_date

        self.member.insurance_processing_status = 'insured'
        self.member.insurance_data = {**document_data(NATIONAL), 'birth_date': '1990-01-01'}
        self.member.save(update_fields=['insurance_processing_status', 'insurance_data'])
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, number_of_people=1)
        draft['changes'][0]['courses'][0]['date'] = str(insurance_cutoff_date(self.tenant))
        quote = self.api.post(self.url, draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        confirmed = self.api.post(self.url_confirm, {
            **draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid.uuid4()),
            'reason': 'QA 改期', 'confirmed': True,
        }, format='json')
        self.assertEqual(confirmed.status_code, 201, confirmed.data)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertIsNone(self.member.insurance_completed_at)
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertEqual(self.member.course_document_revisions.get().snapshot['insurance_processing_status'], 'insured')

        url = '/api/admin/snowland/insurance-records/'
        self.assertEqual(self.api.get(f'{url}{self.member.pk}/').data['insurance_cutoff_error'], '')
        continued = self.api.post(f'{url}{self.member.pk}/processing/', premium_data(
            None, status='insured', confirm_insured=True,
            expected=self.member.insurance_processing_updated_at.isoformat(),
        ), format='json')
        self.assertEqual(continued.status_code, 200, continued.data)
        new_member = MemberDetail.objects.create(reservation=self.member.reservation, insurance_data=document_data(NATIONAL))
        rejected = self.api.post(f'{url}{new_member.pk}/processing/', premium_data(None), format='json')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn('加保截止', rejected.data['msg'])

    def test_time_only_change_does_not_invalidate_documents_or_insurance(self):
        self.member.waiver_signature='QA保留';self.member.insurance_processing_status='ineligible';self.member.save()
        body=self.body(number_of_people=1)
        body['changes'][0]['courses'][0].update(start_time='10:00',end_time='13:00')
        preview=self.api.post(self.url,{'changes':body['changes']},format='json')
        body['quote_token']=preview.data['data']['quote_token']
        self.assertEqual(preview.data['data']['items'][0]['waiver_resign_count'],0)
        self.assertEqual(preview.data['data']['items'][0]['insurance_recheck_count'],0)
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.member.refresh_from_db()
        self.assertFalse(self.member.waiver_resign_required)
        self.assertEqual(self.member.insurance_processing_status,'ineligible')
        self.assertFalse(self.member.course_document_revisions.exists())

    def test_date_change_archives_ineligible_decision_even_without_a_signed_waiver(self):
        from datetime import timedelta
        from django.utils import timezone

        self.member.insurance_processing_status = 'ineligible'
        self.member.insurance_premium_amount = '300.00'
        self.member.insurance_premium_currency = 'TWD'
        self.member.insurance_processing_updated_at = timezone.now()
        self.member.save()
        body = self.body(number_of_people=1)
        body['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))
        preview = self.api.post(self.url, {'changes': body['changes']}, format='json')
        self.assertEqual(preview.data['data']['items'][0]['insurance_recheck_count'], 1)
        self.assertEqual(preview.data['data']['items'][0]['waiver_resign_count'], 0)
        body['quote_token'] = preview.data['data']['quote_token']
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 201)
        self.member.refresh_from_db()
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertIsNone(self.member.insurance_premium_amount)
        self.assertFalse(self.member.waiver_resign_required)
        self.assertEqual(self.member.insurance_processing_updated_by_id, self.superuser.pk)
        detail_url = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        snapshot = self.api.get(detail_url).data['document_history'][0]['snapshot']
        self.assertEqual(snapshot['insurance_processing_status'], 'ineligible')
        self.assertEqual(snapshot['insurance_premium_amount'], '300.00')

    def test_replaced_learner_starts_pending_on_the_new_course(self):
        from datetime import timedelta

        self.member.insurance_processing_status = 'ineligible'
        self.member.save(update_fields=['insurance_processing_status'])
        body = self.body(number_of_people=1, retained_member_ids=[])
        body['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))
        preview = self.api.post(self.url, {'changes': body['changes']}, format='json')
        self.assertEqual(preview.data['data']['items'][0]['insurance_recheck_count'], 0)
        body['quote_token'] = preview.data['data']['quote_token']
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 201)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)
        self.assertEqual(self.member.insurance_processing_status, 'ineligible')
        replacement = self.reservation.members.live().get()
        self.assertNotEqual(replacement.pk, self.member.pk)
        self.assertEqual(replacement.insurance_processing_status, 'pending')
        self.assertFalse(replacement.course_document_revisions.exists())

    def test_template_change_also_requires_resign_without_changing_date(self):
        from Coursekit.models import CourseTemplate
        replacement=CourseTemplate.objects.create(course_type=self.template.course_type,name='QA另一模板',duration_hours=3,max_capacity=4)
        replacement.resorts.add(self.resort_a);self.pricing.templates.add(replacement)
        self.member.waiver_signature='QA舊模板簽名';self.member.insurance_processing_status='ineligible';self.member.save()
        body=self.body(number_of_people=1)
        body['changes'][0]['courses'][0]['template_id']=replacement.pk
        preview=self.api.post(self.url,{'changes':body['changes']},format='json')
        self.assertEqual(preview.status_code,200,preview.data)
        body['quote_token']=preview.data['data']['quote_token']
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.member.refresh_from_db();self.booking.refresh_from_db()
        self.assertTrue(self.member.waiver_resign_required)
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        self.assertEqual(self.member.course_document_revisions.get().snapshot['insurance_processing_status'], 'ineligible')
        self.assertEqual(self.booking.date,self.day)
        self.assertEqual(self.booking.course_template_id,replacement.pk)
        self.assertEqual(self.member.course_document_revisions.get().snapshot['previous_courses'][0]['template_id'],self.template.pk)

    def test_failed_reassignment_rolls_back_date_and_signed_document_state(self):
        from datetime import timedelta
        self.member.waiver_signature='QA不得被覆寫';self.member.insurance_processing_status='insured';self.member.save()
        body=self.body(number_of_people=1)
        body['changes'][0]['courses'][0]['date']=str(self.day+timedelta(days=1))
        body['quote_token']=self.api.post(self.url,{'changes':body['changes']},format='json').data['data']['quote_token']
        body['reschedule']=True
        with patch('booking.scheduler.assign_coachs',return_value=(False,{})):
            self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,409)
        self.member.refresh_from_db();self.booking.refresh_from_db()
        self.assertEqual(self.booking.date,self.day)
        self.assertEqual(self.member.waiver_signature,'QA不得被覆寫')
        self.assertEqual(self.member.insurance_processing_status,'insured')
        self.assertFalse(self.member.waiver_resign_required)
        self.assertFalse(self.member.course_document_revisions.exists())
