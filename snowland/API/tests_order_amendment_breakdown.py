import re
from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendments as fixtures
from API.order_amendment_breakdown import price_breakdown
from Client.models import ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachPayRule, CoachResort
from Coach.payroll import calculate_payroll_statement
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot, EquipmentPricingTier, PaymentAccount, ResortFee, Resorts
from booking.amendment_balances import balance_data
from booking.currency import settlement_summary
from booking.models import Booking, NotificationDelivery, OrderAmendment, OrderRevision, Payment, Reservation
from booking.schedule_publication import visible_assignments
from chatbooking.services import payment_snapshot_for_groups


class OrderAmendmentBreakdownTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentQuoteTests.setUp(self)
        self.url_confirm = self.url.replace('amendment-quote/', 'amendment-confirm/')
        self.url_options = self.url.replace('amendment-quote/', 'amendment-options/')
        self.url_prices = self.url.replace('amendment-quote/', 'amendment-option-prices/')
        self.coach = Coach.objects.create(client=self.tenant, name='QA指定教練', languages=['zh'], customer_selectable=True)
        self.coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=self.coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=self.coach, course_type=self.reservation.course_type,
                                        price_level='Lv1', ability_levels=['no_exp'])
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=1400)
        PaymentAccount.objects.create(client=self.tenant, name='QA收款', bank_name='QA銀行', account_number='QA-12345',
                                      account_holder='QA戶名', is_default=True)

    # -- helpers ---------------------------------------------------------

    def draft(self, **changes):
        values = {'number_of_people': 1, 'equipment': self.reservation.equipment, **changes}
        draft = fixtures.OrderAmendmentQuoteTests.draft(self, **values)
        draft['changes'][0]['ability_level_counts'] = {'no_exp': draft['changes'][0]['number_of_people']}
        return draft

    def preview(self, draft, api=None, status=200):
        response = (api or self.api).post(self.url, draft, format='json')
        self.assertEqual(response.status_code, status, response.data)
        return response.data['data'] if status == 200 else response.data

    def confirm(self, draft, quote, api=None, status=201, **fields):
        body = {**draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA改單', 'confirmed': True, **fields}
        response = (api or self.api).post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def rows(self, quote):
        return {row['key']: (row['previous'], row['new'], row['difference']) for row in quote['breakdown']['rows']}

    def assert_adds_up(self, quote):
        breakdown = quote['breakdown']
        totals = quote.get('settlement') or quote
        self.assertEqual((breakdown['previous_total'], breakdown['new_total'], breakdown['difference']),
                         (totals['previous_total'], totals['new_total'], totals['difference_amount']))
        for column in ('previous', 'new'):
            self.assertEqual(sum(row[column] or 0 for row in breakdown['rows']), breakdown[f'{column}_total'])

    def imported_without_coach_fee(self, *, received=9500):
        """A paid import whose designation fee column was left blank."""
        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = self.coach
        self.reservation.status = 'manually_assigned'
        self.reservation.save()
        self.booking.fee_snapshot = {'course': 10000, 'coach': 0, 'coach_fee_known': False, 'addon': None}
        self.booking.course_template = self.template
        self.booking.save()
        return Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                                      DataJSON={'amount': received, 'import_fingerprint': 'qa-import'})

    def removal(self, amount=1400, reason='QA原單收據', **changes):
        values = {'is_preferred_coach': False, 'preferred_coach_id': None, 'reprice_coach_fee': True, **changes}
        if amount is not None:
            values['original_coach_fee'] = {'amount': amount, 'reason': reason}
        return self.draft(**values)

    def staff(self, name, permissions, *, role='hq_admin'):
        user = User.objects.create_user(name)
        profile = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, role=role, is_manager=True, all_campuses=False,
            admin_permissions=permissions,
        )
        profile.campuses.add(self.campus_a)
        api = APIClient()
        api.force_authenticate(user)
        return api

    def prices_for(self, field, booking_id=None, coach_id=None):
        params = {'reservation_id': self.reservation.pk, 'field': field}
        if coach_id:
            params['coach_id'] = coach_id
        if booking_id:
            params['booking_id'] = booking_id
        response = self.api.get(self.url_prices, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def prices(self):
        """What the editor shows once every menu has been opened."""
        coaches = self.prices_for('coaches')
        # The designation difference is priced only when the user ticks it: one coach at a time.
        for coach_id in coaches['coaches']:
            coaches['coach_reprice'].update(self.prices_for('coach_reprice', coach_id=coach_id)['coach_reprice'])
        result = {**coaches, 'equipment': self.prices_for('equipment')['equipment']}
        result['templates'] = {}
        for booking in self.reservation.bookings.live():
            result['templates'].update(self.prices_for('templates', booking.pk)['templates'])
        return result


    # -- itemised quote --------------------------------------------------

    def test_repriced_quote_itemises_old_and_new_amounts_that_add_up(self):
        quote = self.preview(self.draft(number_of_people=2))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote), {
            'course': (10000, 12000, 2000), 'coach': (0, 0, 0), 'photo': (0, 0, 0), 'equipment': (0, 0, 0),
            'discount': (-500, -500, 0),
        })
        self.assertFalse(quote['breakdown']['paid'])
    def test_time_only_change_says_it_keeps_the_agreed_amount(self):
        self.pricing.base_price_off_peak = 99000
        self.pricing.save()
        draft = self.draft()
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        quote = self.preview(draft)
        self.assert_adds_up(quote)
        self.assertEqual((quote['breakdown']['new_total'], quote['breakdown']['difference']), (9500, 0))
    def test_negotiated_amount_that_differs_from_fee_fields_is_shown_as_adjustment(self):
        self.reservation.payment_amount = 9000
        self.reservation.save(recalculate_fees=False)
        draft = self.draft()
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        quote = self.preview(draft)
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['adjustment'], (-500, -500, 0))

    def test_unchanged_groups_have_their_own_row(self):
        other = self.reservation.__class__.objects.create(
            group=self.group, resort=self.resort_a, course_type=self.reservation.course_type,
            course_template=self.template, number_of_people=1, course_fee=7000)
        Booking.objects.create(reservation=other, date=self.day + timedelta(days=3),
                               start_time=time(9), end_time=time(12))
        quote = self.preview(self.draft(number_of_people=2))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['other_courses'], (7000, 7000, 0))

    def test_photography_lesson_and_addon_share_the_photography_row(self):
        CourseCategory.objects.filter(pk=self.template.course_type.category_id).update(
            service_type=CourseCategory.SERVICE_TYPE_PHOTO)
        self.reservation.addon_fee = 800
        self.reservation.save()
        quote = self.preview(self.draft(number_of_people=2))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['photo'], (10800, 12800, 2000))
        self.assertEqual(self.rows(quote)['course'], (0, 0, 0))

    def test_foreign_currency_rows_use_the_order_currency_and_add_up(self):
        self.group.currency_snapshot = {'currency': 'USD', 'base_currency': 'TWD', 'rate': '0.03333333'}
        self.group.save()
        quote = self.preview(self.draft(number_of_people=2))
        self.assertEqual(quote['breakdown']['currency'], 'USD')
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['course'], (33333, 40000, 6667))

    # -- unrecorded designation fee --------------------------------------


    def test_unrecorded_fee_is_shown_as_unrecorded_and_not_refunded(self):
        self.imported_without_coach_fee()
        quote = self.preview(self.removal(amount=None, reprice_coach_fee=False))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['coach'], (None, None, None))
        self.assertEqual(self.rows(quote)['course'], (10000, 10000, 0))
        self.assertTrue(quote['breakdown']['coach_fee_unrecorded'])
        self.assertEqual(quote['difference_amount'], 0)
        # Without a supplement the existing guard on repricing remains.
        self.assertIn('原指定費金額未知', str(self.preview(self.removal(amount=None), status=400)))

    def test_option_prices_match_the_quote_for_the_same_single_change(self):
        self.booking.course_template = self.template
        self.booking.save()
        full = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA全天',
                                             duration_hours=6, max_capacity=4)
        full.resorts.add(self.resort_a)
        CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=18000, peak_season_surcharge=0,
                                     additional_person_fee=0, max_capacity=4).templates.add(full)
        unpriced = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA未定價',
                                                 duration_hours=2, max_capacity=4)
        unpriced.resorts.add(self.resort_a)
        EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=4, price=350)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助')

        prices = self.prices()
        self.assertEqual(prices['currency'], 'TWD')
        self.assertEqual(prices['equipment'], 350)
        # The editor's default draft does not tick the designation difference, so choosing a coach is free.
        self.assertEqual(prices['coaches'][str(self.coach.pk)], 0)
        self.assertEqual(prices['coach_reprice'][str(self.coach.pk)], 1400)
        self.assertEqual(self.preview(self.draft(
            is_preferred_coach=True, preferred_coach_id=self.coach.pk))['difference_amount'], 0)
        self.assertEqual(prices['templates'][str(self.booking.pk)], {
            str(full.pk): {'amount': 8000, 'start_time': '09:00:00', 'end_time': '15:00:00'}, str(unpriced.pk): None,
        })
        self.assertEqual(self.preview(self.draft(
            equipment='purchaseAssistanceTime', equipment_assistance_time_slot_id=slot.pk))['difference_amount'], 350)
        self.assertEqual(self.preview(self.draft(
            is_preferred_coach=True, preferred_coach_id=self.coach.pk,
            reprice_coach_fee=True))['difference_amount'], 1400)
        swap = self.draft()
        swap['changes'][0]['courses'][0].update(template_id=full.pk, end_time='15:00')
        self.assertEqual(self.preview(swap)['difference_amount'], 8000)
        self.assertEqual((OrderRevision.objects.count(), OrderAmendment.objects.count()), (0, 0))

    def test_option_prices_use_the_order_currency(self):
        self.group.currency_snapshot = {'currency': 'JPY', 'base_currency': 'TWD', 'rate': '4.50000000'}
        self.group.save()
        prices = self.prices()
        self.assertEqual((prices['currency'], prices['coaches'][str(self.coach.pk)],
                          prices['coach_reprice'][str(self.coach.pk)]), ('JPY', 0, 6300))

    def test_option_prices_do_not_guess_unrecorded_or_unconfigured_fees(self):
        self.imported_without_coach_fee()
        other = Coach.objects.create(client=self.tenant, name='QA另一教練', languages=['zh'], customer_selectable=True)
        other.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=other, resort=self.resort_a)
        prices = self.prices()
        self.assertEqual(prices['coaches'][str(other.pk)], 0)
        self.assertIsNone(prices['coach_reprice'][str(other.pk)])
        self.assertIsNone(prices['equipment'])

    def test_option_prices_follow_order_edit_scope(self):
        finance_only = self.staff('qa-prices-finance', ['order_payments'])
        response = finance_only.get(self.url_prices, {'reservation_id': self.reservation.pk})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.api.get(self.url_prices, {'reservation_id': 999999, 'field': 'equipment'}).status_code, 404)
        self.assertEqual(self.api.get(self.url_prices).status_code, 400)

    # -- refund limit across merged balances ------------------------------

    def supplemented_refund(self, *, received=1700):
        """Received 1,700; a supplemented fee leaves 1,400 to refund."""
        payment = self.imported_without_coach_fee(received=received)
        draft = self.removal()
        self.confirm(draft, self.preview(draft))
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        # A discount change reprices at the list price; keep the list equal to the agreed course fee.
        self.pricing.base_price_off_peak = self.pricing.base_price_peak = 8600
        self.pricing.save()
        return payment, OrderAmendment.objects.get()

    def reduction(self, amount):
        return self.draft(is_preferred_coach=False, preferred_coach_id=None,
                          discount_amount=int(self.reservation.discount_amount) + amount)


    def test_known_designation_change_stays_on_its_row_beside_an_unrecorded_group(self):
        known = {'reservation_id': 2, 'previous_fees': {'course': 5000, 'coach': 0, 'addon': None, 'equipment': 0,
                 'language': 0, 'discount': 0}, 'previous_amount': 5000, 'course_fee': 5000, 'coach_fee': 1400,
                 'addon_fee': None, 'equipment_fee': 0, 'language_fee': 0, 'discount_amount': 0, 'new_amount': 6400,
                 'photography': False, 'coach_fee_known': True}
        unknown = {**known, 'reservation_id': 1, 'previous_fees': {**known['previous_fees'], 'coach': 900},
                   'previous_amount': 5900, 'coach_fee': 900, 'new_amount': 5900, 'coach_fee_known': False}
        breakdown = price_breakdown([unknown, known], previous_total=10900, new_total=12300, settlement={},
                                    outcome={'paid': True, 'balance': 0, 'status': 'no_difference',
                                             'settlement': {}, 'includes_prior': False})
        rows = {row['key']: row for row in breakdown['rows']}
        self.assertEqual([rows['coach'][key] for key in ('previous', 'new', 'difference')], [0, 1400, 1400])
        self.assertEqual(rows['coach']['label'], '指定費（部分未記錄）')
        self.assertEqual(rows['course']['difference'], 0)

    def test_recorded_photography_without_its_own_amount_is_not_shown_as_zero(self):
        self.reservation.addon_fee = 800
        self.reservation.save()
        rows = self.rows(self.preview(self.draft(number_of_people=2)))
        self.assertEqual((rows['addon'], rows['photo']), ((800, 800, 0), (0, 0, 0)))
        payment = Payment.objects.create(reservation_group=self.group, user=self.manager, status='unpaid', DataJSON={})
        for data in (
            {'import_photo_addons': [{'booking_id': self.booking.pk, 'identity': 'qa', 'addon_id': ''}]},
            {'import_lesson_notes': {str(self.booking.pk): '第 3 列隨單加購，待後台補記（攝影相簿）'}},
        ):
            payment.DataJSON = data
            payment.save()
            with self.subTest(data=data):
                quote = self.preview(self.draft(number_of_people=2))
                self.assert_adds_up(quote)
                rows = {row['key']: row for row in quote['breakdown']['rows']}
                self.assertEqual((rows['photo']['previous'], rows['photo']['note']), (None, '金額未拆分，含於加購'))
                self.assertEqual((rows['addon']['label'], rows['addon']['previous'], rows['addon']['new']),
                                 ('加購（含攝影）', 800, 800))
        payment.DataJSON = {'import_lesson_notes': {str(self.booking.pk): '第 3 列隨單加購，待後台補記（接送）'}}
        payment.save()
        self.assertEqual(self.rows(self.preview(self.draft(number_of_people=2)))['photo'], (0, 0, 0))

    def test_option_tags_leave_restricted_coaches_to_the_preview(self):
        self.booking.course_template = self.template
        self.booking.save()
        other = Coach.objects.create(client=self.tenant, name='QA名單教練', languages=['zh'], customer_selectable=True)
        other.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=other, resort=self.resort_a)
        self.template.allowed_coaches.add(other)
        prices = self.prices()
        key = str(self.coach.pk)
        self.assertEqual((prices['coaches'][key], prices['coach_reprice'][key]), (None, None))
        self.preview(self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk), status=400)

    def test_template_tag_uses_the_editor_session_rule(self):
        self.booking.course_template = self.template
        self.booking.save()
        full = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA全天時段',
                                             duration_hours=6, max_capacity=4)
        full.resorts.add(self.resort_a)
        full.sessions.create(start_time=time(8), end_time=time(14))
        CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=18000, peak_season_surcharge=0,
                                     additional_person_fee=0, max_capacity=4).templates.add(full)
        tag = self.prices()['templates'][str(self.booking.pk)][str(full.pk)]
        # The dialog picks the session containing the saved start time.
        self.assertEqual((tag['start_time'], tag['end_time']), ('08:00:00', '14:00:00'))
        draft = self.draft()
        draft['changes'][0]['courses'][0].update(template_id=full.pk, start_time='08:00', end_time='14:00')
        self.assertEqual(self.preview(draft)['difference_amount'], tag['amount'])

    def add_coaches(self, count):
        for number in range(count):
            coach = Coach.objects.create(client=self.tenant, name=f'QA加價教練{number}', languages=['zh'],
                                         customer_selectable=True)
            coach.campuses.add(self.campus_a)
            CoachResort.objects.create(coach=coach, resort=self.resort_a)
            CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type,
                                            price_level='Lv1', ability_levels=['no_exp'])

    def test_every_coach_option_has_an_amount_when_the_menu_is_opened(self):
        self.booking.course_template = self.template
        self.booking.save()
        self.add_coaches(19)
        prices = self.prices_for('coaches')
        self.assertEqual(len(prices['coaches']), 20)
        self.assertNotIn(None, prices['coaches'].values())
        # The designation difference is not part of the menu: it is asked per coach once the user ticks it.
        self.assertEqual(prices['coach_reprice'], {})
        for coach_id in (self.coach.pk, Coach.objects.filter(name='QA加價教練3').get().pk):
            draft = self.draft(is_preferred_coach=True, preferred_coach_id=coach_id, reprice_coach_fee=True)
            self.assertEqual(self.prices_for('coach_reprice', coach_id=coach_id)['coach_reprice'],
                             {str(coach_id): self.preview(draft)['difference_amount']})

    def test_menu_prices_are_read_only_when_their_menu_is_opened(self):
        with CaptureQueriesContext(connection) as queries:
            self.prices_for('equipment')
        self.assertFalse([q for q in queries if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))])
        self.assertEqual(self.api.get(self.url_prices, {'reservation_id': self.reservation.pk}).status_code, 400)

    def test_every_lesson_template_option_has_an_amount_beyond_the_fifth_lesson(self):
        self.booking.course_template = self.template
        self.booking.save()
        others = []
        for number in range(4):
            other = CourseTemplate.objects.create(course_type=self.template.course_type, name=f'QA另一時段{number}',
                                                  duration_hours=3, max_capacity=4)
            other.resorts.add(self.resort_a)
            other.sessions.create(start_time=time(9), end_time=time(12))
            self.pricing.templates.add(other)
            others.append(other)
        extra = [Booking.objects.create(reservation=self.reservation, course_template=self.template,
                                        date=self.day + timedelta(days=number), start_time=time(9), end_time=time(12))
                 for number in range(1, 6)]
        for booking in [self.booking, *extra]:
            tags = self.prices_for('templates', booking.pk)['templates'][str(booking.pk)]
            for other in others:
                self.assertIsNotNone(tags[str(other.pk)], (booking.pk, other.pk))

    # -- review round 1 ----------------------------------------------------

    def paid_with_pending_topup(self, currency=None):
        if currency:
            self.group.currency_snapshot = {'currency': currency, 'base_currency': 'TWD', 'rate': '0.03333333',
                                       'bank_info': {'bank_name': 'QA銀行', 'bank_account_number': 'QA-1',
                                                     'bank_account_holder': 'QA戶名'}}
            self.group.save()
        Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                               DataJSON={'amount': 9500})
        first = self.draft(number_of_people=2)
        self.confirm(first, self.preview(first))
        self.assertEqual(OrderAmendment.objects.get().status, 'topup_due')

    def assert_balance_matches_saved(self, currency=None):
        self.paid_with_pending_topup(currency)
        draft = self.draft(number_of_people=2, discount_amount=int(self.reservation.discount_amount) + 700)
        quote = self.preview(draft)
        shown = quote['breakdown']['balance']
        self.confirm(draft, quote)
        saved = OrderAmendment.objects.order_by('-pk').first()
        saved_amount = (saved.currency_snapshot or {}).get('balance_amount', saved.balance_amount) if currency else saved.balance_amount
        self.assertEqual((shown['amount'], shown['status'], shown['currency']),
                         (saved_amount, saved.status, currency or 'TWD'))
        self.assertTrue(shown['includes_prior'])

    def test_balance_shown_matches_saved_balance_with_prior_difference_merged(self):
        self.assert_balance_matches_saved()

    def test_balance_shown_matches_saved_balance_in_order_currency(self):
        self.assert_balance_matches_saved('USD')

    def test_unpaid_order_shows_no_balance_to_settle(self):
        quote = self.preview(self.draft(number_of_people=2))
        self.assertEqual((quote['breakdown']['balance']['amount'], quote['breakdown']['balance']['status']),
                         (0, 'included_in_order'))

    def test_backfilled_designation_fee_is_shown_with_its_amount(self):
        self.imported_without_coach_fee()
        quote = self.preview(self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                                        original_coach_fee={'amount': 1100, 'reason': 'QA原單收據'}))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['coach'], (1100, 1100, 0))
        self.assertEqual(self.rows(quote)['course'], (8900, 8900, 0))
        self.assertFalse(quote['breakdown']['coach_fee_unrecorded'])

    # -- review round 2 ----------------------------------------------------

    def two_lessons_backfilled(self):
        self.imported_without_coach_fee(received=19500)
        self.booking.fee_snapshot = {'course': 10000, 'coach': 0, 'coach_fee_known': False, 'addon': None}
        self.booking.save()
        second = Booking.objects.create(
            reservation=self.reservation, course_template=self.template, date=self.day + timedelta(days=1),
            start_time=time(9), end_time=time(12),
            fee_snapshot={'course': 10000, 'coach': 0, 'coach_fee_known': False, 'addon': None})
        Reservation.objects.filter(pk=self.reservation.pk).update(course_fee=20000, coach_fee=0, payment_amount=20000)
        self.reservation.refresh_from_db()
        draft = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                           original_coach_fee={'amount': 1100, 'reason': 'QA原單收據'})
        draft['changes'][0]['courses'] = [
            {'booking_id': row.pk, 'template_id': self.template.pk, 'date': str(row.date),
             'start_time': '09:00', 'end_time': '12:00'} for row in (self.booking, second)]
        self.confirm(draft, self.preview(draft))
        return second

    def saved_designation_fee(self):
        self.reservation.refresh_from_db()
        return sum((row.fee_snapshot or {}).get('coach', 0) + (row.fee_snapshot or {}).get('original_coach_fee_shift', 0)
                   for row in self.reservation.bookings.live())

    def test_breakdown_hides_backfill_split_without_order_payments(self):
        self.two_lessons_backfilled()
        later = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, reprice_coach_fee=True)
        later['changes'][0]['courses'] = [
            {'booking_id': row.pk, 'template_id': self.template.pk, 'date': str(row.date),
             'start_time': '09:00', 'end_time': '12:00'} for row in self.reservation.bookings.live()]
        editor = self.staff('qa-editor-no-payments', ['order_view', 'order_edit'])
        full = self.preview(later)
        self.assertIn('coach', self.rows(full))
        hidden = self.preview(later, api=editor)
        self.assert_adds_up(hidden)
        rows = self.rows(hidden)
        self.assertNotIn('coach', rows)
        self.assertNotIn('course', rows)
        self.assertNotIn('photo', rows)
        self.assertEqual(rows['course_coach'][:2],
                         tuple(sum(self.rows(full)[key][i] for key in ('course', 'coach', 'photo') if key in self.rows(full))
                               for i in (0, 1)))
        item = hidden['items'][0]
        for key in ('previous_fees', 'kept_coach_shift', 'known_coach_fee', 'previous_known_coach_fee'):
            self.assertNotIn(key, item)
        self.assertEqual(hidden['breakdown']['balance'], full['breakdown']['balance'])

    def test_breakdown_split_stays_visible_on_orders_without_backfill(self):
        editor = self.staff('qa-editor-plain', ['order_view', 'order_edit'])
        quote = self.preview(self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk), api=editor)
        self.assertIn('coach', self.rows(quote))
        self.assertIn('previous_fees', quote['items'][0])

    def test_breakdown_designation_fee_equals_saved_value_after_removing_a_backfilled_lesson(self):
        second = self.two_lessons_backfilled()
        draft = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk)
        draft['changes'][0]['courses'] = [
            {'booking_id': self.booking.pk, 'template_id': self.template.pk, 'date': str(self.booking.date),
             'start_time': '09:00', 'end_time': '12:00'}]
        draft['changes'][0]['removed_booking_ids'] = [second.pk]
        quote = self.preview(draft)
        self.assert_adds_up(quote)
        self.confirm(draft, quote)
        self.assertEqual(self.rows(quote)['coach'][1], self.saved_designation_fee())

    def test_confirmed_amounts_equal_the_previewed_breakdown(self):
        draft = self.draft(number_of_people=2)
        quote = self.preview(draft)
        self.confirm(draft, quote)
        self.reservation.refresh_from_db()
        breakdown = quote['breakdown']
        self.assertEqual(self.reservation.payment_amount, breakdown['new_total'])
        self.assertEqual(self.reservation.course_fee, self.rows(quote)['course'][1])

    def test_quote_and_option_prices_write_nothing(self):
        self.preview(self.draft(number_of_people=2))
        self.prices()
        self.assertEqual((OrderRevision.objects.count(), OrderAmendment.objects.count()), (0, 0))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.payment_amount, 9500)

    def test_quote_requires_order_edit_permission(self):
        viewer = self.staff('qa-breakdown-viewer', ['order_view'])
        self.assertEqual(viewer.post(self.url, self.draft(), format='json').status_code, 403)
