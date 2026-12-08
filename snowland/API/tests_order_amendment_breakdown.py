from datetime import time, timedelta
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendments as fixtures
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot, EquipmentPricingTier, ResortFee
from booking.currency import settlement_summary
from booking.models import Booking, OrderAmendment, OrderRevision, Payment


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

    def confirm(self, draft, quote, api=None, status=201):
        body = {**draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA改單', 'confirmed': True}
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

    def assert_order_untouched(self):
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount),
                         (10000, 0, 9500))
        self.assertIs(self.booking.fee_snapshot['coach_fee_known'], False)
        self.assertEqual((OrderRevision.objects.count(), OrderAmendment.objects.count()), (0, 0))

    # -- itemised quote --------------------------------------------------

    def test_repriced_quote_itemises_old_and_new_amounts_that_add_up(self):
        quote = self.preview(self.draft(number_of_people=2))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote), {
            'course': (10000, 12000, 2000), 'coach': (0, 0, 0), 'photo': (0, 0, 0), 'equipment': (0, 0, 0),
            'discount': (-500, -500, 0),
        })
        self.assertFalse(quote['items'][0]['keeps_agreed_price'])
        self.assertIn('重新計算', quote['items'][0]['price_note'])
        self.assertFalse(quote['breakdown']['paid'])

    def test_time_only_change_says_it_keeps_the_agreed_amount(self):
        self.pricing.base_price_off_peak = 99000
        self.pricing.save()
        draft = self.draft()
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        quote = self.preview(draft)
        self.assert_adds_up(quote)
        self.assertEqual((quote['breakdown']['new_total'], quote['breakdown']['difference']), (9500, 0))
        self.assertTrue(quote['items'][0]['keeps_agreed_price'])
        self.assertIn('只調整上課時間', quote['items'][0]['price_note'])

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

    def test_unchanged_lessons_are_not_described_as_a_time_change(self):
        quote = self.preview(self.draft())
        self.assertEqual((quote['items'][0]['keeps_agreed_price'], quote['items'][0]['price_note']),
                         (True, '計價條件未變'))

    # -- unrecorded designation fee --------------------------------------

    def test_unrecorded_fee_is_shown_as_unrecorded_and_not_refunded(self):
        self.imported_without_coach_fee()
        quote = self.preview(self.removal(amount=None, reprice_coach_fee=False))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['coach'], (None, None, None))
        self.assertEqual(self.rows(quote)['course'], (10000, 10000, 0))
        self.assertTrue(quote['breakdown']['coach_fee_unrecorded'])
        self.assertEqual(quote['difference_amount'], 0)
        self.assertIn('原指定費未記錄', quote['items'][0]['price_note'])
        # Without a supplement the existing guard on repricing remains.
        self.assertIn('原指定費金額未知', str(self.preview(self.removal(amount=None), status=400)))

    def test_supplemented_fee_quotes_a_designation_refund_without_writing(self):
        self.imported_without_coach_fee()
        quote = self.preview(self.removal())
        self.assert_adds_up(quote)
        self.assertEqual(quote['difference_amount'], -1400)
        self.assertEqual(self.rows(quote)['coach'], (1400, 0, -1400))
        self.assertEqual(self.rows(quote)['course'], (8600, 8600, 0))
        self.assertEqual(quote['items'][0]['original_coach_fee'],
                         {'amount': 1400, 'recorded_course_fee': 10000, 'recorded_coach_fee': 0})
        self.assert_order_untouched()

    def test_refund_from_a_supplement_is_limited_to_the_confirmed_receipt(self):
        payment = self.imported_without_coach_fee(received=1000)
        self.assertIn('超過可確認的實收餘額', str(self.preview(self.removal(), status=400)))
        self.assertEqual(self.preview(self.removal(amount=1000))['difference_amount'], -1000)
        payment.DataJSON = {'import_fingerprint': 'qa-import'}
        payment.save()
        self.assertIn('超過可確認的實收餘額', str(self.preview(self.removal(), status=400)))

    def test_supplement_requires_both_finance_permissions_on_preview_and_confirm(self):
        self.imported_without_coach_fee()
        draft = self.removal()
        both = ['order_edit', 'order_payments']
        editor = self.staff('qa-fee-editor', ['order_edit'])
        principal = self.staff('qa-fee-principal', both, role='campus_principal')
        finance = self.staff('qa-fee-finance', both)
        quote = self.preview(draft, api=finance)
        for api in (editor, principal):
            self.preview(draft, api=api, status=403)
            self.confirm(draft, quote, api=api, status=403)
        # A campus principal cannot open this global-scope order editor at all; an editor can, without the flag.
        self.assertNotIn('original_coach_fee_available', editor.get(self.url_options).data['data'])
        self.assertNotIn('data', principal.get(self.url_options).data)
        self.assertTrue(finance.get(self.url_options).data['data']['original_coach_fee_available'])
        self.assert_order_untouched()
        # Ordinary amendments are still open to editors.
        self.preview(self.removal(amount=None, reprice_coach_fee=False), api=editor)

    def test_supplement_validates_amount_reason_and_applicability(self):
        self.imported_without_coach_fee()
        for override in (None, {}, {'amount': 1400}, {'amount': 1400, 'reason': '  '}, {'reason': 'QA'},
                         {'amount': -1, 'reason': 'QA'}, {'amount': 1.5, 'reason': 'QA'},
                         {'amount': '1400', 'reason': 'QA'}, {'amount': True, 'reason': 'QA'},
                         {'amount': 10001, 'reason': 'QA'}):
            with self.subTest(override=override):
                self.preview(self.removal(amount=None, original_coach_fee=override), status=400)
        unchanged = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                               original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.assertIn('更換或取消指定教練', str(self.preview(unchanged, status=400)))
        self.booking.fee_snapshot = {'course': 10000, 'coach': 0, 'coach_fee_known': True}
        self.booking.save()
        self.assertIn('不能再補登', str(self.preview(self.removal(), status=400)))

    def test_confirm_records_the_supplement_with_actor_reason_and_known_snapshot(self):
        self.imported_without_coach_fee()
        finance = self.staff('qa-fee-confirm', ['order_edit', 'order_payments'])
        draft = self.removal()
        quote = self.preview(draft, api=finance)
        saved = self.confirm(draft, quote, api=finance)['data']
        self.assertEqual((saved['difference_amount'], saved['balance_amount'], saved['status']),
                         (-1400, -1400, 'refund_account_due'))
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount,
                          self.reservation.is_preferred_coach), (8600, 0, 8100, False))
        self.assertIs(self.booking.fee_snapshot['coach_fee_known'], True)
        amendment = OrderAmendment.objects.get()
        details = amendment.revision.snapshot['adjustment_details']
        actor = User.objects.get(username='qa-fee-confirm')
        self.assertEqual((details['kind'], details['actor_id'], details['approved_by']),
                         ('original_coach_fee', actor.pk, 'qa-fee-confirm'))
        self.assertTrue(details['recorded_at'])
        self.assertEqual(details['entries'], [{
            'amount': 1400, 'reason': 'QA原單收據', 'recorded_course_fee': 10000, 'recorded_coach_fee': 0,
            'reservation_id': self.reservation.pk, 'booking_ids': [self.booking.pk],
        }])
        # The pre-amendment record keeps the original, unrecorded split.
        before = amendment.before_snapshot['reservations'][0]
        self.assertEqual((before['course_fee'], before['coach_fee']), (10000, 0))
        self.assertIs(before['bookings'][0]['fee_snapshot']['coach_fee_known'], False)
        self.assertTrue(self.api.get(self.url_options).data['data']['items'][0]['coach_fee_known'])

    def test_supplement_without_repricing_records_the_split_and_keeps_the_amount(self):
        self.imported_without_coach_fee()
        draft = self.removal(reprice_coach_fee=False)
        quote = self.preview(draft)
        self.assertEqual(quote['difference_amount'], 0)
        self.confirm(draft, quote)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee,
                          self.reservation.total_fee, self.reservation.payment_amount), (8600, 1400, 10000, 9500))
        self.assertEqual((self.booking.fee_snapshot['course'], self.booking.fee_snapshot['coach']), (8600, 1400))

    def test_supplemented_foreign_order_refunds_in_the_original_currency(self):
        payment = self.imported_without_coach_fee()
        self.group.currency_snapshot = {'currency': 'JPY', 'base_currency': 'TWD', 'rate': '4.50000000',
                                        'locked_at': None}
        self.group.save()
        payment.DataJSON = {**payment.DataJSON, 'settlement': {
            **settlement_summary(self.group, base_amount=9500), 'confirmed_at': timezone.now().isoformat()}}
        payment.save()
        quote = self.preview(self.removal())
        self.assert_adds_up(quote)
        self.assertEqual(quote['breakdown']['currency'], 'JPY')
        self.assertEqual(self.rows(quote)['coach'], (6300, 0, -6300))
        self.assertEqual(quote['breakdown']['difference'], -6300)

    # -- option price tags -----------------------------------------------

    def prices(self):
        response = self.api.get(self.url_prices, {'reservation_id': self.reservation.pk})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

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
        self.assertEqual(prices['coaches'][str(self.coach.pk)], 1400)
        self.assertEqual(prices['templates'][str(self.booking.pk)], {str(full.pk): 8000, str(unpriced.pk): None})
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
        self.assertEqual((prices['currency'], prices['coaches'][str(self.coach.pk)]), ('JPY', 6300))

    def test_option_prices_do_not_guess_unrecorded_or_unconfigured_fees(self):
        self.imported_without_coach_fee()
        other = Coach.objects.create(client=self.tenant, name='QA另一教練', languages=['zh'], customer_selectable=True)
        other.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=other, resort=self.resort_a)
        prices = self.prices()
        self.assertIsNone(prices['coaches'][str(other.pk)])
        self.assertIsNone(prices['equipment'])

    def test_option_prices_follow_order_edit_scope(self):
        finance_only = self.staff('qa-prices-finance', ['order_payments'])
        response = finance_only.get(self.url_prices, {'reservation_id': self.reservation.pk})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.api.get(self.url_prices, {'reservation_id': 999999}).status_code, 404)
        self.assertEqual(self.api.get(self.url_prices).status_code, 400)
