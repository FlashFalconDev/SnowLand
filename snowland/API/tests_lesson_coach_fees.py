from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.admin.models import LogEntry
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from API import tests_order_amendments as amendment, tests_order_amendment_confirm as confirmation
from API.tests_staff_booking_link_edit import StaffLinkFixture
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
        breakdown = quote['breakdown']
        self.assertEqual(breakdown['currency'], 'JPY')
        self.assertFalse(breakdown['coach_fee_unrecorded'])
        rows = {row['key']: (row['previous'], row['new'], row['difference']) for row in breakdown['rows']}
        self.assertEqual(rows['coach'], (7200, 3600, -3600))
        self.assertEqual(rows['course'], (90000, 90000, 0))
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

    def test_staff_booking_requotes_after_a_rate_change(self):
        item = self.cart()
        item['courses'][1]['coachFeeOverride'] = {'mode': 'waive', 'reason': 'QA 第二堂免收'}
        draft = {'campus': self.campus_a.pk, 'title': 'QA 代客',
                 'expires_at': (timezone.now() + timedelta(days=1)).isoformat(), 'cart_snapshot': [item]}
        staff_url = '/api/admin/snowland/staff-booking-links/'
        preview = self.api.post(staff_url + 'preview-new/', draft, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['total'], 20800)
        draft['expected_quote'] = {key: preview.data[key] for key in ('subtotal', 'total')}
        created = self.api.post(staff_url, draft, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        link = StaffBookingLink.objects.get(pk=created.data['id'])
        original_snapshot = link.cart_snapshot
        original_version = link.snapshot_version
        public_url = f'/booking/snowland/api/staff-booking-link/{link.token}/'
        public = self.api.get(public_url).data
        self.assertEqual([row['coachFee'] for row in public['cart_snapshot'][0]['courses']], [800, 0])
        selection = {'staff_link': str(link.token), 'staff_link_version': original_version,
                     'cart': public['cart_snapshot']}
        preview_url = '/booking/snowland/api/discount-preview/'
        initial_quote = self.api.post(preview_url, selection, format='json')
        self.assertEqual(initial_quote.status_code, 200, initial_quote.data)
        self.assertEqual(initial_quote.data['total'], 20800)

        ResortFee.objects.filter(resort=self.resort_a, fee_type='coach_general').update(price=1100)
        latest = self.api.post(preview_url, selection, format='json')
        self.assertEqual(latest.status_code, 200, latest.data)
        self.assertEqual(latest.data['total'] - initial_quote.data['total'], 300)
        contact = {'name': 'QA', 'email': 'guest@example.test', 'phone': '0900000000',
                   'messengerType': 'LINE', 'messengerId': 'qa-only'}
        checkout_url = '/booking/snowland/api/create-reservation/'
        order_count, payment_count = ReservationGroup.objects.count(), Payment.objects.count()
        consent = checkout_policy_acknowledgement()
        stale = self.api.post(checkout_url, {**selection, **consent, 'contact': contact}, format='json')
        self.assertEqual(stale.status_code, 400, stale.data)
        self.assertIn('價格不一致', stale.data['msg'])
        self.assertEqual((ReservationGroup.objects.count(), Payment.objects.count()), (order_count, payment_count))
        link.refresh_from_db()
        self.assertIsNone(link.used_at)
        self.assertEqual((link.snapshot_version, link.quoted_total, link.cart_snapshot),
                         (original_version, 20800, original_snapshot))

        edit_url = f'{staff_url}{link.pk}/'
        edit = {'cart_snapshot': [item], 'snapshot_version': original_version}
        requote = self.api.post(edit_url + 'preview/', edit, format='json')
        self.assertEqual(requote.status_code, 200, requote.data)
        self.assertEqual((requote.data['previous_total'], requote.data['total']), (20800, 21100))
        edit['expected_quote'] = {key: requote.data[key] for key in ('subtotal', 'total')}
        updated = self.api.patch(edit_url, edit, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        refreshed = self.api.get(public_url).data
        self.assertEqual(refreshed['snapshot_version'], original_version + 1)
        accepted = self.api.post(checkout_url, {
            **consent, 'contact': contact, 'staff_link': str(link.token),
            'staff_link_version': refreshed['snapshot_version'], 'cart': refreshed['cart_snapshot'],
        }, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        group = ReservationGroup.objects.get(pk=accepted.data['reservation_group_ids'][0])
        reservation = group.reservations.get()
        self.assertEqual(reservation.payment_amount, 21100)
        fees = list(reservation.bookings.order_by('date').values_list('fee_snapshot', flat=True))
        self.assertEqual([fee['coach'] for fee in fees], [1100, 0])
        self.assertEqual(fees[1][SNAPSHOT_KEY]['source'], 'staff_link')
        self.assertFalse(group.payments.filter(status='paid').exists())
        link.refresh_from_db()
        self.assertIsNotNone(link.used_at)

    def test_policy_pause_blocks_staff_snapshots_until_reissued_or_retired(self):
        from booking.staff_link_snapshot import has_lesson_fee_snapshot

        url = '/api/admin/snowland/staff-booking-links/'
        links = []
        for offset, mode in ((0, None), (7, 'waive'), (14, None)):
            if offset == 14:
                self.setting.settings = {}
                self.setting.save(update_fields=['settings'])
            item = self.cart()
            for course in item['courses']:
                course['date'] = str(timezone.datetime.fromisoformat(course['date']).date() + timedelta(days=offset))
            if mode:
                item['courses'][1]['coachFeeOverride'] = {'mode': mode, 'reason': 'QA'}
            body = {'campus': self.campus_a.pk, 'title': 'QA',
                    'expires_at': (timezone.now() + timedelta(days=1)).isoformat(), 'cart_snapshot': [item]}
            preview = self.api.post(url + 'preview-new/', body, format='json')
            self.assertEqual(preview.status_code, 200, preview.data)
            body['expected_quote'] = {key: preview.data[key] for key in ('subtotal', 'total')}
            response = self.api.post(url, body, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            row = StaffBookingLink.objects.get(pk=response.data['id'])
            self.assertEqual(response.data['has_lesson_fee_snapshot'], offset != 14)
            links.append(row)

        control = links[-1]
        self.assertFalse(has_lesson_fee_snapshot(control.cart_snapshot))
        self.assertEqual(self.api.get(f'/booking/snowland/api/staff-booking-link/{control.token}/').status_code, 200)
        for row in links[:-1]:
            with self.subTest(row=row.pk):
                old = (row.cart_snapshot, row.snapshot_version, row.quoted_total)
                public = f'/booking/snowland/api/staff-booking-link/{row.token}/'
                edit = f'{url}{row.pk}/'
                self.assertEqual(self.api.get(public).status_code, 404)
                self.assertEqual(self.api.patch(
                    edit, {'is_active': False}, format='json', HTTP_X_CAMPUS_ID=str(self.campus_b.pk),
                ).status_code, 404)
                self.assertEqual(self.api.patch(
                    f'/api/admin/other/staff-booking-links/{row.pk}/', {'is_active': False}, format='json',
                ).status_code, 404)
                result = self.api.patch(edit, {'is_active': False}, format='json')
                self.assertEqual(result.status_code, 200, result.data)
                row.refresh_from_db()
                self.assertFalse(row.is_active)
                self.assertEqual((row.cart_snapshot, row.snapshot_version, row.quoted_total), old)
                self.assertTrue(LogEntry.objects.filter(object_id=str(row.pk), change_message='停用代客訂課連結').exists())

        self.setting.settings = {POLICY_KEY: {'enabled': True}}
        self.setting.save(update_fields=['settings'])
        for row in links[:-1]:
            self.assertEqual(self.api.get(f'/booking/snowland/api/staff-booking-link/{row.token}/').status_code, 404)

    def test_refund_quote_uses_order_fee_history_across_reservations_after_pause(self):
        draft = self.confirmed_draft()
        first_quote = self.api.post(self.url, draft, format='json')
        self.assertEqual(first_quote.status_code, 200, first_quote.data)
        created = self.api.post(self.url.replace('amendment-quote/', 'amendment-confirm/'), {
            **draft, 'quote_token': first_quote.data['data']['quote_token'], 'request_key': str(uuid4()),
            'reason': 'QA quoted waiver', 'confirmed': True,
        }, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        payment = Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                                         DataJSON={'amount': 30300})
        sibling = Reservation.objects.create(
            group=self.group, resort=self.resort_a, course_type=self.template.course_type,
            course_template=self.template, number_of_people=1, course_fee=10000,
        )
        booking = Booking.objects.create(
            reservation=sibling, course_template=self.template, date=self.day + timedelta(days=5),
            start_time=self.booking.start_time, end_time=self.booking.end_time,
            fee_snapshot={'course': 10000, 'coach': 0},
        )
        self.setting.settings = {}
        self.setting.save(update_fields=['settings'])
        existing_versions = self.group.revisions.count()
        later = amendment.OrderAmendmentQuoteTests.draft(
            self, reservation_id=sibling.pk, number_of_people=1, equipment=sibling.equipment, discount_amount=2000,
            courses=[{'booking_id': booking.pk, 'template_id': self.template.pk, 'date': str(booking.date),
                      'start_time': '09:00', 'end_time': '12:00'}],
        )
        blocked = self.api.post(self.url, later, format='json')
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertIn('待退款不可超過', str(blocked.data))
        self.assertEqual(self.group.revisions.count(), existing_versions)
        self.assertEqual(Payment.objects.get(pk=payment.pk).DataJSON, {'amount': 30300})
        payment.DataJSON['settlement'] = {
            **settlement_summary(self.group, base_amount=30300), 'confirmed_at': timezone.now().isoformat(),
        }
        payment.save(update_fields=['DataJSON'])
        accepted = self.api.post(self.url, later, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)

    def test_checkout_snapshot_still_caps_refunds_after_legacy_repricing(self):
        from booking.lesson_coach_fees import fee_decision, order_has_lesson_fee_history
        from booking.operations import record_order_revision

        draft = self.confirmed_draft()
        draft['changes'][0]['courses'][1].pop('coach_fee_override')
        self.group.currency_snapshot = {'currency': 'JPY', 'rate': '4.5'}
        self.group.save(update_fields=['currency_snapshot'])
        self.reservation.coach_fee = 800
        self.reservation.save()
        self.second.fee_snapshot = {
            'course': 10000, 'coach': 0, 'coach_fee_known': True,
            SNAPSHOT_KEY: fee_decision('waive', source='staff_link', actor_id=self.superuser.pk, reason='QA'),
        }
        self.second.save(update_fields=['fee_snapshot'])
        original = record_order_revision(self.group, change_type='create')

        # Model the stored result of an earlier C2 repricing, which does not retain the lesson decision.
        self.second.fee_snapshot = {'course': 10000, 'coach': 800}
        self.second.save(update_fields=['fee_snapshot'])
        self.reservation.coach_fee = 1600
        self.reservation.discount_amount = 1300
        self.reservation.save()
        record_order_revision(self.group)
        self.assertFalse(self.group.amendments.exists())
        self.assertTrue(order_has_lesson_fee_history(self.group))
        self.assertEqual(self.group.revisions.get(pk=original.pk).snapshot, original.snapshot)
        self.setting.settings = {}
        self.setting.save(update_fields=['settings'])

        payment = Payment.objects.create(reservation_group=self.group, user=self.manager, status='paid',
                                         DataJSON={'amount': 20300})
        draft['changes'][0]['discount_amount'] = 2300
        before_versions = list(self.group.revisions.values_list('pk', 'snapshot'))
        before_payments = list(self.group.payments.values_list('pk', 'DataJSON'))
        blocked = self.api.post(self.url, draft, format='json')
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertIn('待退款不可超過', str(blocked.data))
        self.assertEqual(list(self.group.revisions.values_list('pk', 'snapshot')), before_versions)
        self.assertEqual(list(self.group.payments.values_list('pk', 'DataJSON')), before_payments)
        self.assertFalse(self.group.amendments.exists())

        receipt = {**settlement_summary(self.group, base_amount=20300), 'confirmed_at': timezone.now().isoformat()}
        payment.DataJSON['settlement'] = receipt
        payment.save(update_fields=['DataJSON'])
        allowed = self.api.post(self.url, draft, format='json')
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual(allowed.data['data']['settlement']['balance_amount'], -4500)
        self.assertEqual(list(self.group.revisions.values_list('pk', 'snapshot')), before_versions)

    def test_history_ignores_missing_product_fields_and_other_orders(self):
        from copy import deepcopy

        from booking.lesson_coach_fees import fee_decision, order_has_lesson_fee_history
        from booking.models import OrderRevision

        complete_fee = {'course': 10000, 'coach': 0, 'coach_fee_known': True,
                        SNAPSHOT_KEY: fee_decision('waive', source='template')}

        def snapshot(group, fee):
            return {'order_number': group.order_number, 'reservations': [
                {'id': self.reservation.pk, 'bookings': [{'id': self.booking.pk, 'fee_snapshot': fee}]},
            ]}

        sibling = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a)
        outsider = ReservationGroup.objects.create(client=self.other_tenant)
        for group in (sibling, outsider):
            OrderRevision.objects.create(group=group, version=1, snapshot=snapshot(group, complete_fee))
        self.assertFalse(order_has_lesson_fee_history(self.group))

        incomplete = [
            None, {'reservations': [{'bookings': []}]},
            snapshot(sibling, complete_fee),
            snapshot(self.group, None),
            snapshot(self.group, {**complete_fee, SNAPSHOT_KEY: None}),
            snapshot(self.group, {**complete_fee, 'coach_fee_known': False}),
            snapshot(self.group, {**complete_fee, 'coach': None}),
            snapshot(self.group, {**complete_fee, SNAPSHOT_KEY: {'mode': 'waive', 'source': 'template'}}),
        ]
        unrelated = deepcopy(snapshot(self.group, complete_fee))
        unrelated['reservations'][0]['other_bookings'] = unrelated['reservations'][0].pop('bookings')
        incomplete.append(unrelated)
        for version, row in enumerate(incomplete, 1):
            OrderRevision.objects.create(group=self.group, version=version, snapshot={} if row is None else row)
        with self.assertNumQueries(3):
            self.assertFalse(order_has_lesson_fee_history(self.group))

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


class StaffBookingLinkFeePreviewTests(StaffLinkFixture, TransactionTestCase):
    def test_new_preview_prices_an_approved_waiver_without_a_transaction(self):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA booking'})
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={POLICY_KEY: {'enabled': True}})
        ResortFee.objects.create(resort=self.resort, fee_type='coach_general', price=800)
        coach = self.default_pool[0]
        coach.campuses.add(self.campus)
        admin = get_user_model().objects.create_superuser('preview-admin')
        group = {**self.cart[0], 'coach': coach.pk}
        url = '/api/admin/snowland/staff-booking-links/preview-new/'
        body = {
            'campus': self.campus.pk,
            'title': 'QA',
            'expires_at': (timezone.now() + timedelta(days=1)).isoformat(),
        }

        self.assertFalse(connection.in_atomic_block)
        with patch.object(connection.features, 'has_select_for_update', True):
            regular = self.api_for(admin).post(url, {**body, 'cart_snapshot': [group]}, format='json')
            self.assertEqual(regular.status_code, 200, regular.data)
            self.assertEqual(regular.data['groups'][0]['new']['coach_fee'], 800)
            lesson = {**group['courses'][0], 'coachFeeOverride': {'mode': 'waive', 'reason': 'QA'}}
            waived = self.api_for(admin).post(
                url, {**body, 'cart_snapshot': [{**group, 'courses': [lesson]}]}, format='json',
            )

        self.assertEqual(waived.status_code, 200, waived.data)
        self.assertEqual(waived.data['groups'][0]['new']['coach_fee'], 0)
        self.assertEqual(StaffBookingLink.objects.count(), 1)
        if connection.vendor == 'mysql':
            print(f'{self.id()} passed with mysql')
