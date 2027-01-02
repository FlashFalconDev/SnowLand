from copy import deepcopy
from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate, CourseType, DiscountCode
from Resorts.models import EquipmentAssistanceTimeSlot, EquipmentPricingTier, PaymentAccount, PaymentCurrencySettings, ResortFee
from booking import tests_pricing_modes
from booking.api_views import calculate_cart_discount_summary
from booking.discount_dates import HNY_ORDER_DATE_RANGES
from booking.models import ReservationGroup


class CheckoutDiscountScopeTests(TestCase):
    def ski_course_type(self):
        return CourseTemplate.objects.get(pk=self.ski['courses'][0]['courseTemplateId']).course_type

    def setUp(self):
        tests_pricing_modes.PricingModeApiTests.setUp(self)
        self.coach, self.payload = tests_pricing_modes.PricingModeApiTests.selectable_coach_fixture(self)
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        self.ski = self.payload['cart'][0]
        self.ski['courses'][0]['date'] = str(timezone.localdate() + timedelta(days=20))
        self.ski['language'] = 'en'
        self.coach.languages = ['zh', 'en']
        self.coach.save(update_fields=['languages'])
        # Several orders share one slot, so keep a spare qualified coach that is never auto-assigned.
        spare = Coach.objects.create(
            client=self.client_record, name='備用教練', languages=['zh'], availability_status='active',
            auto_assignment_enabled=False,
        )
        CoachResort.objects.create(coach=spare, resort=self.resort)
        CoachCourseLevel.objects.create(
            coach=spare, course_type=self.ski_course_type(), ability_levels=['no_exp'], price_level='Lv1',
        )
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=1000)
        ResortFee.objects.create(resort=self.resort, fee_type='language_en', price=500)
        EquipmentPricingTier.objects.create(resort=self.resort, min_people=1, max_people=3, price=1200)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='測試裝備協助')
        self.ski.update(equipment=True, equipmentOption='extra_time_help', equipmentAssistanceTimeSlotId=slot.pk)

        photo_category = CourseCategory.objects.create(
            client=self.client_record, name='雪地攝影', service_type=CourseCategory.SERVICE_TYPE_PHOTO,
        )
        photo_type = CourseType.objects.create(category=photo_category, name='雪地旅拍')
        photo_template = CourseTemplate.objects.create(
            course_type=photo_type, name='攝影四小時', duration_hours=4, max_capacity=6,
        )
        photo_pricing = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=4000, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=6,
        )
        photo_pricing.templates.add(photo_template)
        self.photo = {
            **self.ski, 'coach': 'any', 'language': 'zh', 'equipment': False,
            'equipmentOption': 'own_equipment', 'courseCategory': photo_category.name,
            'courses': [{
                **self.ski['courses'][0], 'courseTypeId': photo_type.pk,
                'courseTemplateId': photo_template.pk,
            }],
        }

    def configure(self, **settings):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})
        ModuleSetting.objects.update_or_create(
            client=self.client_record, module=module, defaults={'settings': settings},
        )

    def rule(self, code, **overrides):
        return DiscountCode.objects.create(**{
            'client': self.client_record, 'code': code, 'discount_value': 10,
            'discount_type': DiscountCode.DISCOUNT_TYPE_PERCENT,
            'apply_scope': DiscountCode.APPLY_SCOPE_SKI, 'can_combine': True,
            **overrides,
        })

    def bundle(self, **overrides):
        return self.rule('PHOTO-BUNDLE', **{
            'apply_scope': DiscountCode.APPLY_SCOPE_BUNDLE,
            'discount_type': DiscountCode.DISCOUNT_TYPE_AMOUNT,
            'discount_value': 200, 'amount_apply_mode': DiscountCode.AMOUNT_APPLY_MODE_HOUR,
            'is_auto_apply': True, **overrides,
        })

    def preview(self, *items, code='', locale='zh-TW'):
        response = self.api.post('/booking/snowland/api/discount-preview/', {
            **self.payload, 'cart': items, 'discount_code': code, 'checkout_locale': locale,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def submit(self, endpoint, *items, code):
        response = self.api.post(f'/booking/snowland/api/{endpoint}/', {
            **self.payload, 'cart': items, 'discount_code': code,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return ReservationGroup.objects.get(pk=response.data['reservation_group_ids'][0])

    hny_ranges = [{'start': '2027-01-05', 'end': '2027-01-22'}, {'start': '2027-02-15', 'end': '2027-02-28'}]
    hny_now = datetime.fromisoformat('2027-01-02T12:00:00+08:00')

    def hny_cart(self, *days, **fields):
        cart = {**self.ski, 'coach': 'any', 'language': 'zh', 'equipment': False, 'equipmentOption': 'own_equipment'}
        return {**cart, **fields, 'courses': [{**self.ski['courses'][0], 'date': day} for day in days]}

    def hny_rule(self, **overrides):
        return self.rule('2627HNY', discount_value=3, lesson_date_ranges=self.hny_ranges, **overrides)

    def test_hny_six_lessons_discount_and_original_schedule_and_prices(self):
        self.configure(hny_2027_order_lesson_dates=True)
        self.hny_rule()
        days = [f'2027-01-{day}' for day in range(20, 26)]
        cart = self.hny_cart(*days)
        with patch('django.utils.timezone.now', return_value=self.hny_now):
            full_price = self.preview(cart)
            self.assertEqual((full_price["total"], full_price["discount_total"]), (60000, 0))
            quote = self.preview(cart, code='2627HNY')
            self.assertEqual((quote["subtotal"], quote["discount_total"], quote["total"]), (60000, 1800, 58200))
            for endpoint, expected_count in [('create-reservation', 1), ('super-schedule', 6)]:
                with self.subTest(endpoint=endpoint):
                    order = self.submit(endpoint, cart, code='2627HNY')
                    reservations = order.reservations.order_by('pk')
                    self.assertEqual(reservations.count(), expected_count)
                    self.assertEqual(sum(row.course_fee for row in reservations), 60000)
                    self.assertEqual(sum(row.payment_amount for row in reservations), 58200)
                    self.assertEqual(sum(row.discount_amount for row in reservations), 1800)
                    actual_days = [slot.date.isoformat() for row in reservations for slot in row.bookings.all()]
                    self.assertCountEqual(actual_days, days)
                    self.assertEqual(order.booking_contact[HNY_ORDER_DATE_RANGES], self.hny_ranges)

    def test_hny_does_not_cross_payments_or_use_photography_to_qualify(self):
        self.configure(hny_2027_order_lesson_dates=True, discount_course_scope_basis='legacy_group_subtotal')
        self.hny_rule()
        eligible = self.hny_cart('2027-01-22', '2027-01-23')
        rejected = self.hny_cart('2027-01-24')
        photo = deepcopy(self.photo)
        photo['courses'][0]['date'] = '2027-01-22'
        with patch('django.utils.timezone.now', return_value=self.hny_now):
            quote = self.preview(eligible, rejected, photo, code='2627HNY')
            self.assertEqual(quote['item_discount_amounts'], [600, 0, 0])
            self.assertEqual(quote['discount_code_error'], '')
            self.assertIn('分別判定', quote['order_date_notice'])
            self.assertEqual(self.preview(rejected, photo, code='2627HNY')['discount_total'], 0)
            # The historical tenant basis can include add-ons. This campaign still discounts course fees only.
            designated = {**self.ski, 'courses': [{**self.ski['courses'][0], 'date': '2027-01-22'}]}
            quote = self.preview(designated, code='2627HNY')
            self.assertEqual((quote['subtotal'], quote['discount_total']), (12200, 300))
            for endpoint in ('create-reservation', 'super-schedule'):
                with self.subTest(endpoint=endpoint):
                    response = self.api.post(f'/booking/snowland/api/{endpoint}/', {
                        **self.payload, 'cart': [eligible, rejected], 'discount_code': '2627HNY',
                    }, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                    order_ids = response.data['reservation_group_ids']
                    self.assertEqual(len(order_ids), 2)
                    orders = [ReservationGroup.objects.get(pk=pk) for pk in order_ids]
                    self.assertEqual([sum(r.payment_amount for r in row.reservations.all()) for row in orders], [19400, 10000])
                    self.assertEqual([HNY_ORDER_DATE_RANGES in row.booking_contact for row in orders], [True, False])

    def test_hny_boundaries_zero_carts_rollout_and_other_codes(self):
        self.hny_rule()
        self.rule('OTHER-DATES', lesson_date_ranges=self.hny_ranges)
        mixed = self.hny_cart('2027-01-22', '2027-01-23')
        with patch('django.utils.timezone.now', return_value=self.hny_now):
            self.assertIn('分開下單', self.preview(mixed, code='2627HNY')['discount_code_error'])
            response = self.api.get('/booking/snowland/api/client-info/')
            self.assertIs(response.data['hny_order_lesson_dates'], False)
            legacy = self.submit('create-reservation', self.hny_cart('2027-01-21'), code='2627HNY')
            self.assertEqual(legacy.reservations.get().payment_amount, 9700)
            self.configure(hny_2027_order_lesson_dates=True)
            response = self.api.get('/booking/snowland/api/client-info/')
            self.assertIs(response.data['hny_order_lesson_dates'], True)
            self.assertIn('分開下單', self.preview(mixed, code='OTHER-DATES')['discount_code_error'])
            for day in ('2027-01-05', '2027-01-22', '2027-02-15', '2027-02-28'):
                with self.subTest(day=day):
                    self.assertEqual(self.preview(self.hny_cart(day), code='2627HNY')['discount_total'], 300)
            outside = self.hny_cart('2027-01-23', '2027-02-14')
            for locale, text in [('zh-TW', '至少有一堂'), ('en', 'At least one'), ('ja', '1回以上')]:
                quote = self.preview(outside, code='2627HNY', locale=locale)
                self.assertEqual(quote['discount_total'], 0)
                self.assertIn(text, quote['discount_code_error'])
            for endpoint in ('create-reservation', 'super-schedule'):
                response = self.api.post(f'/booking/snowland/api/{endpoint}/', {
                    **self.payload, 'cart': [outside], 'discount_code': '2627HNY',
                }, format='json')
                self.assertEqual(response.status_code, 400, response.data)
            legacy.refresh_from_db()
            self.assertEqual(legacy.reservations.get().payment_amount, 9700)
            self.assertNotIn(HNY_ORDER_DATE_RANGES, legacy.booking_contact)

    def test_hny_cutoff_per_payment_rounding_and_existing_checkout_cap(self):
        self.configure(hny_2027_order_lesson_dates=True)
        rule = self.hny_rule()
        self.ski_course_type().templates.get(pk=self.ski['courses'][0]['courseTemplateId']).pricing_options.update(base_price_off_peak=10033)
        carts = (self.hny_cart('2027-02-15'), self.hny_cart('2027-02-16'))
        with patch('django.utils.timezone.now', return_value=datetime.fromisoformat('2027-01-31T23:59:59+08:00')):
            self.assertEqual(self.preview(*carts, code='2627HNY')['item_discount_amounts'], [300, 300])
            rule.max_discount_amount = 451
            rule.save(update_fields=['max_discount_amount'])
            quote = self.preview(*carts, code='2627HNY')
            self.assertEqual(quote['discount_total'], 451)
            self.assertTrue(all(0 < amount <= 300 for amount in quote['item_discount_amounts']))
        with patch('django.utils.timezone.now', return_value=datetime.fromisoformat('2027-02-01T00:00:00+08:00')):
            quote = self.preview(*carts, code='2627HNY')
            self.assertEqual((quote['discount_total'], quote['discount_code_error']), (0, '折扣已過期'))

    def test_hny_same_code_and_flag_are_isolated_to_snowland(self):
        other = Client.objects.create(internal_code='other-hny', name='QA other school')
        self.configure(hny_2027_order_lesson_dates=True)
        ModuleSetting.objects.create(client=other, module=ModuleInfo.objects.get(module_sid='booking'),
                                     settings={'hny_2027_order_lesson_dates': True})
        self.hny_rule(client=other)
        priced = {'service_type': 'ski', 'subtotal': 20000, 'course_fee': 20000,
                  'course_count': 2, 'lesson_dates': ['2027-01-22', '2027-01-23']}
        with (patch('django.utils.timezone.now', return_value=self.hny_now),
              patch('booking.api_views.compute_cart_item_pricing_authoritative', return_value=priced)):
            quote = calculate_cart_discount_summary([{}], other, discount_code='2627HNY', assume_returning_customer=True)
        self.assertEqual(quote['discount_total'], 0)
        self.assertIn('分開下單', quote['discount_code_error'])
        self.assertNotIn('hny_order_lesson_dates', self.api.get('/booking/other-hny/api/client-info/').data)

    def test_hny_amendment_warns_only_if_new_order_loses_its_last_eligible_lesson(self):
        from API.order_amendments import amendment_discount_date_warnings

        self.hny_rule()
        with patch('django.utils.timezone.now', return_value=self.hny_now):
            old_order = self.submit('create-reservation', self.hny_cart('2027-01-21', '2027-01-22'), code='2627HNY')
            self.configure(hny_2027_order_lesson_dates=True)
            new_order = self.submit('super-schedule', self.hny_cart('2027-01-21', '2027-01-22'), code='2627HNY')

        def moved_item(reservation):
            return {'reservation_id': reservation.pk, 'courses': [
                {'booking_id': reservation.bookings.order_by('date').first().pk, 'date': date(2027, 1, 23)},
            ]}

        self.assertTrue(amendment_discount_date_warnings(old_order, [moved_item(old_order.reservations.get())]))
        first, second = list(new_order.reservations.order_by('pk'))
        self.assertEqual(amendment_discount_date_warnings(new_order, [moved_item(first)]), [])
        warnings = amendment_discount_date_warnings(new_order, [moved_item(first), moved_item(second)])
        self.assertEqual({code for warning in warnings for code in warning['codes']}, {'2627HNY'})
        self.assertEqual(sum(row.payment_amount for row in new_order.reservations.all()), 19400)

    def test_ski_screenshot_amount_matches_preview_and_both_checkout_paths(self):
        self.rule('SL2627EB')
        preview = self.preview(self.ski, code='sl2627eb')
        self.assertEqual((preview['subtotal'], preview['discount_total'], preview['total']), (12200, 1000, 11200))
        group = self.submit('create-reservation', self.ski, code='SL2627EB')
        reservation = group.reservations.get()
        self.assertEqual(
            (reservation.course_fee, reservation.coach_fee, reservation.equipment_rental_fee, reservation.language_fee),
            (10000, 1000, 1200, 0),
        )
        self.assertEqual((reservation.discount_amount, reservation.payment_amount), (1000, 11200))

        # The advanced fallback removes the specified coach and its fee.
        without_coach = self.preview({**self.ski, 'coach': 'any'}, code='SL2627EB')
        advanced = self.submit('super-schedule', self.ski, code='SL2627EB').reservations.get()
        self.assertEqual((without_coach['discount_total'], without_coach['total']), (1000, 10200))
        self.assertEqual((advanced.coach_fee, advanced.discount_amount, advanced.payment_amount), (0, 1000, 10200))

    def date_from_today(self, days):
        return (timezone.localdate() + timedelta(days=days)).isoformat()

    def ski_on(self, *days):
        return {**self.ski, 'courses': [{**self.ski['courses'][0], 'date': self.date_from_today(day)} for day in days]}

    def lesson_range(self, start, end):
        return {'start': self.date_from_today(start), 'end': self.date_from_today(end)}

    def test_lesson_dates_include_all_four_boundaries_and_exclude_the_gap(self):
        ranges = [self.lesson_range(20, 22), self.lesson_range(25, 28)]
        self.rule('DATE-SKI', lesson_date_ranges=ranges)
        preview = self.preview(self.ski_on(20, 22, 25, 28), code='DATE-SKI')
        self.assertEqual(preview['discount_code_error'], '')
        self.assertGreater(preview['discount_total'], 0)
        for days in [(23,), (20, 23), (19, 25), (28, 29)]:
            with self.subTest(days=days):
                quote = self.preview(self.ski_on(*days), code='DATE-SKI')
                self.assertEqual(quote['discount_total'], 0)
                self.assertIn('分開下單', quote['discount_code_error'])
                for period in ranges:
                    self.assertIn(f"{period['start']}–{period['end']}", quote['discount_code_error'])

    def test_lesson_date_error_is_localized_and_ignores_photography_for_ski_code(self):
        self.rule('DATE-SKI', lesson_date_ranges=[self.lesson_range(21, 21)])
        allowed = self.preview(self.ski_on(21), self.photo, code='DATE-SKI')
        self.assertEqual(allowed['discount_code_error'], '')
        self.assertEqual(allowed['item_discount_amounts'], [1000, 0])
        for locale, instruction in [
            ('en', 'separate order'),
            ('ja', '対象日のレッスンは、対象外の日とは別の注文でご予約ください'),
            ('zh-TW', '分開下單'),
        ]:
            with self.subTest(locale=locale):
                rejected = self.preview(self.ski_on(20), self.photo, code='DATE-SKI', locale=locale)
                self.assertIn(instruction, rejected['discount_code_error'])
                self.assertIn(self.date_from_today(21), rejected['discount_code_error'])

    def test_regular_and_advanced_checkout_recheck_edited_lesson_ranges(self):
        rule = self.rule('DATE-SKI', lesson_date_ranges=[self.lesson_range(20, 21)])
        item = self.ski_on(20)
        self.assertEqual(self.preview(item, code=rule.code)['discount_total'], 1000)
        rule.lesson_date_ranges = [self.lesson_range(21, 21)]
        rule.save(update_fields=['lesson_date_ranges'])
        for endpoint in ('create-reservation', 'super-schedule'):
            with self.subTest(endpoint=endpoint):
                response = self.api.post(f'/booking/snowland/api/{endpoint}/', {
                    **self.payload, 'cart': [item], 'discount_code': rule.code, 'checkout_locale': 'en',
                }, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('separate order', response.data['msg'])
        self.assertFalse(ReservationGroup.objects.exists())
        advanced = self.submit('super-schedule', self.ski_on(21), code=rule.code)
        self.assertEqual(advanced.reservations.get().discount_amount, 1000)

    def test_mysql_full_width_manual_code_reports_each_rejection(self):
        if connection.vendor != 'mysql':
            self.skipTest('Requires MySQL width-insensitive collation')
        rule = self.rule('2627HNY', discount_value=3, lesson_date_ranges=[self.lesson_range(21, 22)])
        full_width_code = '２６２７ＨＮＹ'
        self.assertEqual(
            DiscountCode.objects.get(client=self.client_record, code__iexact=full_width_code).pk, rule.pk,
        )
        eligible = self.ski_on(21)
        expected = self.preview(eligible, code=rule.code)
        self.assertEqual(expected['discount_total'], 300)
        self.assertEqual(self.preview(eligible, code=full_width_code), expected)

        ineligible = self.ski_on(23)
        date_error = self.preview(ineligible, code=rule.code)['discount_code_error']
        self.assertIn('分開下單', date_error)
        for endpoint in ('create-reservation', 'super-schedule'):
            with self.subTest(endpoint=endpoint):
                response = self.api.post(f'/booking/snowland/api/{endpoint}/', {
                    **self.payload, 'cart': [ineligible], 'discount_code': full_width_code,
                }, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data['msg'], date_error)
        self.assertFalse(ReservationGroup.objects.exists())

        now = timezone.now()
        for fields, expected_error in [
            ({}, date_error),
            ({'is_active': False}, '折扣碼已停用'),
            ({'start_at': now + timedelta(days=1)}, '折扣尚未開始'),
            ({'end_at': now - timedelta(days=1)}, '折扣已過期'),
            ({'usage_limit': 0}, '折扣碼使用次數已滿'),
            ({'min_order_amount': 999999}, '訂單需滿 NT$ 999999'),
        ]:
            with self.subTest(fields=fields):
                DiscountCode.objects.filter(pk=rule.pk).update(**{
                    'is_active': True, 'start_at': None, 'end_at': None, 'usage_limit': None,
                    'min_order_amount': 0, **fields,
                })
                preview = self.preview(ineligible, code=full_width_code)
                self.assertEqual((preview['discount_total'], preview['discount_code_error']), (0, expected_error))

    def test_out_of_range_auto_offer_is_skipped_without_blocking_checkout(self):
        self.rule('AUTO-DATES', lesson_date_ranges=[self.lesson_range(20, 20)], is_auto_apply=True)
        self.assertEqual(self.preview(self.ski_on(20))['discount_total'], 1000)
        mixed = self.preview(self.ski_on(20, 21))
        self.assertEqual((mixed['discount_total'], mixed['discount_code_error']), (0, ''))
        order = self.submit('create-reservation', self.ski_on(21), code='')
        self.assertEqual(order.reservations.get().discount_amount, 0)

    def test_legacy_sql_null_and_empty_dates_quote_identical_amounts_per_line(self):
        rule = self.rule('OLD-CODE', lesson_date_ranges=None)
        cart = (self.ski_on(20, 23), self.photo)
        legacy = self.preview(*cart, code=rule.code)
        rule.lesson_date_ranges = []
        rule.save(update_fields=['lesson_date_ranges'])
        self.assertEqual(self.preview(*cart, code=rule.code), legacy)
        self.assertEqual(legacy['item_discount_amounts'], [2000, 0])

    def test_jpy_checkout_converts_and_rounds_the_final_course_discount_total(self):
        self.rule('SL2627EB')
        PaymentCurrencySettings.objects.create(client=self.client_record, jpy_enabled=True, jpy_per_twd='4.50005')
        PaymentAccount.objects.create(
            client=self.client_record, name='測試日幣', currency='JPY', bank_name='測試銀行',
            bank_branch='測試分行', account_number='QA-JPY', account_holder='測試戶名',
        )
        self.payload.update(currency='JPY', currency_rate='4.50005000')
        group = self.submit('create-reservation', self.ski, code='SL2627EB')
        snapshot = group.currency_snapshot
        self.assertEqual((snapshot['base_amount'], snapshot['currency'], snapshot['amount']), (11200, 'JPY', 50401))

    def test_photo_bundle_requires_an_applied_allowlisted_course_discount(self):
        self.bundle()
        self.rule('SL2627EB')
        self.rule('COURSE-OFFER', is_active=False, is_auto_apply=True)
        self.configure(discount_photo_bundle_qualifying_course_codes=[' course-offer '])
        for items, code, expected in (
            ((self.photo,), '', [0]),
            ((self.ski, self.photo), '', [0, 0]),
            ((self.ski, self.photo), 'SL2627EB', [1000, 0]),
        ):
            with self.subTest(code=code, items=len(items)):
                self.assertEqual(self.preview(*items, code=code)['item_discount_amounts'], expected)

        DiscountCode.objects.filter(code='COURSE-OFFER').update(is_active=True)
        both = self.preview(self.ski, self.photo, code='SL2627EB')
        self.assertEqual(both['item_discount_amounts'], [1900, 800])
        self.assertEqual(
            [(rule['code'], rule['amount']) for rule in both['applied_discounts']],
            [('SL2627EB', 1000), ('COURSE-OFFER', 900), ('PHOTO-BUNDLE', 800)],
        )
        self.assertEqual(self.preview(self.ski, self.photo)['item_discount_amounts'], [1000, 800])

    def test_manual_bundle_supports_auto_course_offer_and_rejects_a_zero_hit(self):
        self.bundle(is_auto_apply=False)
        self.rule('COURSE-OFFER', is_auto_apply=True)
        self.configure(discount_photo_bundle_qualifying_course_codes=['COURSE-OFFER'])
        preview = self.preview(self.ski, self.photo, code='PHOTO-BUNDLE')
        self.assertEqual(preview['item_discount_amounts'], [1000, 800])
        self.assertFalse(preview['discount_code_error'])

        DiscountCode.objects.filter(code='COURSE-OFFER').update(discount_value=0)
        preview = self.preview(self.ski, self.photo, code='PHOTO-BUNDLE')
        self.assertEqual(preview['item_discount_amounts'], [0, 0])
        self.assertIn('合格課程折扣', preview['discount_code_error'])

    def test_photo_bundle_preview_matches_the_checkout_photography_charge(self):
        self.bundle()
        self.rule('COURSE-OFFER')
        self.configure(discount_photo_bundle_qualifying_course_codes=['COURSE-OFFER'])

        preview = self.preview(self.photo, self.ski, code='COURSE-OFFER')
        self.assertEqual(preview['item_subtotals'], [4000, 12200])
        self.assertEqual(preview['item_discount_amounts'], [800, 1000])
        reservation = self.submit(
            'create-reservation', self.photo, self.ski, code='COURSE-OFFER',
        ).reservations.get()
        self.assertEqual(reservation.discount_code, 'PHOTO-BUNDLE')
        self.assertEqual((reservation.discount_amount, reservation.payment_amount), (800, 3200))

    def test_whole_order_scope_still_discounts_addons_and_photography_without_unlocking_bundle(self):
        self.rule('ORDER10', apply_scope=DiscountCode.APPLY_SCOPE_ALL)
        self.bundle()
        self.configure(discount_photo_bundle_qualifying_course_codes=['ORDER10'])
        preview = self.preview(self.ski, self.photo, code='ORDER10')
        self.assertEqual(preview['item_discount_amounts'], [1220, 400])
        self.assertEqual([rule['code'] for rule in preview['applied_discounts']], ['ORDER10'])

    def test_qualified_bundle_keeps_its_priority_over_a_later_whole_order_rule(self):
        self.rule('COURSE-OFFER')
        self.bundle()
        self.rule('ORDER10', apply_scope=DiscountCode.APPLY_SCOPE_ALL, is_auto_apply=True)
        self.configure(discount_photo_bundle_qualifying_course_codes=['COURSE-OFFER'])
        preview = self.preview(self.ski, self.photo, code='COURSE-OFFER')
        self.assertEqual(preview['item_discount_amounts'], [2120, 1120])
        self.assertEqual(
            [rule['code'] for rule in preview['applied_discounts']], ['COURSE-OFFER', 'PHOTO-BUNDLE', 'ORDER10'],
        )

    def test_course_discount_uses_course_basis_but_cannot_exceed_whole_order_balance(self):
        self.rule('ORDER99', apply_scope=DiscountCode.APPLY_SCOPE_ALL, discount_value=99)
        self.rule('COURSE-OFFER', is_auto_apply=True)
        preview = self.preview(self.ski, code='ORDER99')
        self.assertEqual(
            [(rule['code'], rule['amount']) for rule in preview['applied_discounts']],
            [('ORDER99', 12078), ('COURSE-OFFER', 122)],
        )
        self.assertEqual(preview['total'], 0)

    def test_fixed_amount_caps_at_net_course_fee_and_cannot_unlock_bundle_from_zero_balance(self):
        self.bundle()
        self.rule('SL2627EB')
        self.rule(
            'FIXED', is_auto_apply=True, discount_type=DiscountCode.DISCOUNT_TYPE_AMOUNT,
            discount_value=3000, amount_apply_mode=DiscountCode.AMOUNT_APPLY_MODE_HOUR,
        )
        self.rule('COURSE-OFFER', is_auto_apply=True)
        self.configure(discount_photo_bundle_qualifying_course_codes=['COURSE-OFFER'])
        preview = self.preview(self.ski, self.photo, code='SL2627EB')
        self.assertEqual(preview['item_discount_amounts'], [10000, 0])
        self.assertEqual(preview['total'], 6200)
        self.assertEqual(
            [(rule['code'], rule['amount']) for rule in preview['applied_discounts']],
            [('SL2627EB', 1000), ('FIXED', 9000)],
        )

    def test_ski_scope_uses_catalog_service_and_rounds_percent_down(self):
        self.private_template.pricing_options.update(base_price_off_peak=10009)
        self.rule('SL2627EB')
        ski = {**self.ski, 'serviceType': 'photo', 'courseCategory': '攝影'}
        preview = self.preview(ski, self.photo, code='SL2627EB')
        self.assertEqual(preview['item_discount_amounts'], [1000, 0])
        self.assertEqual(preview['total'], 15209)

    def test_legacy_basis_is_tenant_specific_and_invalid_values_use_lily_defaults(self):
        self.rule('SL2627EB')
        other = Client.objects.create(name='其他學校', internal_code='other-school')
        module = ModuleInfo.objects.create(module_sid='booking', module_name='預約')
        legacy = {'discount_course_scope_basis': 'legacy_group_subtotal'}
        ModuleSetting.objects.create(client=other, module=module, settings=legacy)
        self.assertEqual(self.preview(self.ski, code='SL2627EB')['discount_total'], 1000)

        self.configure(**legacy)
        preview = self.preview(self.ski, code='SL2627EB')
        self.assertEqual((preview['discount_total'], preview['total']), (1220, 10980))
        self.configure(discount_course_scope_basis='typo')
        self.assertEqual(self.preview(self.ski, code='SL2627EB')['discount_total'], 1000)

    def test_advanced_split_preserves_discount_total_for_differently_priced_days(self):
        template = CourseTemplate.objects.create(
            course_type=self.private_template.course_type, name='較低價模板', duration_hours=4, max_capacity=6,
        )
        pricing = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=1000, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=6,
        )
        pricing.templates.add(template)
        ski = deepcopy(self.ski)
        ski.update(coach='any', language='zh')
        second_day = str(timezone.localdate() + timedelta(days=21))
        ski['courses'] = [
            {**ski['courses'][0], 'courseTemplateId': template.pk},
            {**ski['courses'][0], 'date': second_day},
        ]
        self.rule('FIXED', discount_type=DiscountCode.DISCOUNT_TYPE_AMOUNT, discount_value=8000)
        preview = self.preview(ski, code='FIXED')
        self.assertEqual((preview['discount_total'], preview['total']), (8000, 4200))
        ordinary = self.submit('create-reservation', ski, code='FIXED').reservations.get()
        self.assertEqual((ordinary.discount_amount, ordinary.payment_amount), (8000, 4200))
        group = self.submit('super-schedule', ski, code='FIXED')
        first, second = group.reservations.order_by('pk')
        self.assertEqual((first.discount_amount, second.discount_amount), (727, 7273))
        self.assertEqual(first.payment_amount + second.payment_amount, 4200)
