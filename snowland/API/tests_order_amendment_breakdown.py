import re
from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import QuerySet
from django.test import TestCase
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
        self.assertEqual(quote['items'][0]['original_coach_fee'], {
            'amount': 1400, 'recorded_course_fee': 10000, 'recorded_coach_fee': 0,
            'lessons': [{'booking_id': self.booking.pk, 'course_fee': 8600, 'coach_fee': 1400}]})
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
            # Recorded before the new price replaced the lesson snapshot.
            'lessons': [{'booking_id': self.booking.pk, 'course_fee': 8600, 'coach_fee': 1400}],
        }])
        self.assertNotIn('record_only', details)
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
        # The order ends up unspecified, so the split is only on record.
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee,
                          self.reservation.total_fee, self.reservation.payment_amount), (10000, 0, 10000, 9500))
        self.assertEqual(self.booking.fee_snapshot['deferred_coach_fee'], 1400)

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
        self.assertEqual(self.api.get(self.url_prices, {'reservation_id': 999999}).status_code, 404)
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

    def test_merged_supplement_refund_cannot_exceed_the_confirmed_receipt(self):
        _, first = self.supplemented_refund()
        draft = self.reduction(500)
        self.assertIn('超過可確認的實收餘額', str(self.preview(draft, status=400)))
        # Saving rechecks under the locks even if a preview was issued without the limit.
        with patch('API.order_amendments._check_supplement_refund'):
            quote = self.preview(draft)
        self.assertIn('超過可確認的實收餘額', str(self.confirm(draft, quote, status=400)))
        first.refresh_from_db()
        self.assertEqual((OrderAmendment.objects.count(), first.status), (1, 'refund_account_due'))
        within = self.reduction(300)
        saved = self.confirm(within, self.preview(within))['data']
        self.assertEqual(saved['balance_amount'], -1700)
        merged = OrderAmendment.objects.get(pk=saved['id'])
        self.assertTrue(merged.requires_confirmed_receipt, 'The merged balance keeps its supplement source')

    def test_both_refund_registrations_recheck_the_confirmed_receipt(self):
        self.supplemented_refund()
        draft = self.reduction(500)
        # A balance saved above the limit must still be refused when it is registered.
        with patch('API.order_amendments._check_supplement_refund'):
            saved = self.confirm(draft, self.preview(draft))['data']
        self.assertEqual(saved['balance_amount'], -1900)
        OrderAmendment.objects.filter(pk=saved['id']).update(status='refund_due')
        row = OrderAmendment.objects.get(pk=saved['id'])

        def register(url, action, **values):
            return self.api.post(self.url.replace('amendment-quote/', url), {
                'amendment_id': row.pk, 'request_key': str(uuid4()), 'expected_updated_at': row.updated_at.isoformat(),
                'action': action, 'note': 'QA核對', **values,
            }, format='json')

        response = register('amendment-balances/', 'confirm_refund', confirmed=True)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('超過可確認的實收餘額', str(response.data))
        module = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})[0]
        ModuleSetting.objects.update_or_create(
            client=self.tenant, module=module, defaults={'settings': {'order_refund_charge_enabled': True}})
        requester = self.staff('qa-refund-request', ['order_payments', 'order_amendment_refund_request'])
        response = requester.post(self.url.replace('amendment-quote/', 'amendment-workflow/'), {
            'amendment_id': row.pk, 'request_key': str(uuid4()), 'expected_updated_at': row.updated_at.isoformat(),
            'action': 'request_refund', 'note': 'QA申請', 'currency': 'TWD', 'expected_amount': 1900,
        }, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('超過可確認的實收餘額', str(response.data))
        row.refresh_from_db()
        self.assertEqual((row.status, row.events.count()), ('refund_due', 0))

    def test_later_refunds_after_a_record_only_supplement_stay_limited(self):
        self.imported_without_coach_fee(received=1000)
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        removal = self.draft(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=True)
        self.assertIn('超過可確認的實收餘額', str(self.preview(removal, status=400)))

    # -- who may record and read the supplement ---------------------------

    def test_coaching_staff_cannot_supplement_even_with_both_permissions(self):
        self.imported_without_coach_fee()
        finance = self.staff('qa-fee-finance-2', ['order_edit', 'order_payments'])
        coaching = self.staff('qa-fee-coaching', ['order_edit', 'order_payments'])
        TenantStaffMembership.objects.filter(user__username='qa-fee-coaching').update(is_coach=True)
        draft = self.removal()
        quote = self.preview(draft, api=finance)
        self.preview(draft, api=coaching, status=403)
        self.confirm(draft, quote, api=coaching, status=403)
        self.assertNotIn('original_coach_fee_available', coaching.get(self.url_options).data['data'])
        self.assert_order_untouched()

    def test_supplement_record_is_hidden_without_payment_permission(self):
        self.imported_without_coach_fee()
        finance = self.staff('qa-fee-writer', ['order_view', 'order_edit', 'order_payments'])
        draft = self.removal(reason='QA機密收據內容')
        self.confirm(draft, self.preview(draft, api=finance), api=finance)
        viewer = self.staff('qa-fee-viewer', ['order_view'])
        order_url = self.url.replace('amendment-quote/', '')
        for url in (order_url, order_url + 'revisions/'):
            with self.subTest(url=url):
                hidden = viewer.get(url)
                self.assertEqual(hidden.status_code, 200, hidden.data)
                text = str(hidden.data)
                for secret in ('QA機密收據內容', 'original_coach_fee', 'recorded_coach_fee'):
                    self.assertNotIn(secret, text)
                visible = str(finance.get(url).data)
                self.assertIn('QA機密收據內容', visible)
        def recorder(api):
            return next(entry['created_by_name'] for entry in api.get(order_url + 'revisions/').data['data']['list']
                        if entry['change_type'] == 'modify')

        self.assertEqual((recorder(viewer), recorder(finance)), ('', 'qa-fee-writer'))
        row = OrderAmendment.objects.get()
        self.assertNotIn('adjustment_details', balance_data(row, staff=True))
        self.assertEqual(balance_data(row, staff=True, include_supplement=True)['adjustment_details']['kind'],
                         'original_coach_fee')
        self.assertIn('QA機密收據內容', str(finance.get(order_url + 'amendment-balances/').data))

    # -- recorded lessons and record-only supplements ---------------------

    def two_lessons(self):
        self.imported_without_coach_fee()
        self.reservation.course_fee, self.reservation.coach_fee = 9100, 900
        self.reservation.save(recalculate_fees=False)
        self.booking.fee_snapshot = {'course': 4100, 'coach': 900, 'coach_fee_known': True, 'addon': None}
        self.booking.save()
        return Booking.objects.create(
            reservation=self.reservation, date=self.day + timedelta(days=1), start_time=time(9), end_time=time(12),
            course_template=self.template,
            fee_snapshot={'course': 5000, 'coach': 0, 'coach_fee_known': False, 'addon': None})

    def two_lesson_draft(self, second, amount, **changes):
        draft = self.removal(amount=amount, **changes)
        draft['changes'][0]['courses'].append({
            'booking_id': second.pk, 'template_id': self.template.pk, 'date': str(second.date),
            'start_time': '09:00', 'end_time': '12:00'})
        return draft

    def test_supplement_fills_only_unrecorded_lessons(self):
        second = self.two_lessons()
        self.assertIn('不可低於', str(self.preview(
            self.two_lesson_draft(second, 800, reprice_coach_fee=False), status=400)))
        draft = self.two_lesson_draft(second, 1400, is_preferred_coach=True, preferred_coach_id=self.coach.pk)
        quote = self.preview(draft)
        self.assertEqual(quote['difference_amount'], 0)
        self.confirm(draft, quote)
        self.booking.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((self.booking.fee_snapshot['course'], self.booking.fee_snapshot['coach']), (4100, 900))
        self.assertEqual((second.fee_snapshot['course'], second.fee_snapshot['coach']), (4500, 500))
        self.assertIs(second.fee_snapshot['coach_fee_known'], True)
        item = self.api.get(self.url_options).data['data']['items'][0]
        self.assertEqual(item['recorded_lesson_coach_fee'], 1400)

    def test_pure_supplement_without_a_coach_change_only_resplits(self):
        self.imported_without_coach_fee()
        for reprice in (False, True):
            draft = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, reprice_coach_fee=reprice,
                               original_coach_fee={'amount': 1400, 'reason': 'QA'})
            quote = self.preview(draft)
            self.assertEqual((quote['difference_amount'], quote['items'][0]['price_mode']), (0, 'preserve'))
        self.assertIn('僅補登拆分', quote['items'][0]['price_note'])
        saved = self.confirm(draft, quote)['data']
        self.assertEqual((saved['balance_amount'], saved['status']), (0, 'no_difference'))
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount),
                         (8600, 1400, 9500))

    def test_supplement_joins_a_recalculation_without_entering_the_new_price(self):
        self.imported_without_coach_fee()
        self.pricing.base_price_off_peak = self.pricing.base_price_peak = 8600
        self.pricing.save()

        def moved_day(amount, **changes):
            draft = self.removal(amount=amount, **changes)
            draft['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))
            return draft

        keep = {'is_preferred_coach': True, 'preferred_coach_id': self.coach.pk}
        for changes in (keep, {**keep, 'reprice_coach_fee': False}):
            plain = self.preview(moved_day(None, **{**changes, 'reprice_coach_fee': False}))
            for amount in (900, 1400):
                with self.subTest(changes=changes, amount=amount):
                    quote = self.preview(moved_day(amount, **changes))
                    self.assert_adds_up(quote)
                    self.assertEqual((quote['difference_amount'], quote['new_total']),
                                     (plain['difference_amount'], plain['new_total']))
                    self.assertEqual((quote['items'][0]['course_fee'], quote['items'][0]['coach_fee']), (8600, 0))
        self.assertIn('只留紀錄', quote['items'][0]['price_note'])
        draft = moved_day(1400, **keep)
        saved = self.confirm(draft, self.preview(draft))['data']
        self.assertEqual((saved['difference_amount'], saved['balance_amount']), (-1400, -1400))
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount),
                         (8600, 0, 8100))
        self.assertEqual(self.booking.fee_snapshot,
                         {'course': 8600, 'coach': 0, 'coach_fee_known': True, 'addon': None})
        entry = OrderAmendment.objects.get().revision.snapshot['adjustment_details']['entries'][0]
        self.assertEqual(entry['lessons'], [{'booking_id': self.booking.pk, 'course_fee': 8600, 'coach_fee': 1400}])
        # The recalculated price holds no designation fee, so removing it later refunds none.
        self.reservation.refresh_from_db()
        removal = moved_day(None)
        self.assertEqual(self.preview(removal)['difference_amount'], 0)

    def test_supplement_with_a_template_change_prices_like_the_plain_change(self):
        self.imported_without_coach_fee()
        other = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA較便宜模板',
                                              duration_hours=3, max_capacity=4)
        other.resorts.add(self.resort_a)
        CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=8000, peak_season_surcharge=0,
                                     additional_person_fee=0, max_capacity=4).templates.add(other)
        drafts = [self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, **extra)
                  for extra in ({}, {'original_coach_fee': {'amount': 1400, 'reason': 'QA'}})]
        for draft in drafts:
            draft['changes'][0]['courses'][0]['template_id'] = other.pk
        plain, supplemented = map(self.preview, drafts)
        self.assertEqual((supplemented['new_total'], supplemented['difference_amount']),
                         (plain['new_total'], plain['difference_amount']))
        self.confirm(drafts[1], supplemented)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee), (8000, 0))

    # -- unspecified orders keep their recorded fees ----------------------

    def completed_pay(self, coach=None):
        """Payroll of the coach teaching the lesson, computed on a completed copy that is rolled back."""
        coach = coach or self.coach
        with transaction.atomic():
            # A plain QuerySet skips the release on a coach change, so payroll sees the fees as they were left.
            QuerySet(Reservation).filter(pk=self.reservation.pk).update(status='completed', preferred_coach=coach)
            statement = calculate_payroll_statement(
                coach=coach, campus=self.campus_a, period_start=self.day, period_end=self.day)
            lines = sorted((line.line_type, int(line.total_amount)) for line in statement.lines.all())
            transaction.set_rollback(True)
        return lines

    def pay_rule(self):
        CoachPayRule.objects.create(coach=self.coach, discipline='ski', hourly_rate=1000, specified_fee=350)
        CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', hourly_rate=1000, specified_fee=350)

    def unspecified_import(self):
        self.imported_without_coach_fee()
        removal = self.removal(amount=None, reprice_coach_fee=False)
        self.confirm(removal, self.preview(removal))
        self.reservation.refresh_from_db()

    def test_supplement_on_an_unspecified_order_leaves_payroll_unchanged(self):
        self.pay_rule()
        self.unspecified_import()
        before = self.completed_pay()
        self.assertEqual(before, [('course', 3000)])
        record = self.draft(is_preferred_coach=False, preferred_coach_id=None,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        self.assertEqual(self.completed_pay(), before)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount),
                         (10000, 0, 9500))
        self.assertEqual((self.booking.fee_snapshot['course'], self.booking.fee_snapshot['coach'],
                          self.booking.fee_snapshot['deferred_coach_fee']), (10000, 0, 1400))
        entry = OrderRevision.objects.latest('version').snapshot['adjustment_details']['entries'][0]
        self.assertEqual(entry['lessons'], [{'booking_id': self.booking.pk, 'course_fee': 8600, 'coach_fee': 1400}])

        # Designating again keeps the agreed price; removing it later refunds from the record.
        again = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk)
        self.confirm(again, self.preview(again))
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee), (10000, 0))
        removal = self.draft(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=True)
        quote = self.preview(removal)
        self.assert_adds_up(quote)
        self.assertEqual((quote['difference_amount'], self.rows(quote)['coach'], self.rows(quote)['course']),
                         (-1400, (1400, 0, -1400), (8600, 8600, 0)))
        self.confirm(removal, quote)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount),
                         (8600, 0, 8100))
        self.assertNotIn('deferred_coach_fee', self.booking.fee_snapshot)

    def test_designating_with_a_difference_does_not_charge_the_recorded_fee_twice(self):
        self.unspecified_import()
        record = self.draft(is_preferred_coach=False, preferred_coach_id=None,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        again = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, reprice_coach_fee=True)
        quote = self.preview(again)
        self.assertEqual(quote['difference_amount'], 0)
        self.confirm(again, quote)
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee), (8600, 1400))

    def test_designated_order_refunds_correctly_after_a_pure_supplement(self):
        self.imported_without_coach_fee()
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        removal = self.draft(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=True)
        quote = self.preview(removal)
        self.assertEqual((quote['difference_amount'], self.rows(quote)['coach']), (-1400, (1400, 0, -1400)))
        self.confirm(removal, quote)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.reservation.payment_amount),
                         (8600, 0, 8100))
        self.assertNotIn('supplement_shift', self.booking.fee_snapshot)

    # -- a supplement saved first, then a separate change ------------------

    def record_supplement(self):
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        self.reservation.refresh_from_db()

    def saved_outcome(self, draft, *, supplement_first=False, **fields):
        """Quote and save a draft on a copy that is rolled back."""
        with transaction.atomic():
            if supplement_first:
                self.record_supplement()
            quote = self.preview(draft)
            saved = self.confirm(draft, quote, **fields)['data']
            reservation = Reservation.objects.get(pk=self.reservation.pk)
            outcome = {
                'quote': (quote['new_total'], quote['difference_amount']),
                'saved': (saved['difference_amount'], saved['balance_amount'], saved['status']),
                'order': (reservation.course_fee, reservation.coach_fee, reservation.total_fee,
                          reservation.payment_amount),
                'members': self.member_amounts(),
            }
            transaction.set_rollback(True)
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        return outcome

    def designated(self, **changes):
        return self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, **changes)

    def next_day(self, draft):
        draft['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))
        return draft

    def list_price(self, amount):
        self.pricing.base_price_off_peak = self.pricing.base_price_peak = amount
        self.pricing.save()

    def test_removing_the_designation_after_a_supplement_keeps_payroll_at_the_control_amount(self):
        self.pay_rule()
        self.imported_without_coach_fee()
        EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=4, price=350)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助')
        equipment = {'equipment': 'purchaseAssistanceTime', 'equipment_assistance_time_slot_id': slot.pk}
        # Bought equipment assistance has its own paid hours, whatever the designation does.
        for changes, difference, assistance in (({}, 0, []), (equipment, 350, [('assistance', 500)])):
            unspecified_pay = [*assistance, ('course', 3000)]
            removal = self.draft(is_preferred_coach=False, preferred_coach_id=None, **changes)
            with self.subTest(changes=changes), transaction.atomic():
                control = self.saved_outcome(removal)
                self.record_supplement()
                self.assertEqual(self.completed_pay(), [('course', 3000), ('specified', 350)])
                quote = self.preview(removal)
                self.assert_adds_up(quote)
                self.assertEqual(quote['difference_amount'], difference)
                self.assertEqual(self.rows(quote)['coach'], (0, 0, 0))
                self.assertIn('移回紀錄，' + ('不另計指定費' if difference else '應收不變'),
                              quote['items'][0]['price_note'])
                saved = self.confirm(removal, quote)['data']
                self.assertEqual((saved['difference_amount'], saved['balance_amount']),
                                 control['saved'][:2])
                self.reservation.refresh_from_db()
                self.booking.refresh_from_db()
                self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee,
                                  self.reservation.total_fee, self.reservation.payment_amount), control['order'])
                self.assertEqual((self.booking.fee_snapshot['coach'], self.booking.fee_snapshot['deferred_coach_fee']),
                                 (0, 1400))
                self.assertNotIn('supplement_shift', self.booking.fee_snapshot)
                self.assertEqual(self.member_amounts(), control['members'])
                self.assertEqual(self.completed_pay(), unspecified_pay)

                # The recorded fee can still be refunded: designate again, then remove it with the difference.
                again = self.designated(**changes)
                self.confirm(again, self.preview(again))
                refund = self.draft(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=True,
                                    **changes)
                quote = self.preview(refund)
                self.assertEqual((quote['difference_amount'], self.rows(quote)['coach']), (-1400, (1400, 0, -1400)))
                self.confirm(refund, quote)
                self.reservation.refresh_from_db()
                self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee,
                                  self.reservation.payment_amount), (8600, 0, 8100 + difference))
                self.assertEqual(self.completed_pay(), unspecified_pay)
                transaction.set_rollback(True)
            self.reservation.refresh_from_db()
            self.booking.refresh_from_db()

    def test_rescheduling_after_a_supplement_does_not_charge_the_recorded_split_again(self):
        self.imported_without_coach_fee()
        for price, expected in ((10000, (9500, 0)), (8600, (8100, -1400))):
            with self.subTest(price=price):
                self.list_price(price)
                draft = self.next_day(self.designated())
                control = self.saved_outcome(draft)
                self.assertEqual(control['quote'], expected)
                after = self.saved_outcome(draft, supplement_first=True)
                self.assertEqual(after, control)
                self.assertEqual(after['saved'][1], expected[1])

    def test_other_recalculations_after_a_supplement_match_the_plain_change(self):
        self.imported_without_coach_fee()
        Coach.objects.filter(pk=self.coach.pk).update(languages=['zh', 'en'])
        other = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA另一模板',
                                              duration_hours=3, max_capacity=4)
        other.resorts.add(self.resort_a)
        CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=8000, peak_season_surcharge=0,
                                     additional_person_fee=0, max_capacity=4).templates.add(other)
        template = self.designated()
        template['changes'][0]['courses'][0]['template_id'] = other.pk
        added = self.designated()
        added['changes'][0]['courses'].append({
            'booking_id': None, 'template_id': self.template.pk, 'date': str(self.day + timedelta(days=2)),
            'start_time': '09:00', 'end_time': '12:00'})
        for name, draft in (('template', template), ('people', self.designated(number_of_people=2)),
                            ('language', self.designated(language='en')),
                            ('discount', self.designated(discount_amount=700)), ('added lesson', added)):
            with self.subTest(name):
                control = self.saved_outcome(draft)
                after = self.saved_outcome(draft, supplement_first=True)
                self.assertEqual((after['quote'], after['saved']), (control['quote'], control['saved']))
                self.assertEqual(after['order'][2:], control['order'][2:])
                if name != 'added lesson':  # Adding a lesson keeps the old split on the original one.
                    self.assertEqual(after, control)

    def test_removing_lessons_after_a_two_lesson_supplement_matches_the_plain_change(self):
        second = self.two_lessons()

        def draft(*kept, move=False):
            value = self.designated()
            rows = {
                self.booking.pk: value['changes'][0]['courses'][0],
                second.pk: {'booking_id': second.pk, 'template_id': self.template.pk, 'date': str(second.date),
                            'start_time': '09:00', 'end_time': '12:00'},
            }
            value['changes'][0]['courses'] = [dict(rows[pk]) for pk in kept]
            value['changes'][0]['removed_booking_ids'] = [pk for pk in rows if pk not in kept]
            if move:
                value['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=4))
            return value

        def record():
            value = self.two_lesson_draft(second, 1400, is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                                          reprice_coach_fee=False)
            self.confirm(value, self.preview(value))

        both = (self.booking.pk, second.pk)
        for kept, move in ((both, True), ((self.booking.pk,), False), ((self.booking.pk,), True),
                           ((second.pk,), False), ((second.pk,), True)):
            with self.subTest(kept=kept, move=move):
                change = draft(*kept, move=move)
                control = self.saved_outcome(change)
                with transaction.atomic():
                    record()
                    after = self.saved_outcome(change)
                    transaction.set_rollback(True)
                self.assertEqual((after['quote'], after['saved'], after['order'][2:]),
                                 (control['quote'], control['saved'], control['order'][2:]))

    def test_changing_the_coach_after_a_supplement_prices_like_one_submission(self):
        """Without a supplement these are refused: the original fee is unknown."""
        self.imported_without_coach_fee()
        self.list_price(8600)
        other = Coach.objects.create(client=self.tenant, name='QA另一教練', languages=['zh'], customer_selectable=True)
        other.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=other, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=other, course_type=self.reservation.course_type,
                                        price_level='Lv1', ability_levels=['no_exp'])
        record = {'original_coach_fee': {'amount': 1400, 'reason': 'QA'}}
        switched = {'is_preferred_coach': True, 'preferred_coach_id': other.pk}
        removed = {'is_preferred_coach': False, 'preferred_coach_id': None}
        for name, changes, expected in (('switch and reschedule', switched, (9500, 0)),
                                        ('remove and reschedule', removed, (8100, -1400))):
            with self.subTest(name):
                together = self.saved_outcome(self.next_day(self.draft(**changes, **record)))
                after = self.saved_outcome(self.next_day(self.draft(**changes)), supplement_first=True)
                self.assertEqual(after['quote'], expected)
                self.assertEqual((together['quote'], together['order']), (after['quote'], after['order']))
        # At the agreed price the split goes back on record with the original coach. Charging the
        # difference instead bills the new coach's designation fee against the recorded one.
        for reprice, order in ((False, (10000, 0, 10000, 9500)), (True, (8600, 1400, 10000, 9500))):
            with self.subTest(reprice=reprice):
                after = self.saved_outcome(self.draft(reprice_coach_fee=reprice, **switched), supplement_first=True)
                self.assertEqual((after['quote'], after['order']), ((9500, 0), order))

    def test_repriced_resort_move_after_a_supplement_does_not_add_the_split(self):
        self.imported_without_coach_fee()
        target = Resorts.objects.create(client=self.tenant, name='qa-destination', display_name='QA目標雪場')
        self.campus_a.resorts.add(target)
        self.template.resorts.add(target)
        CoursePricing.objects.create(resort=target, base_price_off_peak=10000, peak_season_surcharge=0,
                                     additional_person_fee=0, max_capacity=4).templates.add(self.template)
        ResortFee.objects.create(resort=target, fee_type='coach_general', price=1400)
        CoachResort.objects.create(coach=self.coach, resort=target)
        draft = self.designated(resort_id=target.pk, reprice_resort=True)
        # Without a supplement an imported order with an unknown fee cannot move, so check the amounts directly.
        self.assertIn('原匯入費用來源不明', str(self.preview(draft, status=400)))
        after = self.saved_outcome(draft, supplement_first=True, resort_operations_reviewed=True)
        self.assertEqual((after['quote'], after['saved'], after['order']),
                         ((9500, 0), (0, 0, 'no_difference'), (10000, 0, 10000, 9500)))

    # -- the designated coach is replaced outside the amendment dialog -------

    def substitute(self, *, automatic=True):
        coach = Coach.objects.create(client=self.tenant, name='QA替代教練', languages=['zh'],
                                     customer_selectable=True, auto_assignment_enabled=automatic)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.reservation.course_type,
                                        price_level='Lv1', ability_levels=['no_exp'])
        for discipline in ('ski', 'snowboard'):
            CoachPayRule.objects.create(coach=coach, discipline=discipline, hourly_rate=1000, specified_fee=350)
        return coach

    def coach_login(self, coach=None):
        coach = coach or self.coach
        user = User.objects.create_superuser(f'qa-coach-{coach.pk}', f'qa-coach-{coach.pk}@example.test', 'QA-only')
        profile = user.userprofile
        profile.is_coach = profile.is_manager = True
        profile.save()
        Coach.objects.filter(pk=coach.pk).update(user=user)
        api = APIClient()
        api.force_authenticate(user)
        api.force_login(user)
        return api

    def awaiting_confirmation(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(status='pending_coach_confirmation')

    def reject_by_coach(self):
        self.awaiting_confirmation()
        response = self.coach_login().post(f'/api/admin/snowland/coach/confirm/{self.reservation.pk}/',
                                           {'action': 'reject'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def fees(self):
        self.reservation.refresh_from_db()
        return (self.reservation.course_fee, self.reservation.coach_fee, self.reservation.total_fee,
                self.reservation.payment_amount)

    def assert_designation_released(self, coach, members):
        self.assertEqual(self.fees(), (10000, 0, 10000, 9500))
        self.booking.refresh_from_db()
        self.assertEqual((self.booking.fee_snapshot['course'], self.booking.fee_snapshot['coach'],
                          self.booking.fee_snapshot['deferred_coach_fee']), (10000, 0, 1400))
        self.assertNotIn('supplement_shift', self.booking.fee_snapshot)
        self.assertEqual(self.member_amounts(), members)
        self.assertEqual((self.reservation.is_preferred_coach and self.reservation.preferred_coach_id == self.coach.pk,
                          self.completed_pay(coach)), (False, [('course', 3000)]))

    def assert_recorded_fee_still_refunds(self, coach):
        again = self.draft(is_preferred_coach=True, preferred_coach_id=coach.pk)
        self.confirm(again, self.preview(again))
        refund = self.draft(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=True)
        quote = self.preview(refund)
        self.assertEqual((quote['difference_amount'], self.rows(quote)['coach']), (-1400, (1400, 0, -1400)))

    def test_rejection_after_a_supplement_pays_the_automatic_substitute_like_the_control(self):
        self.pay_rule()
        self.imported_without_coach_fee()
        substitute = self.substitute()
        members = self.member_amounts()
        for supplement in (False, True):
            with self.subTest(supplement=supplement), transaction.atomic():
                if supplement:
                    self.record_supplement()
                self.reject_by_coach()
                self.reservation.refresh_from_db()
                self.assertEqual((self.reservation.preferred_coach_id, self.reservation.is_preferred_coach),
                                 (substitute.pk, False))
                self.assertEqual(self.completed_pay(substitute), [('course', 3000)])
                self.assertEqual(self.fees(), (10000, 0, 10000, 9500))
                if supplement:
                    self.assert_designation_released(substitute, members)
                    self.assert_recorded_fee_still_refunds(substitute)
                transaction.set_rollback(True)
            self.reservation.refresh_from_db()
            self.booking.refresh_from_db()

    def test_manual_assignment_after_a_rejected_supplement_pays_like_the_control(self):
        self.pay_rule()
        self.imported_without_coach_fee()
        substitute = self.substitute(automatic=False)
        members = self.member_amounts()
        self.record_supplement()
        order_url = f'/api/admin/snowland/orders/{self.group.pk}/'
        change = {'action': 'save',
                  'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': substitute.pk}]}
        # The console never replaces a customer's designated coach directly.
        self.assertEqual(self.api.put(order_url, change, format='json').status_code, 400)
        self.assertEqual(self.fees(), (8600, 1400, 10000, 9500))
        self.reject_by_coach()
        self.reservation.refresh_from_db()
        self.assertIsNone(self.reservation.preferred_coach_id)
        response = self.api.put(order_url, change, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_designation_released(substitute, members)
        self.assert_recorded_fee_still_refunds(substitute)

    def test_rejection_keeps_a_designation_fee_recorded_before_the_supplement(self):
        second = self.two_lessons()
        record = self.two_lesson_draft(second, 2800, is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                                       reprice_coach_fee=False)
        self.confirm(record, self.preview(record))
        before = self.fees()
        moved = sum((row.fee_snapshot or {}).get('supplement_shift', 0)
                    for row in Booking.objects.filter(reservation=self.reservation))
        self.assertGreater(moved, 0)
        self.reject_by_coach()
        self.assertEqual(self.fees(), (before[0] + moved, before[1] - moved, *before[2:]))
        self.assertGreater(self.reservation.coach_fee, 0)

    def legacy_post(self, api, path, body):
        response = api.post(f'/control/{path}', body, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_legacy_rejection_releases_a_supplemented_designation(self):
        self.pay_rule()
        self.imported_without_coach_fee()
        substitute = self.substitute()
        members = self.member_amounts()
        self.record_supplement()
        self.awaiting_confirmation()
        result = self.legacy_post(self.coach_login(), 'api/manager/coach_confirm_course/',
                                  {'reservation_id': self.reservation.pk, 'action': 'reject'})
        self.assertTrue(result['success'], result)
        self.assert_designation_released(substitute, members)

    def test_legacy_leave_approval_releases_a_supplemented_designation(self):
        self.pay_rule()
        self.imported_without_coach_fee()
        substitute = self.substitute()
        members = self.member_amounts()
        self.record_supplement()
        leave = CoachLeaveRequest.objects.create(coach=self.coach, start_date=self.day, end_date=self.day,
                                                 reason='QA')
        leave.affected_reservations.set([self.reservation])
        reviewer = self.coach_login(substitute)
        result = self.legacy_post(reviewer, 'coach/leave_review/',
                                  {'request_id': leave.pk, 'action': 'approve', 'review_comment': 'QA'})
        self.assertTrue(result['success'], result)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.preferred_coach_id, substitute.pk)
        # This legacy path leaves the designation flag on; the fee still goes back on record.
        self.assertEqual(self.fees(), (10000, 0, 10000, 9500))
        self.assertEqual((self.member_amounts(), self.completed_pay(substitute)), (members, [('course', 3000)]))

    def test_legacy_coach_change_releases_a_supplemented_designation(self):
        self.pay_rule()
        self.imported_without_coach_fee()
        substitute = self.substitute()
        members = self.member_amounts()
        self.record_supplement()
        api = self.coach_login(substitute)
        for action in ('save', 'schedule'):
            for new_coach in (substitute.pk, None):
                with self.subTest(action=action, new_coach=new_coach), transaction.atomic():
                    result = self.legacy_post(api, 'api/manager/all_course_permission/', {
                        'id': self.group.pk, 'action': action,
                        'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': new_coach}]})
                    self.assertEqual(result['code'], 100, result)
                    self.assertEqual(self.fees(), (10000, 0, 10000, 9500))
                    self.assertEqual((self.member_amounts(), self.completed_pay(substitute)),
                                     (members, [('course', 3000)]))
                    transaction.set_rollback(True)
                self.reservation.refresh_from_db()
        # Saving the same coach again changes nothing.
        self.legacy_post(api, 'api/manager/all_course_permission/', {
            'id': self.group.pk, 'action': 'save',
            'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': self.coach.pk}]})
        self.assertEqual(self.fees(), (8600, 1400, 10000, 9500))

    # -- members keep seeing their original amounts ------------------------

    def member_amounts(self):
        member = APIClient()
        member.force_authenticate(self.group.user)
        member.force_login(self.group.user)
        base = f'/booking/{self.tenant.internal_code}/api/'
        history = member.get(base + 'reservation-history/')
        self.assertEqual(history.status_code, 200, history.data)
        row = history.data['history'][0]['reservations'][0]
        info = member.get(base + 'payment-info/', {'reservation_group': self.group.pk})
        self.assertEqual(info.status_code, 200, info.data)
        detail = info.data['order_details'][0]
        chat = payment_snapshot_for_groups(self.tenant, [self.group.pk], recheck_capacity=False)
        line = chat['groups'][0]['details'][0]
        return {(value['course_fee'], value['coach_fee']) for value in (row, detail, line)}

    def test_members_do_not_see_a_supplement_on_a_designated_order(self):
        self.imported_without_coach_fee()
        before = self.member_amounts()
        self.assertEqual(before, {(10000, 0)})
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        self.assertEqual(self.member_amounts(), before)
        # Removing the designation at the agreed price keeps the staff split and the member view.
        removal = self.draft(is_preferred_coach=False, preferred_coach_id=None)
        self.confirm(removal, self.preview(removal))
        self.assertEqual(self.member_amounts(), before)

    def test_members_do_not_see_a_supplement_on_an_unspecified_order(self):
        self.unspecified_import()
        before = self.member_amounts()
        record = self.draft(is_preferred_coach=False, preferred_coach_id=None,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        self.assertEqual((before, self.member_amounts()), ({(10000, 0)}, {(10000, 0)}))

    # -- a pure supplement ignores the coach's current state ----------------

    def test_pure_supplement_survives_an_unavailable_original_coach(self):
        self.imported_without_coach_fee()
        Coach.objects.filter(pk=self.coach.pk).update(availability_status='unavailable', languages=['ja'])
        self.coach.campuses.clear()
        CoachResort.objects.filter(coach=self.coach).delete()
        before = self.schedule_state()
        options = self.api.get(self.url_options).data['data']['items'][0]
        self.assertTrue(next(row for row in options['coaches'] if row['id'] == self.coach.pk)['unavailable'])
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        editor = self.staff('qa-gone-editor', ['order_edit'])
        self.preview(record, api=editor, status=403)
        self.confirm(record, self.preview(record))
        self.assertEqual(self.schedule_state(), before)
        self.assertEqual(self.reservation.coach_fee, 1400)
        # Any other change still checks the coach.
        change = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, discount_amount=600)
        self.assertIn('不符合校區', str(self.preview(change, status=400)))

    def test_unavailable_coach_does_not_bypass_the_receipt_check(self):
        row, record = self.open_refund_then_supplement()
        Coach.objects.filter(pk=self.coach.pk).update(availability_status='unavailable')
        self.assertIn('超過可確認的實收餘額', str(self.preview(record, status=400)))

    # -- resending ---------------------------------------------------------

    def test_resending_a_supplement_is_idempotent(self):
        self.imported_without_coach_fee()
        draft = self.removal()
        body = {**draft, 'quote_token': self.preview(draft)['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA改單', 'confirmed': True}
        first = self.api.post(self.url_confirm, body, format='json')
        again = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual((first.status_code, again.status_code), (201, 200), again.data)
        self.assertEqual(first.data['data']['id'], again.data['data']['id'])
        self.assertEqual(OrderAmendment.objects.count(), 1)
        self.assertEqual(OrderRevision.objects.filter(
            snapshot__adjustment_details__kind='original_coach_fee').count(), 1)
        body['changes'][0]['original_coach_fee']['amount'] = 1000
        self.assertEqual(self.api.post(self.url_confirm, body, format='json').status_code, 409)

    def test_failed_save_rolls_back_the_whole_supplement(self):
        self.imported_without_coach_fee()
        draft = self.removal()
        quote = self.preview(draft)
        with patch('booking.amendment_notifications.prepare_amendment_notice', side_effect=RuntimeError('QA')):
            with self.assertRaises(RuntimeError):
                self.confirm(draft, quote)
        self.assert_order_untouched()

    # -- fee categories ---------------------------------------------------

    def test_known_designation_change_stays_on_its_row_beside_an_unrecorded_group(self):
        known = {'reservation_id': 2, 'previous_fees': {'course': 5000, 'coach': 0, 'addon': None, 'equipment': 0,
                 'language': 0, 'discount': 0}, 'previous_amount': 5000, 'course_fee': 5000, 'coach_fee': 1400,
                 'addon_fee': None, 'equipment_fee': 0, 'language_fee': 0, 'discount_amount': 0, 'new_amount': 6400,
                 'photography': False, 'coach_fee_known': True}
        unknown = {**known, 'reservation_id': 1, 'previous_fees': {**known['previous_fees'], 'coach': 900},
                   'previous_amount': 5900, 'coach_fee': 900, 'new_amount': 5900, 'coach_fee_known': False}
        breakdown = price_breakdown([unknown, known], previous_total=10900, new_total=12300, settlement={}, paid=True)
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

    def test_recorded_lesson_fee_is_not_moved_into_the_course_fee(self):
        second = self.two_lessons()
        quote = self.preview(self.two_lesson_draft(second, None, reprice_coach_fee=False))
        self.assert_adds_up(quote)
        self.assertEqual(self.rows(quote)['coach'], (900, 900, 0))
        self.assertEqual(self.rows(quote)['course'], (9100, 9100, 0))
        self.assertTrue(quote['breakdown']['coach_fee_unrecorded'])

    def test_each_supplemented_lesson_is_audited_before_a_repricing(self):
        second = self.two_lessons()
        draft = self.two_lesson_draft(second, 1400)
        self.confirm(draft, self.preview(draft))
        second.refresh_from_db()
        self.assertEqual(second.fee_snapshot['coach'], 0, 'The new price replaced the lesson snapshot')
        entry = OrderAmendment.objects.get().revision.snapshot['adjustment_details']['entries'][0]
        self.assertEqual(entry['lessons'], [{'booking_id': second.pk, 'course_fee': 4500, 'coach_fee': 500}])

    # -- refunds already open before a supplement -------------------------

    def open_refund_then_supplement(self, *, received=1700):
        """An ordinary 1,900 refund exists first; the fee is supplemented afterwards without a difference."""
        self.imported_without_coach_fee(received=received)
        self.pricing.base_price_off_peak = self.pricing.base_price_peak = 10000
        self.pricing.save()
        reduction = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk, discount_amount=2400)
        saved = self.confirm(reduction, self.preview(reduction))['data']
        self.assertEqual(saved['balance_amount'], -1900)
        self.assertFalse(OrderAmendment.objects.get().requires_confirmed_receipt)
        self.reservation.refresh_from_db()
        return OrderAmendment.objects.get(), self.draft(
            is_preferred_coach=True, preferred_coach_id=self.coach.pk,
            original_coach_fee={'amount': 1400, 'reason': 'QA'})

    def test_supplement_is_blocked_while_an_older_refund_exceeds_the_receipt(self):
        row, record = self.open_refund_then_supplement()
        message = str(self.preview(record, status=400))
        self.assertIn('原有待退款 TWD 1,900', message)
        self.assertIn('超過可確認的實收餘額 TWD 1,700', message)
        with patch('API.order_amendments._check_preserved_refunds'):
            quote = self.preview(record)
        self.assertIn('超過可確認的實收餘額', str(self.confirm(record, quote, status=400)))
        self.assertEqual(OrderAmendment.objects.count(), 1)

    def test_neither_refund_flow_settles_an_older_balance_after_a_supplement(self):
        row, record = self.open_refund_then_supplement()
        # Even a supplement that slipped past the preview cannot let the older balance settle.
        with patch('API.order_amendments._check_preserved_refunds'):
            self.confirm(record, self.preview(record))
        row.refresh_from_db()
        self.assertEqual((row.status, row.balance_amount), ('refund_account_due', -1900))
        self.assertTrue(row.requires_confirmed_receipt)
        OrderAmendment.objects.filter(pk=row.pk).update(status='refund_due')

        def register(api, url, action, **values):
            row.refresh_from_db()
            response = api.post(self.url.replace('amendment-quote/', url), {
                'amendment_id': row.pk, 'request_key': str(uuid4()), 'expected_updated_at': row.updated_at.isoformat(),
                'action': action, 'note': 'QA核對', **values,
            }, format='json')
            self.assertEqual(response.status_code, 409, response.data)
            self.assertIn('超過可確認的實收餘額', str(response.data))

        register(self.api, 'amendment-balances/', 'confirm_refund', confirmed=True)
        module = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})[0]
        ModuleSetting.objects.update_or_create(
            client=self.tenant, module=module, defaults={'settings': {'order_refund_charge_enabled': True}})
        staff = self.staff('qa-refund-flow', ['order_payments', 'order_amendment_refund_request',
                                              'order_amendment_refund_review'])
        money = {'currency': 'TWD', 'expected_amount': 1900}
        register(staff, 'amendment-workflow/', 'request_refund', **money)
        # Requested or approved before the supplement: approving and recording are checked again.
        for earlier, action, extra in (
                (('request_refund',), 'approve_refund', {}),
                (('approve_refund',), 'record_refund', {'confirmed': True, 'external_reference': 'QA-1'})):
            for name in earlier:
                row.events.create(action=name, request_key=uuid4(), request_fingerprint='qa', actor=self.manager,
                                  previous_status='refund_due', status='refund_due', payload={})
            register(staff, 'amendment-workflow/', action, **money, **extra)
        row.refresh_from_db()
        self.assertEqual((row.status, row.settled_at), ('refund_due', None))

    def test_supplement_keeps_an_older_refund_within_the_receipt(self):
        row, record = self.open_refund_then_supplement(received=1900)
        self.confirm(record, self.preview(record))
        row.refresh_from_db()
        self.assertEqual((row.status, row.balance_amount), ('refund_account_due', -1900))

    # -- a pure supplement records fees only ------------------------------

    def schedule_state(self):
        self.reservation.refresh_from_db()
        self.booking.refresh_from_db()
        row = self.reservation
        return (row.status, row.preferred_coach_id, row.is_preferred_coach, row.assignment_unpublished_until,
                self.booking.is_scheduled)

    def test_pure_supplement_keeps_an_accepted_designation(self):
        self.imported_without_coach_fee()
        Coach.objects.filter(pk=self.coach.pk).update(availability_status='passive')
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True)
        before = self.schedule_state()
        self.assertEqual(before[0], 'manually_assigned')
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        saved = self.confirm(record, self.preview(record))['data']
        self.assertEqual(self.schedule_state(), before)
        self.assertEqual((self.reservation.course_fee, self.reservation.coach_fee, self.booking.fee_snapshot['coach']),
                         (8600, 1400, 1400))
        self.assertTrue(saved['adjustment_details']['record_only'])
        self.assertIn('沒有通知客人', saved['notice'])
        self.assertFalse(NotificationDelivery.objects.filter(group=self.group).exists())

    def test_pure_supplement_does_not_publish_an_automatic_assignment_early(self):
        self.imported_without_coach_fee()
        deadline = timezone.now() + timedelta(days=5)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            is_preferred_coach=False, status='auto_assigned', assignment_unpublished_until=deadline)
        Booking.objects.filter(pk=self.booking.pk).update(is_scheduled=True)
        before = self.schedule_state()
        record = self.draft(is_preferred_coach=False, preferred_coach_id=None,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        self.assertEqual(self.schedule_state(), before)
        self.assertEqual(self.reservation.assignment_unpublished_until, deadline)
        self.assertFalse(Reservation.objects.filter(visible_assignments(), pk=self.reservation.pk).exists())

    # -- supplemented amounts stay with finance ---------------------------

    def numbers(self, value):
        if isinstance(value, dict):
            return set().union(*map(self.numbers, value.values()), set())
        if isinstance(value, (list, tuple)):
            return set().union(*map(self.numbers, value), set())
        if isinstance(value, bool):
            return set()
        if isinstance(value, (int, float, Decimal)):
            return {int(value)}
        if isinstance(value, str) and re.fullmatch(r'-?\d+(\.\d+)?', value):
            return {int(float(value))}
        return set()

    def test_supplemented_amounts_are_unreadable_without_payment_permission(self):
        self.imported_without_coach_fee()
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 1400, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        viewer = self.staff('qa-mask-viewer', ['order_view'])
        editor = self.staff('qa-mask-editor', ['order_view', 'order_edit'])
        finance = self.staff('qa-mask-finance', ['order_view', 'order_edit', 'order_payments'])
        order_url = self.url.replace('amendment-quote/', '')
        unchanged = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk)
        change = self.draft(is_preferred_coach=False, preferred_coach_id=None, reprice_coach_fee=True)

        def responses(api, *, editing):
            calls = {
                'detail': api.get(order_url), 'list': api.get(order_url.rsplit('/', 2)[0] + '/'),
                'revisions': api.get(order_url + 'revisions/'),
            }
            if editing:
                calls['options'] = api.get(self.url_options)
                calls['prices'] = api.get(self.url_prices, {'reservation_id': self.reservation.pk})
                calls['quote'] = api.post(self.url, unchanged, format='json')
            for name, response in calls.items():
                self.assertEqual(response.status_code, 200, (name, response.data))
            return {name: response.data for name, response in calls.items()}

        for api, editing in ((viewer, False), (editor, True)):
            for name, data in responses(api, editing=editing).items():
                with self.subTest(editing=editing, response=name):
                    self.assertFalse(self.numbers(data) & {1400, 8600}, data)
        for name, data in responses(finance, editing=True).items():
            if name != 'prices':
                with self.subTest(finance=name):
                    self.assertTrue(({1400} if name == 'options' else {1400, 8600}) <= self.numbers(data))
        # A repriced preview by an editor still hides the split.
        repriced = editor.post(self.url, change, format='json').data['data']
        item = repriced['items'][0]
        self.assertEqual((item['course_fee'], item['coach_fee'], item['coach_fee_change']), (None, None, None))
        self.assertEqual(self.rows(repriced)['course'], (10000, 8600, -1400))
        self.assertNotIn('coach', self.rows(repriced))

    def test_option_prices_hide_the_reprice_difference_after_a_supplement(self):
        self.imported_without_coach_fee()
        other = Coach.objects.create(client=self.tenant, name='QA另一教練', languages=['zh'], customer_selectable=True)
        other.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=other, resort=self.resort_a)
        record = self.draft(is_preferred_coach=True, preferred_coach_id=self.coach.pk,
                            original_coach_fee={'amount': 900, 'reason': 'QA'})
        self.confirm(record, self.preview(record))
        editor = self.staff('qa-mask-prices', ['order_edit'])
        data = editor.get(self.url_prices, {'reservation_id': self.reservation.pk}).data['data']
        self.assertIsNone(data['coach_reprice'][str(other.pk)])
        self.assertEqual(self.prices()['coach_reprice'][str(other.pk)], 500)

    # -- option tags follow the quote -------------------------------------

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
