from datetime import time, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_campus_scope as fixtures
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate, CourseType, DiscountCode, SeasonSetting
from Resorts.models import EquipmentAssistanceTimeSlot, EquipmentPricingTier, ResortFee
from booking.models import (
    Booking, CancellationRequest, MemberDetail, MemberLoyaltyAccount, NotificationDelivery,
    OrderLoyalty, OrderRevision, Payment, Reservation, ReservationGroup, SharedCourseClass,
)


from booking.tests_pricing_modes import add_pool_coaches


class OrderAmendmentQuoteTests(TestCase):
    def setUp(self):
        fixtures.CampusScopeApiTests.setUp(self)
        kind=CourseType.objects.create(category=CourseCategory.objects.create(client=self.tenant,name='單板'),name='私人課')
        self.template=CourseTemplate.objects.create(course_type=kind,name='半天',duration_hours=3,max_capacity=4)
        self.template.resorts.add(self.resort_a)
        self.pricing=CoursePricing.objects.create(resort=self.resort_a,base_price_off_peak=10000,peak_season_surcharge=3000,additional_person_fee=2000,max_capacity=4)
        self.pricing.templates.add(self.template)
        add_pool_coaches(self.tenant, self.resort_a, kind)
        self.group=ReservationGroup.objects.create(client=self.tenant,campus=self.campus_a,user=self.manager)
        self.reservation=Reservation.objects.create(group=self.group,resort=self.resort_a,course_type=kind,course_template=self.template,number_of_people=1,course_fee=10000,discount_amount=500)
        self.day=timezone.localdate()+timedelta(days=20)
        self.booking=Booking.objects.create(reservation=self.reservation,date=self.day,start_time=time(9),end_time=time(12))
        self.member=MemberDetail.objects.create(reservation=self.reservation,insurance_data={'full_name':'QA原學員'})
        self.url=f'/api/admin/snowland/orders/{self.group.pk}/amendment-quote/'
        self.api=APIClient();self.api.force_authenticate(self.superuser)

    def draft(self, **changes):
        return {'changes':[{'reservation_id':self.reservation.pk,'number_of_people':2,'language':'zh','equipment':'ownWithoutAssistance',
            'is_preferred_coach':False,'preferred_coach_id':None,'courses':[{'booking_id':self.booking.pk,'template_id':self.template.pk,
            'date':str(self.day),'start_time':'09:00','end_time':'12:00'}],**changes}]}

    def photography_draft(self, *, switch_template=False):
        category = self.template.course_type.category
        category.service_type = CourseCategory.SERVICE_TYPE_PHOTO
        category.save(update_fields=['service_type'])
        self.template.duration_hours = 1
        self.template.save(update_fields=['duration_hours'])
        self.reservation.number_of_people = 2
        self.reservation.course_fee = 12000
        self.reservation.discount_amount = 0
        self.reservation.save()
        self.booking.course_template = self.template
        self.booking.start_time, self.booking.end_time = time(11, 30), time(12, 30)
        self.booking.fee_snapshot = {'course': 12000, 'coach': 0, 'coach_fee_known': True}
        self.booking.save()
        self.pricing.base_price_off_peak = 15000
        self.pricing.peak_season_surcharge = self.pricing.additional_person_fee = 0
        self.pricing.save()
        template = self.template
        if switch_template:
            kind = CourseType.objects.create(category=category, name='攝影午間場')
            template = CourseTemplate.objects.create(course_type=kind, name='攝影午間場一小時', duration_hours=1)
            template.resorts.add(self.resort_a)
            self.pricing.templates.add(template)
        draft = OrderAmendmentQuoteTests.draft(self, equipment=self.reservation.equipment)
        draft['changes'][0]['courses'][0].update(template_id=template.pk, start_time='12:00', end_time='13:00')
        return draft

    def test_imported_photography_time_only_keeps_original_price(self):
        draft = self.photography_draft()
        Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                               DataJSON={'amount': 12000, 'import_fingerprint': 'qa-photo'})
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        item = quote['items'][0]
        self.assertEqual((item['price_mode'], item['new_amount'], item['course_fee'], quote['difference_amount']),
                         ('preserve', 12000, 12000, 0))
        self.assertFalse(item['price_basis_changed'])
        self.assertEqual(item['courses'][0]['fee_snapshot'], self.booking.fee_snapshot)

    def test_time_only_keeps_regular_catalog_price(self):
        self.reservation.discount_amount = 0
        self.reservation.save()
        draft = self.draft(number_of_people=1, equipment=self.reservation.equipment)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        self.assertEqual((quote['items'][0]['price_mode'], quote['new_total'], quote['difference_amount']),
                         ('preserve', 10000, 0))

    def test_date_change_warns_about_original_discount_without_changing_quote_price(self):
        self.reservation.discount_code = 'DATE-SKI, OTHER'
        self.reservation.save(update_fields=['discount_code'])
        rule = DiscountCode.objects.create(
            client=self.tenant, code='DATE-SKI', discount_value=500,
            lesson_date_ranges=[{'start': str(self.day), 'end': str(self.day)}],
        )
        draft = self.draft(number_of_people=1, equipment=self.reservation.equipment)
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['discount_date_warnings'], [])
        draft['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        warned = response.data['data']
        self.assertEqual(warned['discount_date_warnings'], [{
            'reservation_id': self.reservation.pk, 'codes': ['DATE-SKI'],
            'discount_amount': 500, 'code_discount_amount': None,
        }])
        self.assertTrue(warned['quote_token'])
        rule.lesson_date_ranges = []
        rule.save(update_fields=['lesson_date_ranges'])
        unrestricted = self.api.post(self.url, draft, format='json').data['data']
        self.assertEqual(warned['breakdown'], unrestricted['breakdown'])
        self.assertEqual(warned['difference_amount'], unrestricted['difference_amount'])
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.date, self.day)

    def test_amendment_attributes_only_provable_single_code_amounts(self):
        DiscountCode.objects.create(
            client=self.tenant, code='DATE-SKI', discount_value=300,
            lesson_date_ranges=[{'start': str(self.day), 'end': str(self.day)}],
        )
        self.reservation.discount_code = 'DATE-SKI'
        self.reservation.discount_amount = 300
        self.reservation.save()
        draft = self.draft(number_of_people=1, equipment=self.reservation.equipment)
        draft['changes'][0]['courses'][0]['date'] = str(self.day + timedelta(days=1))

        def assert_warning(total, code_amount):
            response = self.api.post(self.url, draft, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            quote = response.data['data']
            self.assertEqual(quote['discount_date_warnings'], [{
                'reservation_id': self.reservation.pk, 'codes': ['DATE-SKI'],
                'discount_amount': total, 'code_discount_amount': code_amount,
            }])
            self.assertEqual(quote['difference_amount'], 0)

        assert_warning(300, 300)
        self.reservation.discount_name = '優惠, 會員紅利／推薦折抵'
        self.reservation.discount_amount = 800
        self.reservation.save()
        assert_warning(800, None)

        account = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.manager)
        OrderLoyalty.objects.create(group=self.group, account=account, policy_revision=1, rules={}, discount_floor=500)
        assert_warning(800, 300)

        # The order-level floor doesn't say which course group received the reward.
        other = Reservation.objects.create(group=self.group)
        assert_warning(800, None)
        other.delete()
        OrderRevision.objects.create(group=self.group, version=1, change_type='modify')
        assert_warning(800, None)

    def test_order_discount_filter_matches_stacked_code_exactly_and_detail_keeps_code(self):
        self.reservation.discount_code = 'AUTO, DATE-SKI, OTHER'
        self.reservation.save(update_fields=['discount_code'])
        Reservation.objects.create(group=self.group, discount_code='DATE-SKI')
        other = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        Reservation.objects.create(group=other, discount_code='DATE-SKIER')
        url = '/api/admin/snowland/orders/'
        response = self.api.get(url, {'discount_code': ' date-ski ', 'page_size': 10})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['id'] for row in response.data['data']['list']], [self.group.pk])
        self.assertEqual(response.data['data']['total'], 1)
        detail = self.api.get(f'{url}{self.group.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertIn('AUTO, DATE-SKI, OTHER', [row['discount_code'] for row in detail.data['data']['reservations']])

    def test_discount_admin_creates_updates_and_clears_inclusive_ranges(self):
        url = '/api/admin/snowland/discount-codes/'
        one_day = {'start': '2027-01-05', 'end': '2027-01-05'}
        second = {'start': '2027-02-15', 'end': '2027-02-28'}
        created = self.api.post(url, {
            'code': 'DATE-ADMIN', 'discount_value': 500, 'is_auto_apply': True,
            'lesson_date_ranges': [second, one_day],
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data['data']['lesson_date_ranges'], [one_day, second])
        detail_url = f"{url}{created.data['data']['id']}/"
        for invalid in [second, [{'start': '2027-02-29', 'end': '2027-02-28'}],
                        [{'start': '2027-02-28', 'end': '2027-02-15'}], [{'start': second['start']}]]:
            with self.subTest(invalid=invalid):
                invalid_update = self.api.patch(detail_url, {'lesson_date_ranges': invalid}, format='json')
                self.assertEqual(invalid_update.status_code, 400, invalid_update.data)
        updated = self.api.patch(detail_url, {'name': '測試優惠'}, format='json')
        self.assertEqual(updated.data['data']['lesson_date_ranges'], [one_day, second])
        cleared = self.api.patch(detail_url, {'lesson_date_ranges': []}, format='json')
        self.assertEqual(cleared.data['data']['lesson_date_ranges'], [])

    def two_lesson_draft(self):
        other_template = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA另一堂原模板',
                                                       duration_hours=3, max_capacity=4)
        other_pricing = CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=13000,
                                                     peak_season_surcharge=0, additional_person_fee=0, max_capacity=4)
        other_pricing.templates.add(other_template)
        self.reservation.course_template = other_template
        self.reservation.course_fee = 21000
        self.reservation.save()
        self.booking.course_template = self.template
        self.booking.fee_snapshot = {'course': 9000, 'coach': 0}
        self.booking.save()
        other = Booking.objects.create(reservation=self.reservation, course_template=other_template,
            date=self.day + timedelta(days=1), start_time=time(9), end_time=time(12),
            fee_snapshot={'course': 12000, 'coach': 0})
        draft = self.draft(number_of_people=1, equipment=self.reservation.equipment)
        courses = draft['changes'][0]['courses']
        courses.append({**courses[0], 'booking_id': other.pk, 'template_id': other_template.pk, 'date': str(other.date)})
        courses[0].update(start_time='10:00', end_time='13:00')
        return draft, other

    def test_moving_only_one_of_two_lessons_keeps_both_prices(self):
        draft, other = self.two_lesson_draft()
        self.assert_two_lesson_preserve_quote(draft, other)

    def test_time_and_template_change_compares_each_lessons_own_template(self):
        draft, other = self.two_lesson_draft()
        target = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA改時段模板',
                                               duration_hours=3, max_capacity=4)
        self.pricing.templates.add(target)
        draft['changes'][0]['courses'][0]['template_id'] = target.pk
        self.assert_two_lesson_preserve_quote(draft, other)

    def assert_two_lesson_preserve_quote(self, draft, other):
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        item = quote['items'][0]
        self.assertEqual((item['price_mode'], quote['new_total'], quote['difference_amount']), ('preserve', 20500, 0))
        self.assertFalse(item['price_basis_changed'])
        self.assertEqual([(course['booking_id'], course['fee_snapshot']) for course in item['courses']],
                         [(self.booking.pk, self.booking.fee_snapshot), (other.pk, other.fee_snapshot)])

    def test_people_quote_uses_backend_prices_preserves_discount_and_never_changes_order(self):
        before=(Payment.objects.count(),OrderRevision.objects.count(),NotificationDelivery.objects.count())
        response=self.api.post(self.url,self.draft(),format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        data=response.data['data']
        self.assertEqual((data['previous_total'],data['new_total'],data['difference_amount']),(9500,11500,2000))
        self.assertEqual(data['items'][0]['course_fee'],12000)
        self.assertEqual(data['items'][0]['price_mode'], 'standard')
        self.assertTrue(data['quote_token'])
        self.reservation.refresh_from_db();self.member.refresh_from_db()
        self.assertEqual(self.reservation.number_of_people,1);self.assertEqual(self.reservation.payment_amount,9500)
        self.assertEqual(self.member.insurance_data,{'full_name':'QA原學員'})
        self.assertEqual(before,(Payment.objects.count(),OrderRevision.objects.count(),NotificationDelivery.objects.count()))

    def test_only_shift_start_time_has_no_difference_even_after_catalog_price_changes(self):
        self.pricing.base_price_off_peak=99000;self.pricing.save()
        data=self.draft(number_of_people=1,equipment=None)
        data['changes'][0]['courses'][0].update(start_time='10:00',end_time='13:00')
        response=self.api.post(self.url,data,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['difference_amount'],0)
        self.assertEqual(response.data['data']['new_total'],9500)

    def test_paid_order_keeps_original_group_subtotal_discount_when_amended(self):
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='歷史裝備協助')
        self.reservation.coach_fee = 1000
        self.reservation.equipment_rental_fee = 1200
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.equipment_assistance_time_slot = slot
        self.reservation.discount_code = 'SL2627EB'
        self.reservation.discount_amount = 1220
        self.reservation.save()
        payment = Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid')
        DiscountCode.objects.create(
            client=self.tenant, code='SL2627EB', apply_scope=DiscountCode.APPLY_SCOPE_SKI,
            discount_type=DiscountCode.DISCOUNT_TYPE_PERCENT, discount_value=10,
        )
        data = self.draft(number_of_people=1, equipment='purchaseAssistanceTime')
        data['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')

        response = self.api.post(self.url, data, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (10980, 10980, 0))
        self.assertEqual(quote['items'][0]['discount_amount'], 1220)
        self.reservation.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual((self.reservation.discount_amount, self.reservation.payment_amount, payment.status),
                         (1220, 10980, 'paid'))

    def test_date_only_change_reprices_for_peak_even_with_same_template_and_duration(self):
        peak=self.day+timedelta(days=1)
        SeasonSetting.objects.create(name='QA旺季',season_type='peak',start_date=peak,end_date=peak)
        data=self.draft(number_of_people=1,equipment=self.reservation.equipment)
        data['changes'][0]['courses'][0]['date']=str(peak)
        response=self.api.post(self.url,data,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['difference_amount'],3000)
        self.assertEqual(response.data['data']['items'][0]['price_mode'], 'standard')

    def test_full_day_uses_its_own_configured_price(self):
        full=CourseTemplate.objects.create(course_type=self.template.course_type,name='全天',duration_hours=6,max_capacity=4)
        full.resorts.add(self.resort_a)
        price=CoursePricing.objects.create(resort=self.resort_a,base_price_off_peak=18000,peak_season_surcharge=0,additional_person_fee=1000,max_capacity=4)
        price.templates.add(full)
        data=self.draft(number_of_people=1)
        data['changes'][0]['courses'][0].update(template_id=full.pk,end_time='15:00')
        response=self.api.post(self.url,data,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['difference_amount'],8000)

    def test_longer_photography_lesson_reprices_with_two_hour_template(self):
        draft = self.photography_draft(switch_template=True)
        course = draft['changes'][0]['courses'][0]
        CourseTemplate.objects.filter(pk=course['template_id']).update(duration_hours=2)
        course.update(end_time='14:00')
        self.assert_standard_quote(draft, 3000)

    def test_switching_to_template_with_different_price_reprices(self):
        draft = self.photography_draft(switch_template=True)
        template_id = draft['changes'][0]['courses'][0]['template_id']
        self.pricing.templates.remove(template_id)
        pricing = CoursePricing.objects.create(
            resort=self.resort_a, base_price_off_peak=18000, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=4,
        )
        pricing.templates.add(template_id)
        self.assert_standard_quote(draft, 6000)

    def test_switching_to_director_template_reprices_even_when_lesson_fee_matches(self):
        draft = self.photography_draft(switch_template=True)
        template_id = draft['changes'][0]['courses'][0]['template_id']
        CourseTemplate.objects.filter(pk=template_id).update(minimum_coach_price_level='director')
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_director', price=5000)

        quote = self.assert_standard_quote(draft, 8000)
        self.assertEqual(quote['items'][0]['coach_fee'], 5000)
        self.assertEqual(quote['items'][0]['courses'][0]['fee_snapshot']['coach'], 5000)

    def test_specified_coach_with_higher_level_on_new_course_type_reprices(self):
        draft = self.photography_draft(switch_template=True)
        change = draft['changes'][0]
        target = CourseTemplate.objects.get(pk=change['courses'][0]['template_id'])
        coach = Coach.objects.create(client=self.tenant, name='QA指定', languages=['zh'], customer_selectable=True)
        coach.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=coach, resort=self.resort_a)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type, price_level='Lv1')
        CoachCourseLevel.objects.create(coach=coach, course_type=target.course_type, price_level='director')
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=1000)
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_director', price=5000)

        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = coach
        self.reservation.coach_fee = 1000
        self.reservation.save()
        self.booking.fee_snapshot['coach'] = 1000
        self.booking.save(update_fields=['fee_snapshot'])
        change.update(is_preferred_coach=True, preferred_coach_id=coach.pk)

        quote = self.assert_standard_quote(draft, 7000)
        self.assertEqual(quote['items'][0]['coach_fee'], 5000)

    def test_switching_to_director_template_preserves_imported_coach_fee_when_repricing(self):
        draft = self.photography_draft(switch_template=True)
        template_id = draft['changes'][0]['courses'][0]['template_id']
        CourseTemplate.objects.filter(pk=template_id).update(minimum_coach_price_level='director')
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_director', price=5000)
        self.reservation.coach_fee = 1200
        self.reservation.save()
        self.booking.fee_snapshot['coach'] = 1200
        self.booking.save(update_fields=['fee_snapshot'])
        Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                               DataJSON={'amount': 13200, 'import_fingerprint': 'qa-photo'})

        quote = self.assert_standard_quote(draft, 3000)
        self.assertEqual(quote['items'][0]['coach_fee'], 1200)
        self.assertEqual(quote['items'][0]['courses'][0]['fee_snapshot']['coach'], 1200)

    def test_changing_representative_to_an_allowed_director_list_reprices_the_group(self):
        draft, _ = self.two_lesson_draft()
        target = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA限定名單新模板',
                                               duration_hours=3, max_capacity=4)
        self.pricing.templates.add(target)
        coach = Coach.objects.create(client=self.tenant, name='QA總監教練')
        CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type, price_level='director')
        self.template.allowed_coaches.add(coach)
        target.allowed_coaches.add(coach)
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_director', price=5000)
        draft['changes'][0]['courses'][0]['template_id'] = target.pk

        quote = self.assert_standard_quote(draft, 12000)
        self.assertEqual(quote['items'][0]['coach_fee'], 10000)

    def test_missing_old_coach_price_falls_back_to_new_template_pricing(self):
        draft = self.photography_draft(switch_template=True)
        self.template.minimum_coach_price_level = 'director'
        self.template.save(update_fields=['minimum_coach_price_level'])
        target = CourseTemplate.objects.get(pk=draft['changes'][0]['courses'][0]['template_id'])
        target.minimum_coach_price_level = 'Lv2'
        target.save(update_fields=['minimum_coach_price_level'])
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_lv2', price=1000)

        quote = self.assert_standard_quote(draft, 4000)
        self.assertEqual(quote['items'][0]['coach_fee'], 1000)

    def test_changing_billing_mode_reprices_even_when_the_current_lesson_fee_matches(self):
        draft = self.photography_draft(switch_template=True)
        template_id = draft['changes'][0]['courses'][0]['template_id']
        CourseTemplate.objects.filter(pk=template_id).update(billing_mode='per_person')
        self.pricing.templates.remove(template_id)
        pricing = CoursePricing.objects.create(
            resort=self.resort_a, base_price_off_peak=7500, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=4,
        )
        pricing.templates.add(template_id)
        self.assert_standard_quote(draft, 3000)

    def test_changing_configured_template_duration_reprices_even_with_equal_elapsed_time(self):
        draft = self.photography_draft(switch_template=True)
        target = CourseTemplate.objects.get(pk=draft['changes'][0]['courses'][0]['template_id'])
        target.duration_hours = 2
        target.save(update_fields=['duration_hours'])
        target.sessions.create(start_time=time(12), end_time=time(13))
        self.assert_standard_quote(draft, 3000)

    def test_switching_to_unpriced_template_returns_the_original_pricing_error(self):
        draft = self.photography_draft(switch_template=True)
        self.pricing.templates.remove(draft['changes'][0]['courses'][0]['template_id'])
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('找不到這個雪場與課程的有效定價，請先在課程定價設定', str(response.data))

    def test_switching_from_unpriced_template_still_quotes_the_new_price(self):
        draft = self.photography_draft(switch_template=True)
        self.pricing.templates.remove(self.template)
        self.assert_standard_quote(draft, 3000)

    def test_adding_a_lesson_uses_catalog_price_for_the_new_lesson(self):
        draft = self.photography_draft()
        courses = draft['changes'][0]['courses']
        courses[0].update(start_time='11:30', end_time='12:30')
        courses.append({**courses[0], 'booking_id': None, 'date': str(self.day + timedelta(days=1))})
        self.assert_standard_quote(draft, 15000)

    def test_removing_a_lesson_uses_its_historical_fee(self):
        draft = self.photography_draft()
        draft['changes'][0]['courses'][0].update(start_time='11:30', end_time='12:30')
        removed = Booking.objects.create(reservation=self.reservation, course_template=self.template,
            date=self.day + timedelta(days=1), start_time=time(11, 30), end_time=time(12, 30),
            fee_snapshot={'course': 8000, 'coach': 0})
        self.reservation.course_fee = 20000
        self.reservation.save()
        draft['changes'][0]['removed_booking_ids'] = [removed.pk]
        self.assert_standard_quote(draft, -8000)

    def assert_standard_quote(self, draft, difference):
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        self.assertEqual((quote['items'][0]['price_mode'], quote['difference_amount']), ('standard', difference))
        return quote

    def test_invalid_fields_counts_times_and_unpriced_extra_hours_are_rejected(self):
        for update in ({'number_of_people':0},{'number_of_people':True},{'number_of_people':1.2},{'number_of_people':5},
                       {'language':'bad'},{'equipment':'bad'},{'course_fee':1},{'discount_amount':-1}):
            with self.subTest(update=update):
                self.assertEqual(self.api.post(self.url,self.draft(**update),format='json').status_code,400)
        for change in ({'end_time':'08:00'},{'end_time':'13:00'},{'date':'bad'}):
            data=self.draft();data['changes'][0]['courses'][0].update(change)
            self.assertEqual(self.api.post(self.url,data,format='json').status_code,400)

    def test_other_order_booking_template_and_duplicate_changes_are_rejected(self):
        other=Reservation.objects.create(group=ReservationGroup.objects.create(client=self.other_tenant))
        booking=Booking.objects.create(reservation=other,date=self.day,start_time='09:00',end_time='12:00')
        data=self.draft();data['changes'][0]['courses'][0]['booking_id']=booking.pk
        self.assertEqual(self.api.post(self.url,data,format='json').status_code,400)
        self.template.course_type.category.client=self.other_tenant;self.template.course_type.category.save()
        self.assertEqual(self.api.post(self.url,self.draft(),format='json').status_code,400)

    def test_duplicate_changes_and_terminal_courses_are_not_silently_repriced(self):
        data=self.draft();data['changes']*=2
        self.assertEqual(self.api.post(self.url,data,format='json').status_code,400)
        for state in ['completed','cancelled','deleted']:
            self.reservation.status=state;self.reservation.save()
            self.assertEqual(self.api.post(self.url,self.draft(),format='json').status_code,409)

    def test_shared_class_and_cancellation_in_progress_require_their_own_workflow(self):
        shared=SharedCourseClass.objects.create(client=self.tenant,campus=self.campus_a,resort=self.resort_a,template=self.template,
            date=self.day,start_time='09:00',end_time='12:00',ability_level='no_exp')
        self.reservation.shared_course_class=shared;self.reservation.save()
        self.assertEqual(self.api.post(self.url,self.draft(),format='json').status_code,409)
        self.reservation.shared_course_class=None;self.reservation.save()
        CancellationRequest.objects.create(group=self.group,reason='schedule')
        self.assertEqual(self.api.post(self.url,self.draft(),format='json').status_code,409)

    def test_designated_language_coach_uses_configured_fee_not_an_invented_language_surcharge(self):
        coach=Coach.objects.create(client=self.tenant,name='英文教練',languages=['zh','en'])
        coach.campuses.add(self.campus_a);CoachResort.objects.create(coach=coach,resort=self.resort_a)
        draft=self.draft(number_of_people=1,language='en',equipment=None,is_preferred_coach=True,preferred_coach_id=coach.pk)
        self.assertEqual(self.api.post(self.url,draft,format='json').status_code,400)
        ResortFee.objects.create(resort=self.resort_a,fee_type='coach_general',price=700)
        response=self.api.post(self.url,draft,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['difference_amount'],700)
        self.assertEqual(response.data['data']['items'][0]['language_fee'],0)
        coach.customer_selectable=False;coach.save()
        self.assertEqual(self.api.post(self.url,draft,format='json').status_code,400)

    def test_equipment_requires_configured_people_fee_and_matching_slot(self):
        draft=self.draft(number_of_people=1,equipment='purchaseAssistanceTime')
        self.assertEqual(self.api.post(self.url,draft,format='json').status_code,400)
        EquipmentPricingTier.objects.create(resort=self.resort_a,min_people=1,max_people=2,price=350)
        self.assertEqual(self.api.post(self.url,draft,format='json').status_code,400)
        slot=EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a,label='QA協助',lesson_duration='half_day')
        draft['changes'][0]['equipment_assistance_time_slot_id']=slot.pk
        response=self.api.post(self.url,draft,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['difference_amount'],350)
        slot.lesson_duration='full_day';slot.save()
        self.assertEqual(self.api.post(self.url,draft,format='json').status_code,400)

    def _addon_quote(self, *, imported, addon_fee):
        EquipmentPricingTier.objects.create(resort=self.resort_a,min_people=1,max_people=2,price=350)
        slot=EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a,label='QA協助',lesson_duration='half_day')
        self.reservation.addon_fee=addon_fee;self.reservation.save()
        if imported:
            Payment.objects.create(reservation_group=self.group,user=self.manager,status='paid',
                                   DataJSON={'amount':self.reservation.payment_amount,'import_fingerprint':'qa-addon'})
        draft=self.draft(number_of_people=self.reservation.number_of_people,equipment='purchaseAssistanceTime')
        draft['changes'][0]['equipment_assistance_time_slot_id']=slot.pk
        response=self.api.post(self.url,draft,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        return response.data['data']

    def test_imported_photo_only_addon_fee_still_charges_assistance(self):
        # 攝影加購金額 500 填在 addon_fee；沒有裝備協助證據（equipment None、無協助費）→ 照收協助費。
        self.assertIsNone(self.reservation.equipment)
        quote=self._addon_quote(imported=True,addon_fee=500)
        item=quote['items'][0]
        self.assertEqual(quote['difference_amount'],350)
        self.assertEqual((item['equipment_fee'],item['addon_fee'],item['addon_already_included']),(350,500,False))

    def test_imported_addon_amount_only_without_photo_row_still_charges_assistance(self):
        # 只在加購金額欄填值、沒有攝影備註列，同樣不算已含協助。
        quote=self._addon_quote(imported=True,addon_fee=1200)
        self.assertEqual(quote['difference_amount'],350)
        self.assertFalse(quote['items'][0]['addon_already_included'])

    def test_imported_order_without_addon_fee_still_charges_assistance(self):
        quote=self._addon_quote(imported=True,addon_fee=None)
        self.assertEqual(quote['difference_amount'],350)
        self.assertFalse(quote['items'][0]['addon_already_included'])

    def test_non_imported_order_with_addon_fee_still_charges_assistance(self):
        quote=self._addon_quote(imported=False,addon_fee=1200)
        self.assertEqual(quote['difference_amount'],350)
        self.assertFalse(quote['items'][0]['addon_already_included'])

    def _imported_addon_setup(self, *, addon_fee=1200, **fields):
        EquipmentPricingTier.objects.create(resort=self.resort_a,min_people=1,max_people=2,price=350)
        slot=EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a,label='QA協助',lesson_duration='half_day')
        for key,value in fields.items():
            setattr(self.reservation,key,value)
        self.reservation.addon_fee=addon_fee;self.reservation.save()
        Payment.objects.create(reservation_group=self.group,user=self.manager,status='paid',
                               DataJSON={'amount':self.reservation.payment_amount,'import_fingerprint':'qa-addon'})
        return slot

    def _quote_item(self, slot, *, people, equipment='purchaseAssistanceTime'):
        draft=self.draft(number_of_people=people,equipment=equipment)
        draft['changes'][0]['equipment_assistance_time_slot_id']=slot.pk
        response=self.api.post(self.url,draft,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        return response.data['data']

    def test_imported_addon_without_assistance_evidence_is_charged_when_repriced_in_same_amendment(self):
        slot=self._imported_addon_setup()
        baseline=self._quote_item(slot,people=2,equipment='ownWithoutAssistance')
        quote=self._quote_item(slot,people=2)
        self.assertEqual(quote['difference_amount']-baseline['difference_amount'],350)
        item=quote['items'][0]
        self.assertEqual((item['price_mode'],item['equipment_fee'],item['addon_already_included']),('standard',350,False))

    def test_second_amendment_after_assistance_added_does_not_charge_again(self):
        slot=self._imported_addon_setup(equipment='purchaseAssistanceTime',need_equipment=True,equipment_rental_fee=0)
        baseline=self._quote_item(slot,people=2,equipment='ownWithoutAssistance')
        quote=self._quote_item(slot,people=2)
        self.assertEqual(quote['difference_amount'],baseline['difference_amount'])
        self.assertEqual(quote['items'][0]['equipment_fee'],0)

    def test_imported_zero_addon_fee_still_charges_assistance(self):
        slot=self._imported_addon_setup(addon_fee=0)
        quote=self._quote_item(slot,people=self.reservation.number_of_people)
        self.assertEqual(quote['difference_amount'],350)
        self.assertFalse(quote['items'][0]['addon_already_included'])

    def test_readding_assistance_after_separate_fee_was_refunded_is_charged(self):
        slot=self._imported_addon_setup(addon_fee=1000,equipment='rentWithoutyourself',equipment_rental_fee=0)
        self.booking.fee_snapshot={'course':10000,'coach':0,'coach_fee_known':True,'addon':1000,'equipment':1200}
        self.booking.save()
        for people in (self.reservation.number_of_people,2):
            with self.subTest(people=people):
                baseline=self._quote_item(slot,people=people,equipment='rentWithoutyourself')
                quote=self._quote_item(slot,people=people)
                self.assertEqual(quote['difference_amount']-baseline['difference_amount'],350)
                self.assertFalse(quote['items'][0]['addon_already_included'])

    def test_included_assistance_standard_recalc_needs_no_equipment_pricing_for_that_headcount(self):
        slot=self._imported_addon_setup(equipment='purchaseAssistanceTime',need_equipment=True,equipment_rental_fee=0)
        baseline=self._quote_item(slot,people=2,equipment='ownWithoutAssistance')
        EquipmentPricingTier.objects.filter(resort=self.resort_a).delete()
        quote=self._quote_item(slot,people=2)
        self.assertEqual(quote['difference_amount'],baseline['difference_amount'])
        self.assertEqual((quote['items'][0]['equipment_fee'],quote['items'][0]['addon_already_included']),(0,True))

    def test_multi_lesson_equipment_marker_survives_removing_the_first_lesson(self):
        slot=self._imported_addon_setup(addon_fee=1000,equipment='rentWithoutyourself',equipment_rental_fee=0,course_fee=20000)
        self.booking.fee_snapshot={'course':10000,'coach':0,'coach_fee_known':True,'addon':1000,'equipment':1200}
        self.booking.save()
        other=Booking.objects.create(reservation=self.reservation,course_template=self.template,date=self.day+timedelta(days=1),
            start_time=time(9),end_time=time(12),fee_snapshot={'course':10000,'coach':0,'coach_fee_known':True,'addon':None})
        draft=self.draft(number_of_people=2,equipment='rentWithoutyourself')
        draft['changes'][0]['courses']=[{'booking_id':other.pk,'template_id':self.template.pk,'date':str(other.date),
                                         'start_time':'09:00','end_time':'12:00'}]
        draft['changes'][0]['removed_booking_ids']=[self.booking.pk]
        response=self.api.post(self.url,draft,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        snapshot=response.data['data']['items'][0]['courses'][0]['fee_snapshot']
        self.assertEqual((snapshot['equipment'],snapshot['addon']),(1200,1000))

    def test_assistance_with_separate_fee_is_still_charged_when_repriced(self):
        slot=self._imported_addon_setup(addon_fee=1000,equipment='purchaseAssistanceTime',equipment_rental_fee=1200)
        quote=self._quote_item(slot,people=2)
        self.assertEqual(quote['items'][0]['equipment_fee'],350)
        self.assertFalse(quote['items'][0]['addon_already_included'])

    def test_hiding_a_coach_from_new_customers_does_not_break_existing_specified_order_quote(self):
        coach=Coach.objects.create(client=self.tenant,name='既有指定教練',customer_selectable=False)
        coach.campuses.add(self.campus_a);CoachResort.objects.create(coach=coach,resort=self.resort_a)
        self.reservation.is_preferred_coach=True;self.reservation.preferred_coach=coach;self.reservation.coach_fee=700;self.reservation.save()
        data=self.draft(number_of_people=1,equipment=None,is_preferred_coach=True,preferred_coach_id=coach.pk)
        data['changes'][0]['courses'][0].update(start_time='10:00',end_time='13:00')
        response=self.api.post(self.url,data,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['difference_amount'],0)
        self.assertEqual(response.data['data']['items'][0]['coach_fee'],700)

    def test_switching_or_removing_designated_coach_keeps_unknown_booking_price_snapshot(self):
        old, new = [Coach.objects.create(client=self.tenant, name=name, languages=['zh'], customer_selectable=True)
                    for name in ('QA原教練', 'QA新教練')]
        new.campuses.add(self.campus_a)
        CoachResort.objects.create(coach=new, resort=self.resort_a)
        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = old
        self.reservation.coach_fee = 1100
        self.reservation.save()
        for specified, coach_id in ((True, new.pk), (False, None)):
            with self.subTest(specified=specified):
                draft = self.draft(number_of_people=1, equipment=self.reservation.equipment,
                    is_preferred_coach=specified, preferred_coach_id=coach_id)
                response = self.api.post(self.url, draft, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                quote = response.data['data']
                self.assertEqual(quote['difference_amount'], 0)
                self.assertEqual(quote['items'][0]['coach_fee'], 1100)
                self.assertIsNone(quote['items'][0]['courses'][0]['fee_snapshot'])

    def test_discount_only_change_reprices_the_group(self):
        self.pricing.base_price_off_peak = 11000
        self.pricing.save()
        draft = self.draft(number_of_people=1, equipment=self.reservation.equipment, discount_amount=700)
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        self.assertEqual((quote['new_total'], quote['difference_amount']), (10300, 800))
        self.assertTrue(quote['items'][0]['price_basis_changed'])

    def test_manual_discount_and_per_person_billing_return_a_negative_difference_without_refunding(self):
        self.template.billing_mode='per_person';self.template.save()
        response=self.api.post(self.url,self.draft(discount_amount=3000),format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['new_total'],17000)
        self.assertTrue(response.data['data']['items'][0]['discount_changed'])
        self.pricing.base_price_off_peak=3000;self.pricing.save()
        response=self.api.post(self.url,self.draft(),format='json')
        self.assertEqual(response.data['data']['difference_amount'],-4000)
        self.assertEqual(Payment.objects.count(),0)

    def test_each_booking_keeps_its_own_template_for_mixed_half_and_full_day_time_changes(self):
        full=CourseTemplate.objects.create(course_type=self.template.course_type,name='全天',duration_hours=6,max_capacity=4)
        full.resorts.add(self.resort_a)
        self.booking.course_template=self.template;self.booking.save()
        second=Booking.objects.create(reservation=self.reservation,course_template=full,date=self.day+timedelta(days=1),start_time='09:00',end_time='15:00')
        self.reservation.course_template=full;self.reservation.course_fee=28000;self.reservation.save()
        self.pricing.base_price_off_peak=99000;self.pricing.save()
        data=self.draft(number_of_people=1,equipment=None)
        data['changes'][0]['courses'][0].update(start_time='10:00',end_time='13:00')
        data['changes'][0]['courses'].append({'booking_id':second.pk,'template_id':full.pk,'date':str(second.date),'start_time':'10:00','end_time':'16:00'})
        response=self.api.post(self.url,data,format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.assertEqual(response.data['data']['new_total'],27500)
        self.assertEqual(response.data['data']['difference_amount'],0)

    def test_booking_creation_records_validated_template_and_old_records_remain_unknown(self):
        from booking.api_views import CreateReservationAPI, SuperScheduleAPI
        from API.admin_serializers import BookingAdminSerializer
        self.assertIsNone(self.booking.course_template_id)
        course={'courseTemplateId':self.template.pk,'courseTypeId':self.template.course_type_id,'date':str(self.day),
            'timeSlotStart':'09:00','timeSlotEnd':'12:00','courseTemplateName':self.template.name,'courseTypeName':'單板'}
        created=CreateReservationAPI()._create_booking(self.reservation,course)
        self.assertEqual(created.course_template_id,self.template.pk)
        other=SuperScheduleAPI()._create_single_day_reservation(self.group,{'resort':self.resort_a.name,'peopleCount':1,'equipmentOption':'own_equipment'},course)
        self.assertEqual(other.bookings.get().course_template_id,self.template.pk)
        serializer=BookingAdminSerializer(created,data={'course_template':None},partial=True)
        self.assertTrue(serializer.is_valid(),serializer.errors)
        self.assertNotIn('course_template',serializer.validated_data)

    def test_scope_summary_roles_and_csrf(self):
        self.assertEqual(self.api.post(self.url,self.draft(),format='json',HTTP_X_CAMPUS_ID=str(self.campus_b.pk)).status_code,404)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.post(self.url,self.draft(),format='json').status_code,403)
        api=APIClient(enforce_csrf_checks=True);api.force_login(self.superuser)
        self.assertEqual(api.post(self.url,self.draft(),format='json').status_code,403)


class DesignatedWithoutCoachTests(TestCase):
    """資料庫是「客人指定、但沒有教練」（匯入時撞課而待人工排課）時的修改課程行為。"""

    draft = OrderAmendmentQuoteTests.draft

    def setUp(self):
        OrderAmendmentQuoteTests.setUp(self)
        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = None
        self.reservation.status = 'manual_assignment_needed'
        self.reservation.save()

    def test_editor_options_report_the_real_state_so_the_dropdown_cannot_show_a_false_choice(self):
        response = self.api.get(f'/api/admin/snowland/orders/{self.group.pk}/amendment-options/')
        self.assertEqual(response.status_code, 200, response.data)
        item = response.data['data']['items'][0]
        self.assertIs(item['is_preferred_coach'], True)
        self.assertIsNone(item['preferred_coach_id'])

    def test_saving_designated_without_a_coach_is_rejected_with_a_chinese_reason(self):
        response = self.api.post(self.url, self.draft(is_preferred_coach=True, preferred_coach_id=None), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('請選擇指定教練或改為不指定', str(response.data))
        self.assertNotIn('清除指定教練編號', str(response.data))
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.is_preferred_coach, self.reservation.preferred_coach_id), (True, None))

    def test_choosing_no_designation_really_clears_the_designation(self):
        response = self.api.post(self.url, self.draft(is_preferred_coach=False, preferred_coach_id=None), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIs(response.data['data']['items'][0]['is_preferred_coach'], False)
        self.assertIsNone(response.data['data']['items'][0]['preferred_coach_id'])
