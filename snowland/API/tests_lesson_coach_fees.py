from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from API import tests_order_amendments as amendment, tests_order_amendment_confirm as confirmation
from Client.models import ModuleInfo, ModuleSetting
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Resorts.models import ResortFee
from booking.api_views import compute_cart_item_pricing_authoritative
from booking.currency import settlement_summary
from booking.lesson_coach_fees import POLICY_KEY, SNAPSHOT_KEY
from booking.models import Booking, Payment, Reservation, ReservationGroup, StaffBookingLink
from booking.tests_policy_support import checkout_policy_acknowledgement


class LessonCoachFeeTests(TestCase):
    def setUp(self):
        amendment.OrderAmendmentQuoteTests.setUp(self)
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA booking'})
        self.setting = ModuleSetting.objects.create(
            client=self.tenant, module=module, settings={POLICY_KEY: {'enabled': True}},
        )
        self.coach = confirmation.OrderAmendmentConfirmTests.make_designation_coach(self, 'QA 指定教練')
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_general', price=800)

    def confirmed_draft(self):
        self.reservation.is_preferred_coach = True
        self.reservation.preferred_coach = self.coach
        self.reservation.course_fee = 20000
        self.reservation.coach_fee = 1600
        self.reservation.save()
        self.booking.course_template = self.template
        self.booking.fee_snapshot = {'course': 10000, 'coach': 800}
        self.booking.save()
        self.second = Booking.objects.create(
            reservation=self.reservation, course_template=self.template, date=self.day + timedelta(days=1),
            start_time=self.booking.start_time, end_time=self.booking.end_time, fee_snapshot={'course': 10000, 'coach': 800},
        )
        draft = amendment.OrderAmendmentQuoteTests.draft(
            self, number_of_people=1, equipment=self.reservation.equipment, is_preferred_coach=True,
            preferred_coach_id=self.coach.pk,
        )
        courses = draft['changes'][0]['courses']
        courses.append({**courses[0], 'booking_id': self.second.pk, 'date': str(self.second.date)})
        courses[1]['coach_fee_override'] = {'mode': 'waive', 'reason': 'QA 第二堂免收'}
        return draft

    def test_paid_quote_confirm_retry_preserves_original_receipt_and_lesson_partition(self):
        draft = self.confirmed_draft()
        self.group.currency_snapshot = {'currency': 'JPY', 'rate': '4.5'}
        self.group.save(update_fields=['currency_snapshot'])
        receipt = {**settlement_summary(self.group, base_amount=21100), 'confirmed_at': timezone.now().isoformat()}
        payment = Payment.objects.create(
            reservation_group=self.group, user=self.manager, status='paid',
            DataJSON={'amount': 21100, 'settlement': receipt},
        )
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        quote = response.data['data']
        self.assertEqual((quote['previous_total'], quote['new_total'], quote['difference_amount']), (21100, 20300, -800))
        self.assertEqual(quote['settlement']['difference_amount'], -3600)
        self.assertEqual([x['fee_snapshot']['coach'] for x in quote['items'][0]['courses']], [800, 0])
        self.assertEqual(Booking.objects.get(pk=self.second.pk).fee_snapshot['coach'], 800)
        body = {**draft, 'quote_token': quote['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA check', 'confirmed': True}
        confirm_url = self.url.replace('amendment-quote/', 'amendment-confirm/')
        result = self.api.post(confirm_url, body, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['data']['settlement']['balance_amount'], -3600)
        self.assertTrue(self.api.post(confirm_url, body, format='json').data['data']['duplicate'])
        self.assertEqual(self.group.amendments.count(), 1)
        from .order_group_split import _verified_lesson_fee_amendment
        adjustment = self.group.amendments.get()
        self.assertTrue(adjustment.requires_confirmed_receipt)
        self.assertTrue(_verified_lesson_fee_amendment(adjustment, self.reservation))
        payment.refresh_from_db()
        self.reservation.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(payment.DataJSON, {'amount': 21100, 'settlement': receipt})
        self.assertEqual(self.reservation.payment_amount, 20300)
        self.assertEqual(self.second.fee_snapshot[SNAPSHOT_KEY]['source'], 'amendment')
        self.assertEqual(self.second.fee_snapshot[SNAPSHOT_KEY]['actor_id'], self.superuser.pk)
        version = self.group.revisions.latest('version').snapshot
        self.assertIn('QA 第二堂免收', str(version))
        self.setting.settings = {}
        self.setting.save(update_fields=['settings'])
        draft['changes'][0]['courses'][1].pop('coach_fee_override')
        response = self.api.post(self.url, draft, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['new_total'], 20300)

    def test_requires_both_permissions_and_campus_scope(self):
        draft = self.confirmed_draft()
        membership = TenantStaffMembership.objects.create(client=self.tenant, user=self.manager, role='hq_admin',
                                                           is_manager=True, admin_permissions=[])
        self.api.force_authenticate(self.manager)
        for permissions in (['order_edit'], ['order_payments']):
            with self.subTest(permissions=permissions):
                membership.admin_permissions = permissions
                membership.save(update_fields=['admin_permissions'])
                self.assertEqual(self.api.post(self.url, draft, format='json').status_code, 403)
        membership.admin_permissions = ['order_edit', 'order_payments']
        membership.save(update_fields=['admin_permissions'])
        wrong_campus = self.api.post(self.url, draft, format='json', HTTP_X_CAMPUS_ID=str(self.campus_b.pk))
        self.assertIn(wrong_campus.status_code, (403, 404))
        accepted = self.api.post(self.url, draft, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)

    def test_unknown_and_mismatched_history_cannot_support_automatic_change(self):
        draft = self.confirmed_draft()
        for snapshot in (None, {'course': 10000, 'coach': 800, 'coach_fee_known': False},
                         {'course': 10000, 'coach': 999}):
            with self.subTest(snapshot=snapshot):
                Booking.objects.filter(pk=self.second.pk).update(fee_snapshot=snapshot)
                response = self.api.post(self.url, draft, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(self.group.amendments.exists())

    def cart(self):
        return {
            'id': 'qa-group', 'resort': self.resort_a.name, 'peopleCount': 1, 'campusId': self.campus_a.pk,
            'coach': self.coach.pk,
            'courses': [
                {'courseTemplateId': self.template.pk, 'courseTypeId': self.template.course_type_id,
                 'date': str(self.day + timedelta(days=offset)), 'timeSlotStart': '09:00', 'timeSlotEnd': '12:00'}
                for offset in range(2)
            ],
        }

    def test_template_waiver_includes_designation_and_retains_roster_isolation(self):
        url = f'/api/admin/snowland/course-templates/{self.template.pk}/lesson-coach-fee/'
        response = self.api.patch(url, {'mode': 'waive'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['mode'], 'waive')
        item = self.cart()
        self.assertEqual(compute_cart_item_pricing_authoritative(item)['coach_fee'], 0)
        replacement = confirmation.OrderAmendmentConfirmTests.make_designation_coach(self, 'QA 名單限制')
        self.template.allowed_coaches.add(replacement)
        with self.assertRaisesMessage(ValueError, '不符合'):
            compute_cart_item_pricing_authoritative(item)
        kind = CourseType.objects.create(category=CourseCategory.objects.create(client=self.other_tenant, name='QA'),
                                         name=self.template.course_type.name)
        other = CourseTemplate.objects.create(course_type=kind, name=self.template.name, duration_hours=3)
        self.assertEqual(self.api.patch(f'/api/admin/snowland/course-templates/{other.pk}/lesson-coach-fee/',
                                        {'mode': 'waive'}, format='json').status_code, 404)

    def test_staff_link_prices_match_saved_quote_and_lessons(self):
        item = self.cart()
        item['courses'][1]['coachFeeOverride'] = {'mode': 'waive', 'reason': 'QA 代客免收'}
        self.assertEqual(compute_cart_item_pricing_authoritative(item)['coach_fee'], 1600)
        body = {'campus': self.campus_a.pk, 'title': 'QA 代客',
                'expires_at': (timezone.now() + timedelta(days=1)).isoformat(), 'cart_snapshot': [item]}
        url = '/api/admin/snowland/staff-booking-links/'
        response = self.api.post(url + 'preview-new/', body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['groups'][0]['new']['coach_fee'], 800)
        self.assertEqual(self.api.post(url, body, format='json').status_code, 409)
        body['expected_quote'] = {k: response.data[k] for k in ('subtotal', 'total')}
        result = self.api.post(url, body, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        link = StaffBookingLink.objects.get(pk=result.data['id'])
        private = link.cart_snapshot[0]['courses'][1]['coachFeeOverride']
        self.assertEqual(private['actor_id'], self.superuser.pk)
        view = self.api.get(f'/booking/snowland/api/staff-booking-link/{link.token}/')
        self.assertEqual(view.status_code, 200, view.data)
        self.assertNotIn('coachFeeOverride', view.data['cart_snapshot'][0]['courses'][1])
        request = {'staff_link': str(link.token), 'cart': view.data['cart_snapshot']}
        preview = self.api.post('/booking/snowland/api/discount-preview/', request, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['subtotal'], result.data['quoted_total'])
        payload = {**request, **checkout_policy_acknowledgement(),
                   'contact': {'name': 'QA', 'email': 'guest@example.test', 'phone': '0900000000',
                               'messengerType': 'LINE', 'messengerId': 'qa-only'}}
        created = self.api.post('/booking/snowland/api/create-reservation/', payload, format='json')
        self.assertEqual(created.status_code, 200, created.data)
        reservation = ReservationGroup.objects.get(pk=created.data['reservation_group_ids'][0]).reservations.get()
        self.assertEqual(reservation.coach_fee, 800)
        fees = list(reservation.bookings.order_by('date').values_list('fee_snapshot', flat=True))
        self.assertEqual([fee['coach'] for fee in fees], [800, 0])
        self.assertEqual(fees[1][SNAPSHOT_KEY]['source'], 'staff_link')

    def test_legacy_staff_links_keep_standard_checkout_prices(self):
        for index, preset in enumerate((False, True)):
            with self.subTest(preset_cart=preset):
                item = self.cart()
                for offset, lesson in enumerate(item['courses']):
                    lesson['date'] = str(self.day + timedelta(days=7 * index + offset))
                link = StaffBookingLink.objects.create(
                    client=self.tenant, campus=self.campus_a, created_by=self.superuser,
                    expires_at=timezone.now() + timedelta(days=1), cart_snapshot=[item] if preset else [],
                )
                requested_cart = {'cart': [item]}
                preview_url = '/booking/snowland/api/discount-preview/'
                ordinary = self.api.post(preview_url, requested_cart, format='json')
                self.assertEqual(ordinary.status_code, 200, ordinary.data)
                selection = {**requested_cart, 'staff_link': str(link.token)}
                preview = self.api.post(preview_url, selection, format='json')
                self.assertEqual(preview.status_code, 200, preview.data)
                self.assertEqual(preview.data['subtotal'], ordinary.data['subtotal'])

                checkout = self.api.post('/booking/snowland/api/create-reservation/', {
                    **selection, **checkout_policy_acknowledgement(),
                    'contact': {'name': 'QA', 'email': 'guest@example.test', 'phone': '0900000000',
                                'messengerType': 'LINE', 'messengerId': 'qa-only'},
                }, format='json')
                self.assertEqual(checkout.status_code, 200, checkout.data)
                order = ReservationGroup.objects.get(pk=checkout.data['reservation_group_ids'][0])
                self.assertEqual(order.campus, self.campus_a)
                reservation = order.reservations.get()
                self.assertEqual(reservation.payment_amount, ordinary.data['subtotal'])
                self.assertEqual(reservation.coach_fee, 1600)
                self.assertEqual(
                    [row['coach'] for row in reservation.bookings.order_by('date').values_list('fee_snapshot', flat=True)],
                    [800, 800],
                )

    def test_no_name_rules_and_independent_photo_template_waiver(self):
        self.template.minimum_coach_price_level = 'Lv2'
        self.template.save(update_fields=['minimum_coach_price_level'])
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_lv2', price=1200)
        cart = {**self.cart(), 'coach': 'any'}
        self.assertEqual(compute_cart_item_pricing_authoritative(cart)['coach_fee'], 2400)
        self.template.minimum_coach_price_level = ''
        self.template.save(update_fields=['minimum_coach_price_level'])
        self.template.allowed_coaches.add(self.coach)
        self.assertEqual(compute_cart_item_pricing_authoritative(cart)['coach_fee'], 1600)
        category = self.template.course_type.category
        category.service_type = 'photo'
        category.save(update_fields=['service_type'])
        self.setting.settings = {POLICY_KEY: {'enabled': True, 'templates': {str(self.template.pk): 'waive'}}}
        self.setting.save(update_fields=['settings'])
        response = self.api.get('/booking/snowland/api/calculate-price/', {
            'template_id': self.template.pk, 'resort': self.resort_a.name, 'course_date': str(self.day),
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['coach_fee'], 0)
        self.assertEqual(compute_cart_item_pricing_authoritative(cart)['coach_fee'], 0)

    def test_partial_cancellation_rechecks_lesson_source_and_requires_receipt(self):
        self.confirmed_draft()
        self.second.fee_snapshot = {'course': 10000, 'coach': 800, SNAPSHOT_KEY: {'mode': 'charge'}}
        self.second.save(update_fields=['fee_snapshot'])
        Reservation.objects.create(group=self.group, resort=self.resort_a, course_type=self.template.course_type,
                                   course_template=self.template, number_of_people=1, course_fee=3000)
        receipt = {**settlement_summary(self.group, base_amount=24100), 'confirmed_at': timezone.now().isoformat()}
        payment = Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                                         DataJSON={'amount': 24100, 'settlement': receipt})
        url = self.url.replace('amendment-quote/', 'partial-cancellation-quote/')
        self.booking.fee_snapshot = None
        self.booking.save(update_fields=['fee_snapshot'])
        self.assertEqual(self.api.post(url, {'reservation_id': self.reservation.pk}, format='json').status_code, 409)
        self.booking.fee_snapshot = {'course': 10000, 'coach': 800}
        self.booking.save(update_fields=['fee_snapshot'])
        result = self.api.post(url, {'reservation_id': self.reservation.pk}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        quote = result.data['data']
        self.assertEqual(quote['max_refund_amount'], 21100)
        body = {'reservation_id': self.reservation.pk, 'refund_amount': 21100, 'quote_token': quote['quote_token'],
                'request_key': str(uuid4()), 'reason': 'QA 取消'}
        confirm = url.replace('quote/', 'confirm/')
        self.assertEqual(self.api.post(confirm, body, format='json').status_code, 201)
        self.assertEqual(self.api.post(confirm, body, format='json').status_code, 200)
        self.assertTrue(self.group.amendments.get().requires_confirmed_receipt)
        payment.refresh_from_db()
        self.assertEqual(payment.DataJSON['settlement'], receipt)
