from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from API import tests_order_amendments as fixtures
from API.tests_insurance_ledger import premium_data
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coach.vehicle_models import VehicleTrip
from Coach.vehicle_payroll import JAPAN_TIME
from Coursekit.models import CoursePricing, CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot, PaymentAccount, ResortFee, Resorts
from booking.amendment_notifications import _content
from booking.capacity import Slot, checkout_booking_conflicts, group_capacity_conflicts, occupied_by_interval, occupied_count
from booking.insurance_ledger import Kind, append_entry
from booking.models import (
    Booking, BookingClosure, InsuranceLedgerEntry, InsurancePrepaidAccount, MemberDetail, OrderAmendment,
    Payment, Reservation, ReservationGroup, SharedCourseClass, StaffBookingLink, StaffLinkCapacityHold,
)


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
        self.template.max_capacity = 1
        self.template.save(update_fields=['max_capacity'])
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
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name':'QA'})
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={'booking_capacity_recheck_enabled':False})
        self.template.max_capacity = 1
        self.template.save(update_fields=['max_capacity'])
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
