from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from threading import Barrier

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.models import Coach
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate, CourseType, DiscountCode
from Resorts.models import Campus, EquipmentAssistanceTimeSlot, ResortFee, Resorts
from booking.models import Booking, Reservation, ReservationGroup, StaffBookingLink
from booking.tests_policy_support import checkout_policy_acknowledgement


from booking.tests_pricing_modes import add_pool_coaches


def without_groups(preview):
    return {key: value for key, value in preview.items() if key != 'groups'}


class StaffLinkFixture:
    def setUp(self):
        self.tenant = Client.objects.create(internal_code='snowland', name='測試學校')
        self.other_tenant = Client.objects.create(internal_code='other', name='另一所學校')
        self.campus = Campus.objects.create(client=self.tenant, code='a', name='甲校區')
        self.other_campus = Campus.objects.create(client=self.tenant, code='b', name='乙校區')
        self.resort = Resorts.objects.create(
            client=self.tenant, name='QAResort', display_name='測試雪場', auto_scheduling_enabled=False,
        )
        self.campus.resorts.add(self.resort)
        category = CourseCategory.objects.create(client=self.tenant, name='滑雪')
        self.kind = CourseType.objects.create(category=category, name='雙板')
        self.template = CourseTemplate.objects.create(course_type=self.kind, name='半天課', duration_hours=4)
        self.template.resorts.add(self.resort)
        self.pricing = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=10000, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=6,
        )
        self.pricing.templates.add(self.template)
        self.default_pool = add_pool_coaches(self.tenant, self.resort, self.kind)
        self.author = self.coach('link-author', self.campus)
        self.member = get_user_model().objects.create_user('link-member')
        self.cart = [{
            'id': 'first-group', 'campusId': self.campus.pk, 'resort': self.resort.name,
            'resortName': self.resort.display_name, 'courseCategory': category.name,
            'coach': 'any', 'peopleCount': 1, 'abilityLevel': 'no_exp', 'language': 'zh',
            'equipment': False, 'equipmentOption': 'own_equipment', 'totalPrice': 10000,
            'courses': [{
                'date': str(timezone.localdate() + timedelta(days=30)),
                'courseTypeId': self.kind.pk, 'courseTemplateId': self.template.pk,
                'courseTemplateName': self.template.name, 'durationHours': 4,
                'timeSlotStart': '09:00', 'timeSlotEnd': '13:00', 'price': 10000,
            }],
        }]
        self.link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, created_by=self.author, title='QA 代客訂課',
            expires_at=timezone.now() + timedelta(days=2), cart_snapshot=self.cart,
        )
        self.admin_url = f'/api/admin/snowland/staff-booking-links/{self.link.pk}/'
        self.public_url = f'/booking/snowland/api/staff-booking-link/{self.link.token}/'
        self.checkout_url = '/booking/snowland/api/create-reservation/'

    def api_for(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def coach(self, username, campus):
        user = get_user_model().objects.create_user(username)
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=user, is_coach=True)
        membership.campuses.add(campus)
        coach = Coach.objects.create(client=self.tenant, user=user, name=username)
        coach.campuses.add(campus)
        return user

    def manager(self, username, campus):
        user = get_user_model().objects.create_user(username)
        membership = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, is_manager=True, role='campus_manager',
            all_campuses=False, admin_permissions=['booking_links'],
        )
        membership.campuses.add(campus)
        return user

    def load_tab(self):
        response = APIClient().get(self.public_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('no-store', response.headers['Cache-Control'])
        return {
            'cart': response.data['cart_snapshot'],
            'staff_link': response.data['token'],
            'staff_link_version': response.data['snapshot_version'],
            **checkout_policy_acknowledgement(),
            'contact': {
                'name': '測試會員', 'phone': '0900000000', 'messengerType': 'line', 'messengerId': 'qa-link',
            },
        }

    def edit(self, *, cart=None, version=0, user=None, **extra):
        return self.api_for(user or self.author).patch(self.admin_url, {
            'cart_snapshot': self.cart if cart is None else cart,
            'snapshot_version': version, **extra,
        }, format='json')


class StaffBookingLinkEditTests(StaffLinkFixture, TestCase):
    def test_missing_course_names_keep_mixed_staff_link_quote_and_payment(self):
        photo_type = CourseType.objects.create(
            category=CourseCategory.objects.create(client=self.tenant, name='攝影', service_type='photo'),
            name='攝影方案',
        )
        photo_template = CourseTemplate.objects.create(course_type=photo_type, name='半日攝影', duration_hours=4)
        photo_template.resorts.add(self.resort)
        photo_price = CoursePricing.objects.create(
            resort=self.resort, base_price_off_peak=15000, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=6,
        )
        photo_price.templates.add(photo_template)
        ski = deepcopy(self.cart[0])
        ski['courses'][0]['courseTypeName'] = self.kind.name
        photo = {**ski, 'id': 'photo-group', 'serviceType': 'photo', 'courseCategory': '攝影', 'totalPrice': 15000}
        photo['courses'] = [{
            **ski['courses'][0], 'courseTypeId': photo_type.pk, 'courseTypeName': photo_type.name,
            'courseTemplateId': photo_template.pk, 'courseTemplateName': photo_template.name, 'price': 15000,
        }]
        full_cart = [ski, photo]
        StaffBookingLink.objects.filter(pk=self.link.pk).update(cart_snapshot=full_cart, quoted_total=25000)
        member_api = self.api_for(self.member)
        preview_url = '/booking/snowland/api/discount-preview/'
        baseline = member_api.post(preview_url, self.load_tab(), format='json')
        self.assertEqual(baseline.status_code, 200, baseline.data)
        self.assertEqual(baseline.data['item_subtotals'], [10000, 15000])

        partial_cart = deepcopy(full_cart)
        del partial_cart[0]['courses'][0]['courseTypeName']
        del partial_cart[1]['courses'][0]['courseTemplateName']
        StaffBookingLink.objects.filter(pk=self.link.pk).update(cart_snapshot=partial_cart)
        response = APIClient().get(self.public_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['course_names'], {
            'types': {self.kind.pk: self.kind.name}, 'templates': {photo_template.pk: photo_template.name},
        })
        self.assertEqual(response.data['cart_snapshot'], partial_cart)
        payload = self.load_tab()
        preview = member_api.post(preview_url, payload, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data, baseline.data)

        self.link.refresh_from_db()
        self.assertEqual(self.link.cart_snapshot, partial_cart)
        created = member_api.post(self.checkout_url, payload, format='json')
        self.assertEqual(created.status_code, 200, created.data)
        amounts = []
        for group_id in created.data['reservation_group_ids']:
            payment = member_api.get('/booking/snowland/api/payment-info/', {'reservation_group': group_id})
            self.assertEqual(payment.status_code, 200, payment.data)
            amounts.append(payment.data['total_amount'])
        self.assertCountEqual(amounts, baseline.data['item_subtotals'])
        self.assertEqual(sum(amounts), baseline.data['total'])

    def test_preview_rejects_a_duplicate_lesson_instead_of_charging_twice(self):
        self.pricing.base_price_off_peak = 21700
        self.pricing.save(update_fields=['base_price_off_peak'])
        lesson = {**self.cart[0]['courses'][0], 'price': 21700}
        original_group = {**self.cart[0], 'courses': [lesson], 'totalPrice': 21700}
        StaffBookingLink.objects.filter(pk=self.link.pk).update(cart_snapshot=[original_group])
        duplicate_group = {**original_group, 'courses': [
            lesson, {**lesson, 'segmentId': 'appended-segment', 'timeSlotStart': '09:00:00'},
        ]}

        preview = self.api_for(self.author).post(
            self.admin_url + 'preview/', {'cart_snapshot': [duplicate_group]}, format='json',
        )

        self.assertEqual(preview.status_code, 400, preview.data)
        self.assertIn('同組已有相同課程', str(preview.data['cart_snapshot']))

        saved = self.edit(cart=[duplicate_group])
        self.assertEqual(saved.status_code, 400, saved.data)
        current = self.api_for(self.author).get(self.admin_url)
        self.assertEqual(current.data['cart_snapshot'], [original_group])
        self.assertEqual(current.data['snapshot_version'], 0)

    def test_preview_accepts_same_slot_in_another_group_and_same_day_in_another_slot(self):
        lesson = self.cart[0]['courses'][0]
        afternoon = {**lesson, 'timeSlotStart': '13:00', 'timeSlotEnd': '17:00'}
        cart = [
            {**self.cart[0], 'courses': [lesson, afternoon]},
            {**self.cart[0], 'id': 'second-group'},
        ]

        preview = self.api_for(self.author).post(
            self.admin_url + 'preview/', {'cart_snapshot': cart}, format='json',
        )

        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual([group['new']['lessons'] for group in preview.data['groups']], [2, 1])
        self.assertEqual(preview.data['subtotal'], 30000)

    def test_existing_order_with_duplicate_lessons_is_still_readable(self):
        order = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.member)
        reservation = Reservation.objects.create(
            group=order, resort=self.resort, course_type=self.kind, course_template=self.template,
        )
        lesson = self.cart[0]['courses'][0]
        bookings = [
            Booking.objects.create(
                reservation=reservation, course_template=self.template, date=lesson['date'],
                start_time=lesson['timeSlotStart'], end_time=lesson['timeSlotEnd'],
            )
            for _ in range(2)
        ]
        admin = get_user_model().objects.create_superuser('qa-order-admin')

        response = self.api_for(admin).get(f'/api/admin/snowland/orders/{order.pk}/')

        self.assertEqual(response.status_code, 200, response.data)
        lessons = response.data['data']['reservations'][0]['bookings']
        self.assertCountEqual([lesson['id'] for lesson in lessons], [booking.pk for booking in bookings])

    def test_console_hides_link_for_archived_order_but_allows_live_sibling(self):
        api = self.api_for(self.author)
        order = ReservationGroup.objects.create(
            client=self.tenant, campus=self.campus, booking_contact={'staff_link_token': str(self.link.token)},
        )
        self.assertEqual(api.get(self.admin_url).status_code, 200)
        ReservationGroup.all_objects.filter(pk=order.pk).update(is_deleted=True)
        self.assertEqual(api.get(self.admin_url).status_code, 404)
        ReservationGroup.objects.create(
            client=self.other_tenant, booking_contact={'staff_link_token': str(self.link.token)},
        )
        self.assertEqual(api.get(self.admin_url).status_code, 404)
        ReservationGroup.objects.create(
            client=self.tenant, campus=self.campus, booking_contact={'staff_link_token': str(self.link.token)},
        )
        self.assertEqual(api.get(self.admin_url).status_code, 200)

    def test_creator_and_campus_manager_update_the_same_link(self):
        StaffBookingLink.objects.filter(pk=self.link.pk).update(
            cart_snapshot=[{**self.cart[0], 'internal_note': '舊版欄位'}],
        )
        existing = self.api_for(self.author).get(self.admin_url)
        self.assertTrue(existing.data['can_edit'])
        self.assertEqual(existing.data['cart_snapshot'], self.cart)
        created_token = str(self.link.token)
        new_cart = [{**self.cart[0], 'courses': [
            {**self.cart[0]['courses'][0], 'date': str(timezone.localdate() + timedelta(days=32))}
        ]}]
        first = self.edit(cart=new_cart)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['snapshot_version'], 1)
        self.assertEqual(first.data['token'], created_token)
        changed = self.load_tab()
        self.assertEqual(changed['cart'][0]['courses'][0]['date'], new_cart[0]['courses'][0]['date'])
        second = self.edit(cart=new_cart, user=self.manager('link-manager', self.campus), version=1)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(second.data['snapshot_version'], 1)
        self.assertEqual(second.data['token'], created_token)
        self.assertEqual(StaffBookingLink.objects.count(), 1)
        self.assertEqual(self.edit(version=0).status_code, 409)

    def test_other_coaches_campus_managers_and_tenants_cannot_preview_or_edit(self):
        outside = get_user_model().objects.create_user('other-manager')
        TenantStaffMembership.objects.create(client=self.other_tenant, user=outside, is_manager=True, role='hq_admin')
        for user, expected in (
            (self.coach('other-coach', self.campus), 404),
            (self.coach('other-campus-coach', self.other_campus), 404),
            (self.manager('other-campus-manager', self.other_campus), 404),
            (outside, 403),
        ):
            with self.subTest(user=user.username):
                self.assertEqual(self.edit(user=user).status_code, expected)
                self.assertEqual(self.api_for(user).post(self.admin_url + 'preview/', {
                    'cart_snapshot': self.cart,
                }, format='json').status_code, expected)
        self.assertEqual(self.edit(campus=self.other_campus.pk).status_code, 403)
        self.assertEqual(APIClient().get(self.public_url.replace('/snowland/', '/other/')).status_code, 404)

    def test_unavailable_link_and_setting_disable_edit(self):
        api = self.api_for(self.author)
        for field, value in (
            ('used_at', timezone.now()), ('expires_at', timezone.now()), ('is_active', False),
        ):
            with self.subTest(field=field):
                StaffBookingLink.objects.filter(pk=self.link.pk).update(**{field: value})
                self.assertFalse(api.get(self.admin_url).data['can_edit'])
                self.assertEqual(self.edit().status_code, 400)
                self.assertEqual(api.post(self.admin_url + 'preview/', {'cart_snapshot': self.cart}, format='json').status_code, 400)
                StaffBookingLink.objects.filter(pk=self.link.pk).update(**{field: getattr(self.link, field)})
        self.assertEqual(self.edit(expires_at=timezone.now().isoformat()).status_code, 400)
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={'staff_booking_link_edit_enabled': False})
        self.assertFalse(api.get(self.admin_url).data['can_edit'])
        self.assertEqual(self.edit().status_code, 403)
        self.assertEqual(APIClient().get(self.public_url).status_code, 200)

    def test_preview_and_save_use_live_fees_and_discounts(self):
        ResortFee.objects.create(resort=self.resort, fee_type='equipment_1to3', price=1200)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.resort, label='裝備協助')
        early_bird = DiscountCode.objects.create(
            client=self.tenant, code='QA-EB', discount_type=DiscountCode.DISCOUNT_TYPE_PERCENT,
            discount_value=10, apply_scope=DiscountCode.APPLY_SCOPE_SKI, is_auto_apply=True,
            end_at=timezone.now() + timedelta(days=1),
        )
        cart = [{**self.cart[0], 'equipment': True, 'equipmentOption': 'extra_time_help',
                 'equipmentAssistanceTimeSlotId': slot.pk, 'totalPrice': 1}]
        api = self.api_for(self.author)
        preview = api.post(self.admin_url + 'preview/', {'cart_snapshot': cart}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['groups'], [{
            'id': 'first-group', 'resort_name': self.resort.display_name, 'course_category': '滑雪',
            'old': {'lessons': 1, 'course_fee': None, 'coach_fee': None, 'language_fee': None,
                    'equipment_fee': None, 'subtotal': 10000},
            'new': {'lessons': 1, 'course_fee': 10000, 'coach_fee': 0, 'language_fee': 0,
                    'equipment_fee': 1200, 'subtotal': 11200},
        }])
        self.assertEqual(without_groups(preview.data), {
            'previous_subtotal': 10000, 'subtotal': 11200, 'subtotal_difference': 1200,
            'discount_total': 1000, 'total': 10200, 'previous_total': None, 'total_difference': None,
        })
        self.assertEqual(self.load_tab()['staff_link_version'], 0)
        edited = self.edit(cart=cart, expected_quote={'subtotal': 11200, 'total': 10200})
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data['quoted_total'], 10200)

        early_bird.end_at = timezone.now() - timedelta(seconds=1)
        early_bird.save(update_fields=['end_at'])
        self.pricing.base_price_off_peak = 12000
        self.pricing.save(update_fields=['base_price_off_peak'])
        self.assertEqual(self.edit(cart=cart, version=1, expected_quote={
            'subtotal': 11200, 'total': 10200,
        }).status_code, 409)
        current = self.edit(cart=cart, version=1)
        self.assertEqual(current.status_code, 200, current.data)
        self.assertEqual(without_groups(current.data['price_preview']), {
            'previous_subtotal': 11200, 'subtotal': 13200, 'subtotal_difference': 2000,
            'discount_total': 0, 'total': 13200, 'previous_total': 10200, 'total_difference': 3000,
        })
        shared = APIClient().get(self.public_url)
        self.assertEqual(shared.data['quoted_total'], 13200)
        group = shared.data['cart_snapshot'][0]
        self.assertEqual((group['courses'][0]['price'], group['equipmentRentalFee'], group['totalPrice']),
                         (12000, 1200, 13200))
        checkout = self.api_for(self.member).post(self.checkout_url, self.load_tab(), format='json')
        self.assertEqual(checkout.status_code, 200, checkout.data)
        self.assertEqual(ReservationGroup.objects.get().reservations.get().payment_amount, 13200)

    def test_metadata_and_unchanged_snapshot_keep_customer_tab_current(self):
        saved = self.edit()
        self.assertEqual(saved.status_code, 200, saved.data)
        old_tab = self.load_tab()
        admin = self.api_for(self.author)
        renamed = admin.patch(self.admin_url, {'title': '更新後的標題'}, format='json')
        self.assertEqual(renamed.status_code, 200, renamed.data)
        self.assertEqual(renamed.data['title'], '更新後的標題')
        self.assertEqual(renamed.data['snapshot_version'], old_tab['staff_link_version'])
        same_cart = self.edit(cart=old_tab['cart'], version=0)
        self.assertEqual(same_cart.status_code, 200, same_cart.data)
        self.assertEqual(same_cart.data['snapshot_version'], old_tab['staff_link_version'])

        checkout = self.api_for(self.member).post(self.checkout_url, old_tab, format='json')
        self.assertEqual(checkout.status_code, 200, checkout.data)
        self.assertEqual(ReservationGroup.objects.count(), 1)

    def test_stale_snapshot_requires_reload_and_two_tabs_can_only_use_link_once(self):
        old_tab = self.load_tab()
        new_cart = [{**self.cart[0], 'courses': [
            {**self.cart[0]['courses'][0], 'date': str(timezone.localdate() + timedelta(days=32))},
        ]}]
        missing_version = self.api_for(self.author).patch(self.admin_url, {'cart_snapshot': new_cart}, format='json')
        self.assertEqual(missing_version.status_code, 409)
        saved = self.edit(cart=new_cart, version=old_tab['staff_link_version'])
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['snapshot_version'], old_tab['staff_link_version'] + 1)
        first_tab, second_tab = self.load_tab(), self.load_tab()
        member = self.api_for(self.member)
        stale = member.post(self.checkout_url, old_tab, format='json')
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(stale.data['error'], 'staff_link_updated')
        self.assertEqual(stale.data['msg'], '內容已更新，請重新確認金額')
        self.assertFalse(ReservationGroup.objects.exists())
        self.link.refresh_from_db()
        self.assertIsNone(self.link.used_at)
        first = member.post(self.checkout_url, first_tab, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        duplicate = self.api_for(self.member).post(self.checkout_url, second_tab, format='json')
        self.assertEqual(duplicate.status_code, 400, duplicate.data)
        self.assertEqual(ReservationGroup.objects.count(), 1)
        self.assertEqual(self.edit(version=1).status_code, 400)


class StaffBookingLinkConcurrencyTests(StaffLinkFixture, TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_two_concurrent_submissions_consume_the_link_once(self):
        tabs = [self.load_tab(), self.load_tab()]
        start = Barrier(2)

        def submit(payload):
            try:
                api = self.api_for(self.member)
                start.wait(timeout=10)
                return api.post(self.checkout_url, payload, format='json').status_code
            finally:
                connections['default'].close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, tabs)), [200, 400])
        self.assertEqual(ReservationGroup.objects.count(), 1)
