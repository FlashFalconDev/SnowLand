from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from booking.models import StaffBookingLink
from Coursekit.models import CoursePricing, CourseTemplate
from Resorts.models import Resorts

from API.tests_staff_booking_link_edit import StaffLinkFixture


class StaffBookingLinkCreatePricingTests(StaffLinkFixture, TestCase):
    list_url = '/api/admin/snowland/staff-booking-links/'

    def create(self, cart, **extra):
        return self.api_for(self.author).post(self.list_url, {
            'campus': self.campus.pk, 'title': 'QA 建立試算',
            'expires_at': (timezone.now() + timedelta(days=2)).isoformat(),
            'cart_snapshot': cart, **extra,
        }, format='json')

    def test_create_stores_server_price_even_when_browser_total_is_wrong(self):
        wrong = [{**self.cart[0], 'totalPrice': 1, 'courseFee': 1, 'coachFee': 0,
                  'courses': [{**self.cart[0]['courses'][0], 'price': 1}]}]
        created = self.create(wrong)
        self.assertEqual(created.status_code, 201, created.data)
        link = StaffBookingLink.objects.get(pk=created.data['id'])
        group = link.cart_snapshot[0]
        self.assertEqual((group['totalPrice'], group['courseFee'], group['courses'][0]['price']),
                         (10000, 10000, 10000))
        self.assertEqual(link.quoted_total, 10000)
        self.assertEqual(created.data['quoted_total'], 10000)
        self.assertEqual(created.data['cart_snapshot'][0]['totalPrice'], 10000)

    def test_preview_and_edit_right_after_create_show_no_difference(self):
        created = self.create([{**self.cart[0], 'totalPrice': 1}])
        self.assertEqual(created.status_code, 201, created.data)
        url = f"{self.list_url}{created.data['id']}/"
        cart = created.data['cart_snapshot']
        api = self.api_for(self.author)
        preview = api.post(url + 'preview/', {'cart_snapshot': cart, 'snapshot_version': 0}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['previous_subtotal'], preview.data['subtotal'])
        self.assertEqual(preview.data['subtotal_difference'], 0)
        self.assertEqual(preview.data['previous_total'], preview.data['total'])
        self.assertEqual(preview.data['total_difference'], 0)
        [breakdown] = preview.data['groups']
        self.assertEqual(breakdown['old'], breakdown['new'])
        saved = api.patch(url, {'cart_snapshot': cart, 'snapshot_version': 0}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data['snapshot_version'], 0)
        self.assertEqual(saved.data['price_preview']['subtotal_difference'], 0)

    def test_create_rejects_cart_the_server_cannot_price(self):
        unpriced = CourseTemplate.objects.create(course_type=self.kind, name='未定價課程', duration_hours=4)
        unpriced.resorts.add(self.resort)
        cart = [{**self.cart[0], 'courses': [{**self.cart[0]['courses'][0], 'courseTemplateId': unpriced.pk}]}]
        created = self.create(cart, title='不應建立')
        self.assertEqual(created.status_code, 400, created.data)
        self.assertIn('cart_snapshot', created.data)
        self.assertFalse(StaffBookingLink.objects.filter(title='不應建立').exists())

    def test_preview_groups_list_added_and_removed_groups(self):
        second = {**self.cart[0], 'id': 'second-group', 'peopleCount': 1}
        api = self.api_for(self.author)
        preview = api.post(self.admin_url + 'preview/', {'cart_snapshot': [second]}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        groups = preview.data['groups']
        self.assertEqual([(g['id'], g['old'] is None, g['new'] is None) for g in groups],
                         [('second-group', True, False), ('first-group', False, True)])
        self.assertEqual(groups[0]['new']['lessons'], 1)
        self.assertEqual(groups[1]['old']['subtotal'], 10000)


class StaffBookingLinkPreviewTransactionTests(StaffLinkFixture, TransactionTestCase):
    def preview_new(self, cart=None):
        return self.api_for(self.author).post(
            '/api/admin/snowland/staff-booking-links/preview-new/',
            {
                'campus': self.campus.pk,
                'title': 'QA 新連結試算',
                'expires_at': (timezone.now() + timedelta(days=2)).isoformat(),
                'cart_snapshot': self.cart if cart is None else cart,
            },
            format='json',
        )

    def preview_existing(self, cart=None):
        return self.api_for(self.author).post(
            self.admin_url + 'preview/',
            {'cart_snapshot': self.cart if cart is None else cart, 'snapshot_version': self.link.snapshot_version},
            format='json',
        )

    def test_new_preview_works_without_a_transaction(self):
        self.assertFalse(connection.in_atomic_block)
        # Exercise Django's row-lock checks on SQLite as well as on MySQL.
        with patch.object(connection.features, 'has_select_for_update', True):
            response = self.preview_new()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['total'], 10000)
        self.assertEqual(StaffBookingLink.objects.count(), 1)

    def test_existing_preview_does_not_take_a_row_lock_or_update_the_link(self):
        with patch.object(connection.features, 'has_select_for_update', True):
            response = self.preview_existing()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['total'], 10000)
        self.link.refresh_from_db()
        self.assertEqual(self.link.cart_snapshot, self.cart)
        self.assertEqual(self.link.snapshot_version, 0)
        self.assertEqual(StaffBookingLink.objects.count(), 1)

    def test_previews_reject_a_closed_resort(self):
        self.resort.frontend_booking_enabled = False
        self.resort.save(update_fields=['frontend_booking_enabled'])

        for preview in (self.preview_new, self.preview_existing):
            with self.subTest(preview=preview.__name__):
                with patch.object(connection.features, 'has_select_for_update', True):
                    response = preview()
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('目前未開放訂課', str(response.data))
        self.assertEqual(StaffBookingLink.objects.count(), 1)

    def test_cross_resort_previews_price_each_group_without_writing_the_link(self):
        other_resort = Resorts.objects.create(client=self.tenant, name='QASecondResort', display_name='第二雪場')
        self.campus.resorts.add(other_resort)
        self.template.resorts.add(other_resort)
        price = CoursePricing.objects.create(
            resort=other_resort, base_price_off_peak=14500, peak_season_surcharge=0,
            additional_person_fee=0, max_capacity=6,
        )
        price.templates.add(self.template)
        cart = [*self.cart, {**self.cart[0], 'id': 'second-group', 'resort': other_resort.name,
                            'resortName': other_resort.display_name}]
        with patch.object(connection.features, 'has_select_for_update', True):
            for preview in (self.preview_new, self.preview_existing):
                with self.subTest(preview=preview.__name__):
                    response = preview(cart)
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual(response.data['total'], 24500)
                    self.assertEqual([item['new']['subtotal'] for item in response.data['groups']], [10000, 14500])
        self.link.refresh_from_db()
        self.assertEqual(self.link.cart_snapshot, self.cart)
        self.assertEqual(self.link.snapshot_version, 0)
        self.assertEqual(StaffBookingLink.objects.count(), 1)
