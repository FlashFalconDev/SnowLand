"""Moving a course group to a resort of another campus: choices, authority, money and audit."""
from datetime import datetime, time, timedelta
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from API import tests_order_amendment_resorts as resorts
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachPayRule, CoachResort
from Coach.vehicle_models import VehicleTrip
from Coach.vehicle_payroll import JAPAN_TIME
from Coursekit.models import CoursePricing
from Resorts.models import PaymentAccount, Resorts
from booking.amendment_notifications import _content
from booking.lesson_campus import lesson_campus_id
from booking.models import Booking, MemberDetail, Payment, Reservation, SharedCourseClass
from booking.scheduler import ManualAssignmentReason, check_manual_assignment


class CrossCampusAmendmentTests(TestCase):
    preview = resorts.OrderAmendmentResortTests.preview
    confirm = resorts.OrderAmendmentResortTests.confirm
    assert_unchanged = resorts.OrderAmendmentResortTests.assert_unchanged
    competing_booking = resorts.OrderAmendmentResortTests.competing_booking
    staff = resorts.OrderAmendmentResortTests.staff

    def setUp(self):
        resorts.OrderAmendmentResortTests.setUp(self)
        self.remote = Resorts.objects.create(client=self.tenant, name='remote', display_name='QA 遠方雪場')
        self.campus_b.resorts.add(self.remote)
        self.template.resorts.add(self.remote)
        self.remote_pricing = CoursePricing.objects.create(
            resort=self.remote, base_price_off_peak=16000, peak_season_surcharge=0,
            additional_person_fee=2000, max_capacity=4,
        )
        self.remote_pricing.templates.add(self.template)
        self.account = PaymentAccount.objects.create(
            client=self.tenant, name='QA收款', bank_name='QA銀行', account_number='QA-SHARED',
            account_holder='QA戶名', is_default=True,
        )

    def coach(self, campus, *resort_list, name='QA 教練'):
        coach = Coach.objects.create(client=self.tenant, name=name, languages=['zh'], customer_selectable=True)
        coach.campuses.add(campus)
        CoachCourseLevel.objects.create(coach=coach, course_type=self.template.course_type, ability_levels=['no_exp'])
        for resort in resort_list:
            CoachResort.objects.create(coach=coach, resort=resort)
        return coach

    def draft(self, price_mode='recalculate', booking_campus='target', *, cross=None, **changes):
        choice = {'campus_id': self.campus_b.pk, 'price_mode': price_mode, 'booking_campus': booking_campus,
                  **(cross or {})}
        return resorts.OrderAmendmentResortTests.draft(self, **{'resort_id': self.remote.pk, 'cross_campus': choice, **changes})

    def manual(self, amount, booking_campus='target', reason='QA 手動理由'):
        return self.draft('manual', booking_campus, cross={'manual_amount': amount, 'manual_reason': reason})

    def save(self, draft, **fields):
        response = self.confirm(draft, self.preview(draft), resort_operations_reviewed=True, **fields)
        self.assertEqual(response.status_code, 201, response.data)
        self.group.refresh_from_db()
        self.reservation.refresh_from_db()
        return response.data['data']

    def paid(self):
        self.coach(self.campus_b, self.remote)
        return Payment.objects.create(reservation_group=self.group, status='paid')

    def rejected(self, draft, status=400, message='', api=None):
        response = (api or self.api).post(self.url, draft, format='json')
        self.assertEqual(response.status_code, status, response.data)
        self.assertIn(message, str(response.data))
        return response

    def options(self, api=None):
        response = (api or self.api).get(self.url_options)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['items'][0]

    def test_options_label_other_campus_and_keep_same_campus_list(self):
        coach = self.coach(self.campus_b, self.remote, name='QA 遠方教練')
        item = self.options()
        self.assertEqual([row['id'] for row in item['resort_options']], [self.target.pk])
        [remote] = item['cross_campus_options']
        self.assertEqual((remote['id'], remote['campus_id'], remote['campus_name']),
                         (self.remote.pk, self.campus_b.pk, 'B 校區'))
        self.assertEqual([row['id'] for row in remote['coaches']], [coach.pk])
        self.assertEqual(item['campus_name'], 'A 校區')
        # A resort without target pricing never appears.
        self.remote_pricing.is_active = False
        self.remote_pricing.save(update_fields=['is_active'])
        self.assertEqual(self.options()['cross_campus_options'], [])

    def test_requires_order_edit_scope_on_both_campuses(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        permissions = ['order_edit']
        source_only = self.staff('qa-source-only', permissions, campus=self.campus_a)
        both = self.staff('qa-both', permissions, campus=self.campus_a)
        both_user = User.objects.get(username='qa-both')
        both_user.tenant_staff_memberships.get().campuses.add(self.campus_b)
        target_only = self.staff('qa-target-only', permissions, campus=self.campus_b)
        self.assertEqual(self.options(source_only)['cross_campus_options'], [])
        self.assertEqual(len(self.options(both)['cross_campus_options']), 1)
        self.assertEqual(target_only.get(self.url_options).status_code, 404)
        draft = self.draft()
        self.rejected(draft, 403, '原校區與目標校區', api=source_only)
        quote = both.post(self.url, draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        body = {**draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA', 'confirmed': True, 'resort_operations_reviewed': True}
        # Someone else's preview cannot be confirmed either.
        self.assertEqual(source_only.post(self.url_confirm, body, format='json').status_code, 409)
        # Authority is rechecked at confirmation.
        both_user.tenant_staff_memberships.get().campuses.remove(self.campus_b)
        self.assertEqual(both.post(self.url_confirm, body, format='json').status_code, 403)
        self.assert_unchanged()

    def test_missing_or_incomplete_choices_are_rejected(self):
        plain = self.draft()
        del plain['changes'][0]['cross_campus']
        self.rejected(plain, message='價格方式及記帳方式')
        for key, message in (('price_mode', '請選擇價格方式'), ('booking_campus', '請選擇記帳方式'),
                             ('campus_id', '請選擇目標校區')):
            with self.subTest(key=key):
                draft = self.draft()
                del draft['changes'][0]['cross_campus'][key]
                self.rejected(draft, message=message)
        for cross in ({'manual_amount': 100}, {'manual_reason': 'QA'},
                      {'manual_amount': 100, 'manual_reason': '  '}, {'manual_amount': -1, 'manual_reason': 'QA'},
                      {'manual_amount': 1.5, 'manual_reason': 'QA'}, {'extra': 1}):
            with self.subTest(cross=cross):
                self.rejected(self.draft('manual', cross=cross))
        self.rejected(self.draft(cross={'manual_amount': 1, 'manual_reason': 'QA'}), message='只有手動輸入')
        self.rejected(self.draft(reprice_resort=True), message='價格方式')
        self.rejected(self.draft(negotiated_difference={'amount': 0, 'reason': 'QA'}))
        # Same-campus moves never take cross-campus choices.
        self.rejected(self.draft(resort_id=self.target.pk), message='不需要跨校區選項')
        self.assert_unchanged()

    def test_three_price_modes_set_receivable_and_difference(self):
        self.paid()
        original = self.reservation.payment_amount
        for draft, amount, mode in (
            (self.draft('recalculate'), 15500, 'standard'),
            (self.draft('original'), 9500, 'preserve'),
            (self.manual(12345), 12345, 'manual'),
        ):
            with self.subTest(mode=mode):
                quote = self.preview(draft)
                item = quote['items'][0]
                self.assertEqual((item['price_mode'], item['previous_amount'], item['new_amount']),
                                 (mode, original, amount))
                self.assertEqual(quote['difference_amount'], amount - original)
                self.assertEqual(quote['new_total'], amount)
                self.assertEqual(item['resort_change']['cross_campus']['price_mode'], draft['changes'][0]['cross_campus']['price_mode'])
        saved = self.save(self.manual(12345))
        self.assertEqual((saved['status'], saved['balance_amount']), ('topup_due', 2845))
        self.assertEqual((self.reservation.payment_amount, self.reservation.total_fee), (12345, 12845))
        # A later full save recalculates from the fee fields and must keep the agreed amount.
        self.reservation.save()
        self.assertEqual(self.reservation.payment_amount, 12345)
        self.assertEqual(sum(row.fee_snapshot['course'] for row in self.reservation.bookings.live()),
                         self.reservation.course_fee)

    def test_lower_price_creates_refund_and_unpaid_order_uses_new_total(self):
        self.paid()
        saved = self.save(self.manual(8000))
        self.assertEqual((saved['status'], saved['balance_amount']), ('refund_account_due', -1500))

    def test_unpaid_order_merges_into_new_payable(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        saved = self.save(self.draft())
        self.assertEqual((saved['status'], saved['balance_amount'], saved['new_total']),
                         ('included_in_order', 0, 15500))
        self.assertEqual(self.reservation.payment_amount, 15500)

    def test_manual_amount_cannot_drop_below_other_fees(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(addon_fee=2000)
        self.rejected(self.manual(1000), message='不可低於 1500')

    def test_booking_on_new_campus_moves_order_and_records_audit(self):
        self.paid()
        saved = self.save(self.manual(9500, reason='QA 稽核理由'))
        self.assertEqual((self.group.campus_id, self.reservation.resort_id), (self.campus_b.pk, self.remote.pk))
        row = self.group.amendments.get()
        [record] = row.before_snapshot['cross_campus']
        expected = {
            'source_campus_id': self.campus_a.pk, 'target_campus_id': self.campus_b.pk,
            'source_resort_id': self.resort_a.pk, 'target_resort_id': self.remote.pk,
            'price_mode': 'manual', 'manual_amount': 9500, 'manual_reason': 'QA 稽核理由',
            'booking_campus': 'target', 'actor_id': self.superuser.pk,
            'previous_amount': 9500, 'new_amount': 9500, 'reservation_id': self.reservation.pk,
        }
        self.assertEqual({key: record[key] for key in expected}, expected)
        self.assertTrue(record['recorded_at'])
        self.assertEqual(row.revision.snapshot['cross_campus'], [record])
        self.assertEqual(row.revision.snapshot['campus_id'], self.campus_b.pk)
        self.assertEqual(self.group.revisions.order_by('version').first().snapshot['campus_id'], self.campus_a.pk)
        move = saved['resort_changes'][0]
        self.assertEqual((move['new_name'], move['new_campus_name']), ('QA 遠方雪場', 'B 校區'))
        self.assertNotIn('QA 稽核理由', str(saved['resort_changes']))
        body = _content(row)[1]
        self.assertIn('B 校區', body)
        self.assertIn('QA 遠方雪場', body)
        self.assertNotIn('QA 稽核理由', body)

    def test_visibility_follows_the_booking_choice(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        source = self.staff('qa-view-source', ['order_view', 'order_edit'], campus=self.campus_a)
        target = self.staff('qa-view-target', ['order_view', 'order_edit'], campus=self.campus_b)
        detail = f'/api/admin/snowland/orders/{self.group.pk}/'
        self.save(self.draft(booking_campus='source'))
        self.assertEqual(self.group.campus_id, self.campus_a.pk)
        self.assertEqual((source.get(detail).status_code, target.get(detail).status_code), (200, 404))

    def test_booked_to_target_is_visible_only_there(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        source = self.staff('qa-view-source', ['order_view'], campus=self.campus_a)
        target = self.staff('qa-view-target', ['order_view'], campus=self.campus_b)
        detail = f'/api/admin/snowland/orders/{self.group.pk}/'
        self.save(self.draft())
        self.assertEqual((source.get(detail).status_code, target.get(detail).status_code), (404, 200))

    def test_retry_after_move_with_source_campus_filter_returns_the_saved_version(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        draft = self.draft()
        quote = self.preview(draft)
        key = str(uuid4())
        header = {'HTTP_X_CAMPUS_ID': str(self.campus_a.pk)}
        body = {**draft, 'quote_token': quote['quote_token'], 'request_key': key, 'reason': 'QA',
                'confirmed': True, 'resort_operations_reviewed': True}
        first = self.api.post(self.url_confirm, body, format='json', **header)
        self.assertEqual(first.status_code, 201, first.data)
        again = self.api.post(self.url_confirm, body, format='json', **header)
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(self.group.amendments.count(), 1)

    def test_booking_on_new_campus_waits_for_other_groups(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        other = self.competing_booking(self.resort_a).reservation
        Reservation.objects.filter(pk=other.pk).update(group=self.group)
        self.rejected(self.draft(), message='其他課程組仍在原校區，請改選留在原校區或一起移')
        self.preview(self.draft(booking_campus='source'))
        Reservation.objects.filter(pk=other.pk).update(status='cancelled')
        self.preview(self.draft())

    def test_staying_order_keeps_teaching_with_target_campus_coaches(self):
        remote_coach = self.coach(self.campus_b, self.remote, name='QA 遠方教練')
        Payment.objects.create(reservation_group=self.group, status='paid')
        self.save(self.draft('original', 'source'))
        self.assertEqual((self.group.campus_id, self.reservation.preferred_coach_id),
                         (self.campus_a.pk, remote_coach.pk))
        self.assertEqual(lesson_campus_id(self.group, self.remote.pk, self.reservation.pk), self.campus_b.pk)
        self.assertEqual(lesson_campus_id(self.group, self.resort_a.pk), self.campus_a.pk)
        booking = self.reservation.bookings.live().get()
        [check] = check_manual_assignment(
            self.reservation, [booking], [remote_coach], {},
            slots=[(booking.date, booking.start_time, booking.end_time)],
        )
        self.assertNotIn(ManualAssignmentReason.CAMPUS_MISMATCH, check.reason_codes)
        item = self.options()
        self.assertEqual([row['id'] for row in item['coaches']], [remote_coach.pk])
        # A later time change on the moved lesson keeps working.
        draft = resorts.OrderAmendmentResortTests.draft(self, resort_id=self.remote.pk)
        draft['changes'][0]['courses'][0].update(start_time='10:00', end_time='13:00')
        quote = self.preview(draft)
        self.assertFalse(quote['items'][0]['coach_availability']['blocked'])
        self.assertEqual(self.confirm(draft, quote).status_code, 201)

    def test_staying_order_lets_payroll_settle_the_target_campus_coach(self):
        coach = self.coach(self.campus_b, self.remote, name='QA 遠方教練')
        CoachPayRule.objects.create(coach=coach, discipline='snowboard', hourly_rate=1000)
        Payment.objects.create(reservation_group=self.group, status='paid')
        self.save(self.draft('original', 'source'))
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        response = self.api.get('/api/admin/snowland/coach-pay-rules/coaches/?include_referrals=1')
        self.assertEqual(response.status_code, 200, response.data)
        listed = response.data['data']['list']
        row = next(row for row in listed if row['id'] == coach.pk)
        self.assertEqual(row['lesson_campus_ids'], [self.campus_a.pk])
        response = self.api.post('/api/admin/snowland/payroll-statements/calculate/', {
            'coach': coach.pk, 'campus': self.campus_a.pk,
            'period_start': str(self.day), 'period_end': str(self.day),
        }, format='json')
        self.assertLess(response.status_code, 300, response.data)

    def test_designated_source_coach_cannot_follow(self):
        local = self.coach(self.campus_a, self.resort_a, self.remote, name='QA 原指定')
        remote_coach = self.coach(self.campus_b, self.remote, name='QA 遠方教練')
        Reservation.objects.filter(pk=self.reservation.pk).update(
            is_preferred_coach=True, preferred_coach=local, coach_fee=800, payment_amount=10300,
        )
        self.booking.fee_snapshot = {'course': 10000, 'coach': 800}
        self.booking.save(update_fields=['fee_snapshot'])
        self.rejected(self.draft(is_preferred_coach=True, preferred_coach_id=local.pk), message='不符合校區')
        quote = self.preview(self.draft('original'))
        move = quote['items'][0]['resort_change']
        self.assertEqual((move['dropped_designated_coach'], move['coach_id']), ('QA 原指定', remote_coach.pk))
        self.assertEqual(quote['items'][0]['new_amount'], 10300)

    def test_no_coach_or_capacity_rolls_back_everything(self):
        coach = self.coach(self.campus_b, self.remote)
        Payment.objects.create(reservation_group=self.group, status='paid')
        draft = self.draft()
        quote = self.preview(draft)
        leave = CoachLeaveRequest.objects.create(coach=coach, start_date=self.day, end_date=self.day, status='approved')
        failed = self.confirm(draft, quote, resort_operations_reviewed=True)
        self.assertEqual(failed.status_code, 409, failed.data)
        self.assert_unchanged()
        self.group.refresh_from_db()
        self.assertEqual(self.group.campus_id, self.campus_a.pk)
        leave.delete()
        quote = self.preview(draft)
        self.template.max_capacity = 1
        self.template.save(update_fields=['max_capacity'])
        self.competing_booking(self.remote)
        full = self.confirm(draft, quote, resort_operations_reviewed=True)
        self.assertEqual(full.status_code, 409, full.data)
        self.assert_unchanged()

    def test_currency_or_account_mismatch_is_rejected_without_conversion(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        PaymentAccount.objects.all().delete()
        self.rejected(self.draft(), 409, '沒有可用的 TWD 收款帳戶')
        PaymentAccount.objects.create(client=self.tenant, name='QA', bank_name='QA', account_number='QA-JP',
                                      account_holder='QA', currency='TWD', is_default=True)
        self.group.currency_snapshot = {'currency': 'JPY', 'rate': '4.00000000',
                                        'bank_info': {'bank_account_number': 'QA-OLD'}}
        self.group.save(update_fields=['currency_snapshot'])
        self.rejected(self.draft(), 409, '沒有可用的 JPY 收款帳戶')
        yen = PaymentAccount.objects.create(client=self.tenant, name='QA JPY', bank_name='QA',
                                            account_number='QA-NEW', account_holder='QA', currency='JPY')
        self.rejected(self.draft(), 409, '不會自動換幣')
        yen.account_number = 'QA-OLD'
        yen.save(update_fields=['account_number'])
        self.assertEqual(self.preview(self.draft())['settlement']['currency'], 'JPY')

    def test_issued_card_form_is_rejected(self):
        Payment.objects.create(reservation_group=self.group, status='unpaid')
        self.group.newebpay_form_issued = True
        self.group.save(update_fields=['newebpay_form_issued'])
        self.rejected(self.draft(), 409, '刷卡')

    def test_documents_require_resign_and_recheck_without_marking_insured(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        MemberDetail.objects.filter(pk=self.member.pk).update(
            insurance_data={'id_number': 'QA-LEGACY'}, waiver_signature='QA', insurance_processing_status='insured',
        )
        quote = self.preview(self.draft())
        item = quote['items'][0]
        self.assertTrue(item['course_documents_changed'])
        self.assertEqual((item['waiver_resign_count'], item['insurance_recheck_count']), (1, 1))
        self.save(self.draft())
        self.member.refresh_from_db()
        self.assertTrue(self.member.waiver_resign_required)
        self.assertEqual(self.member.insurance_processing_status, 'checking')
        detail = f'/api/admin/snowland/insurance-records/{self.member.pk}/'
        self.assertEqual(self.api.post(detail + 'complete/', {'field': 'insurance'}, format='json').status_code, 409)

    def test_vehicle_trips_of_both_campuses_are_listed_and_untouched(self):
        self.coach(self.campus_b, self.remote, name='QA 目標池教練')
        driver = self.coach(self.campus_a, self.resort_a, name='QA 原教練')
        trip = VehicleTrip.objects.create(
            campus=self.campus_a, driver=driver, resort=self.resort_a, purpose='lesson', status='approved',
            starts_at=datetime.combine(self.day, time(8), JAPAN_TIME),
            ends_at=datetime.combine(self.day, time(13), JAPAN_TIME),
        )
        quote = self.preview(self.draft())
        vehicle = quote['items'][0]['resort_change']['vehicle']
        self.assertTrue(vehicle['review_required'])
        self.assertEqual(self.confirm(self.draft(), quote).status_code, 400)
        self.assert_unchanged()
        self.assertEqual([row['id'] for row in vehicle['trips']], [trip.pk])
        self.assertEqual(self.confirm(self.draft(), quote, resort_operations_reviewed=True).status_code, 201)
        trip.refresh_from_db()
        self.assertEqual((trip.resort_id, trip.status), (self.resort_a.pk, 'approved'))

    def test_cancelled_started_and_shared_orders_stay_rejected(self):
        draft = self.draft()
        Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
        self.rejected(draft, 409)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='created')
        prior = Booking.objects.create(reservation=self.reservation, date=timezone.localdate() - timedelta(days=1),
                                       start_time=time(9), end_time=time(12))
        self.rejected(draft, 409)
        prior.delete()
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus_a, resort=self.resort_a, template=self.template,
            date=self.day, start_time=time(9), end_time=time(12), minimum_students=1, max_capacity=4,
            ability_level='no_exp',
        )
        Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
        self.rejected(draft, 409)

    def test_other_tenant_resort_is_rejected(self):
        self.rejected(self.draft(resort_id=self.other_resort.pk), message='同一公司')

    # ---- Round 1 review fixes -------------------------------------------------------------

    def test_moving_back_from_a_recorded_campus_still_needs_that_campus_authority(self):
        self.paid()
        self.save(self.draft('original', 'source'))
        source_only = self.staff('qa-back-source-only', ['order_edit'], campus=self.campus_a)
        back = resorts.OrderAmendmentResortTests.draft(self, resort_id=self.target.pk)
        self.rejected(back, 403, '在其他校區授課', api=source_only)
        self.coach(self.campus_a, self.target, name='QA 原校區教練')
        both = self.staff('qa-back-both', ['order_edit'], campus=self.campus_a)
        User.objects.get(username='qa-back-both').tenant_staff_memberships.get().campuses.add(self.campus_b)
        response = both.post(self.url, back, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        # Confirmation rechecks the authority too.
        body = {**back, 'quote_token': response.data['data']['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA', 'confirmed': True, 'resort_operations_reviewed': True}
        User.objects.get(username='qa-back-both').tenant_staff_memberships.get().campuses.remove(self.campus_b)
        self.assertEqual(both.post(self.url_confirm, body, format='json').status_code, 403)

    def test_staying_booking_uses_the_same_collection_account_in_preview_and_confirm(self):
        self.paid()
        PaymentAccount.objects.all().delete()
        mine = PaymentAccount.objects.create(
            client=self.tenant, name='QA A帳戶', bank_name='QA', account_number='QA-A', account_holder='QA')
        mine.campuses.add(self.campus_a)
        theirs = PaymentAccount.objects.create(
            client=self.tenant, name='QA B帳戶', bank_name='QA', account_number='QA-B', account_holder='QA')
        theirs.campuses.add(self.campus_b)
        theirs.resorts.add(self.remote)
        mine.is_active = False
        mine.save(update_fields=['is_active'])
        draft = self.draft('recalculate', 'source')
        # The order stays on A, which has no usable account: reject at preview.
        self.rejected(draft, 409, '收款帳戶')
        self.assert_unchanged()
        mine.is_active = True
        mine.save(update_fields=['is_active'])
        saved = self.save(draft)
        self.assertEqual((saved['status'], saved['balance_amount']), ('topup_due', 6000))

    def test_unpaid_unscheduled_move_does_not_count_coaches_of_other_campuses(self):
        self.coach(self.campus_a, self.remote, name='QA 只屬原校區的教練')
        self.assertFalse(Coach.objects.filter(campuses=self.campus_b, coachresort__resort=self.remote).exists())
        self.rejected(self.draft(), 409, '沒有可用教練')
        self.assert_unchanged()
        self.coach(self.campus_b, self.remote, name='QA 目標校區教練')
        self.assertEqual(self.save(self.draft())['status'], 'included_in_order')

    # ---- Round 2 review fixes -------------------------------------------------------------

    def second_reservation(self, campus):
        """Another course group of the same order, also moving to the shared resort."""
        booking = self.competing_booking(self.resort_a)
        second = booking.reservation
        second.group = self.group
        second.number_of_people = self.reservation.number_of_people
        second.save(update_fields=['group', 'number_of_people'])
        return second, booking

    def test_teaching_campus_is_stored_on_the_lesson_not_inferred(self):
        self.paid()
        self.save(self.draft('original', 'source'))
        self.assertEqual(self.reservation.lesson_campus_id, self.campus_b.pk)
        self.assertEqual(lesson_campus_id(self.group, self.remote.pk, self.reservation.pk), self.campus_b.pk)
        # Another campus opening the same resort later does not change who teaches it.
        self.campus_a.resorts.add(self.remote)
        self.assertEqual(lesson_campus_id(self.group, self.remote.pk, self.reservation.pk), self.campus_b.pk)
        source_only = self.staff('qa-reopened-source-only', ['order_edit'], campus=self.campus_a)
        self.rejected(resorts.OrderAmendmentResortTests.draft(self, resort_id=self.target.pk), 403, '在其他校區授課',
                      api=source_only)
        options = source_only.get(self.url_options)
        self.assertEqual(options.data['data']['items'][0]['resort_options'], [])

    def test_moving_back_to_the_original_campus_clears_the_teaching_campus(self):
        self.paid()
        self.save(self.draft('original', 'source'))
        self.coach(self.campus_a, self.target, name='QA 原校區教練')
        self.save(resorts.OrderAmendmentResortTests.draft(self, resort_id=self.target.pk))
        self.assertIsNone(self.reservation.lesson_campus_id)
        self.assertEqual(lesson_campus_id(self.group, self.target.pk, self.reservation.pk), self.campus_a.pk)

    def test_return_to_original_campus_counts_only_that_campuss_coaches(self):
        self.coach(self.campus_b, self.remote, name='QA 第一次換場')
        self.save(self.draft('original', 'source'))
        Coach.objects.filter(coachresort__resort=self.target).delete()
        self.coach(self.campus_b, self.target, name='QA 只屬 B 校區')
        back = resorts.OrderAmendmentResortTests.draft(self, resort_id=self.target.pk)
        self.rejected(back, 409, '沒有可用教練')
        self.assertEqual(Reservation.objects.get(pk=self.reservation.pk).resort_id, self.remote.pk)
        self.coach(self.campus_a, self.target, name='QA 原校區教練')
        self.assertEqual(self.save(back)['status'], 'included_in_order')

    def other_campus(self, name='C 校區', *resort_list):
        from Resorts.models import Campus
        campus = Campus.objects.create(client=self.tenant, name=name)
        for resort in resort_list or (self.remote,):
            campus.resorts.add(resort)
        return campus

    def second_draft(self, second, booking, campus, resort=None):
        from copy import deepcopy
        draft = self.draft('original', 'source')
        change = deepcopy(draft['changes'][0])
        change['reservation_id'] = second.pk
        change['courses'][0]['booking_id'] = booking.pk
        change['resort_id'] = (resort or self.remote).pk
        change['cross_campus']['campus_id'] = campus.pk
        return draft, change

    def unpaid_first_move(self):
        Payment.objects.create(reservation_group=self.group, status='paid')
        self.save(self.draft('original', 'source'))

    def second_alone(self, campus, resort=None):
        second, booking = self.second_reservation(campus)
        draft, change = self.second_draft(second, booking, campus, resort)
        return {**draft, 'changes': [change]}

    def test_overlapping_groups_cannot_cross_campus_in_one_amendment(self):
        campus_c = self.other_campus()
        self.coach(self.campus_b, self.remote, name='QA B 教練')
        self.coach(campus_c, self.remote, name='QA C 教練')
        second, booking = self.second_reservation(campus_c)
        self.group.campus.resorts.add(self.resort_a)
        draft, change = self.second_draft(second, booking, campus_c)
        draft['changes'].append(change)
        self.rejected(draft, 400, '請一組一組改')
        # Each group alone is fine.
        self.assertEqual(self.api.post(self.url, self.draft('original', 'source'), format='json').status_code, 200)
        self.assertEqual(self.api.post(self.url, {**draft, 'changes': [change]}, format='json').status_code, 200)

    def test_second_group_cannot_reuse_the_coach_the_first_group_took(self):
        campus_c = self.other_campus()
        shared = self.coach(self.campus_b, self.remote, name='QA 共用教練')
        shared.campuses.add(campus_c)
        self.unpaid_first_move()
        self.group.campus.resorts.add(self.resort_a)
        self.rejected(self.second_alone(campus_c), 409)

    def test_a_support_coach_does_not_make_room_for_the_second_group(self):
        campus_c = self.other_campus()
        shared = self.coach(self.campus_b, self.remote, name='QA 共用教練')
        shared.campuses.add(campus_c)
        support = self.coach(campus_c, self.remote, name='QA 支援教練')
        Coach.objects.filter(pk=support.pk).update(is_support_coach=True)
        self.unpaid_first_move()
        self.group.campus.resorts.add(self.resort_a)
        self.rejected(self.second_alone(campus_c), 409)

    def test_second_group_at_another_resort_cannot_reuse_the_same_coach(self):
        remote2 = Resorts.objects.create(client=self.tenant, name='remote2', display_name='QA 遠方雪場二')
        self.template.resorts.add(remote2)
        pricing = CoursePricing.objects.create(
            resort=remote2, base_price_off_peak=16000, peak_season_surcharge=0, additional_person_fee=2000, max_capacity=4)
        pricing.templates.add(self.template)
        campus_c = self.other_campus('C 校區', remote2)
        shared = self.coach(self.campus_b, self.remote, remote2, name='QA 共用教練')
        shared.campuses.add(campus_c)
        self.unpaid_first_move()
        self.group.campus.resorts.add(self.resort_a)
        self.rejected(self.second_alone(campus_c, remote2), 409)

    def test_second_group_is_not_blocked_when_another_qualified_coach_is_free(self):
        campus_c = self.other_campus()
        shared = self.coach(self.campus_b, self.remote, name='QA 共用教練')
        shared.campuses.add(campus_c)
        self.unpaid_first_move()
        self.coach(campus_c, self.remote, name='QA C 另一位教練')
        self.group.campus.resorts.add(self.resort_a)
        response = self.api.post(self.url, self.second_alone(campus_c), format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_second_group_without_its_own_campus_coach_is_still_rejected(self):
        campus_c = self.other_campus()
        self.coach(self.campus_b, self.remote, name='QA B 教練')
        self.unpaid_first_move()
        self.group.campus.resorts.add(self.resort_a)
        self.rejected(self.second_alone(campus_c), 409)

    def collection_accounts(self, *, resort_a_holder=''):
        PaymentAccount.objects.all().delete()
        general = PaymentAccount.objects.create(
            client=self.tenant, name='QA 通用', bank_name='QA', account_number='QA-GENERAL', account_holder='QA')
        general.campuses.add(self.campus_a)
        mine = PaymentAccount.objects.create(
            client=self.tenant, name='QA A 雪場', bank_name='QA', account_number='QA-A', account_holder=resort_a_holder,
            is_default=True)
        mine.campuses.add(self.campus_a)
        mine.resorts.add(self.resort_a)
        remote = PaymentAccount.objects.create(
            client=self.tenant, name='QA 遠方雪場', bank_name='QA', account_number='QA-REMOTE', account_holder='QA')
        remote.campuses.add(self.campus_a)
        remote.resorts.add(self.remote)
        return mine, remote

    def test_multi_group_preview_and_confirm_pick_the_same_account(self):
        self.paid()
        self.collection_accounts()
        second = self.competing_booking(self.resort_a).reservation
        second.group = self.group
        second.save(update_fields=['group'])
        draft = self.draft('recalculate', 'source')
        # Only one group moves. The other still sits at A's resort, whose account lacks a holder.
        quote = self.api.post(self.url, draft, format='json')
        self.assertEqual(quote.status_code, 400, 'preview must reject what confirmation would reject')
        self.assertIn('戶名', str(quote.data))
        self.assert_unchanged()

    def test_topup_account_follows_the_billing_resort_not_the_new_resort(self):
        from booking.operations import resolve_payment_account
        self.paid()
        mine, remote = self.collection_accounts(resort_a_holder='QA')
        saved = self.save(self.draft('recalculate', 'source'))
        self.assertEqual((saved['status'], saved['balance_amount']), ('topup_due', 6000))
        self.assertEqual(saved['bank_snapshot']['account_number'], 'QA-A')
        self.reservation.refresh_from_db()
        self.assertEqual((self.reservation.billing_resort_id, self.reservation.billing_resort_fixed),
                         (self.resort_a.pk, True))
        self.assertEqual(resolve_payment_account(self.group), mine)
        self.assertNotEqual(resolve_payment_account(self.group), remote)

    def test_booking_on_the_new_campus_bills_the_new_resort(self):
        self.paid()
        self.save(self.draft('recalculate', 'target'))
        self.assertEqual(self.reservation.billing_resort_id, self.remote.pk)
        self.assertEqual(self.reservation.billing_resort_key, self.remote.pk)

    def test_manual_cross_campus_price_needs_the_negotiation_permissions(self):
        self.paid()
        draft = self.manual(9500)
        editor = self.staff('qa-manual-editor', ['order_edit'])
        principal = self.staff('qa-manual-principal', ['order_edit', 'order_payments'], role='campus_principal')
        authorized = self.staff('qa-manual-dual', ['order_edit', 'order_payments'])
        self.rejected(draft, 403, '對帳與差額', api=editor)
        self.rejected(draft, 403, api=principal)
        quote = authorized.post(self.url, draft, format='json')
        self.assertEqual(quote.status_code, 200, quote.data)
        body = {**draft, 'quote_token': quote.data['data']['quote_token'], 'request_key': str(uuid4()),
                'reason': 'QA', 'confirmed': True, 'resort_operations_reviewed': True}
        self.assertEqual(editor.post(self.url_confirm, body, format='json').status_code, 403)
        self.assert_unchanged()
        # Recalculated and original prices stay with order_edit alone.
        self.assertEqual(editor.post(self.url, self.draft('recalculate'), format='json').status_code, 200)
        self.assertEqual(editor.post(self.url, self.draft('original'), format='json').status_code, 200)

    def test_changing_resort_again_on_the_new_campus_moves_the_billing_resort_along(self):
        self.paid()
        # An earlier correction pinned the original resort; booking to the new campus must release it.
        Reservation.objects.filter(pk=self.reservation.pk).update(billing_resort=self.resort_a, billing_resort_fixed=True)
        self.save(self.draft('original', 'target'))
        other = Resorts.objects.create(client=self.tenant, name='remote2', display_name='QA 遠方雪場二')
        self.campus_b.resorts.add(other)
        self.template.resorts.add(other)
        pricing = CoursePricing.objects.create(resort=other, base_price_off_peak=16000, peak_season_surcharge=0,
                                               additional_person_fee=2000, max_capacity=4)
        pricing.templates.add(self.template)
        self.coach(self.campus_b, other, name='QA 遠方教練二')
        self.save(resorts.OrderAmendmentResortTests.draft(self, resort_id=other.pk))
        self.assertEqual(self.reservation.resort_id, other.pk)
        self.assertEqual(self.reservation.billing_resort_key, other.pk)

    def test_old_app_version_can_insert_without_the_new_columns(self):
        from django.db import connection
        if connection.vendor != 'mysql':
            self.skipTest('column defaults are checked on MySQL')
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COLUMN_NAME, COLUMN_DEFAULT, IS_NULLABLE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'booking_reservation' "
                "AND COLUMN_NAME IN ('billing_resort_id', 'billing_resort_fixed', 'lesson_campus_id')")
            rows = {name: (default, nullable) for name, default, nullable in cursor.fetchall()}
        self.assertEqual(rows['billing_resort_id'][1], 'YES')
        self.assertEqual(rows['lesson_campus_id'][1], 'YES')
        self.assertEqual(str(rows['billing_resort_fixed'][0]), '0')


class CrossCampusBillingResortTests(TestCase):
    """Attribution is Reservation.billing_resort(_fixed), the field PR #237 introduces with the same meaning."""

    @staticmethod
    def move(choice):
        return {'previous_id': 1, 'new_id': 2, 'cross_campus': {'booking_campus': choice}}

    def row(self, **fields):
        from types import SimpleNamespace
        return SimpleNamespace(billing_resort_id=None, billing_resort_fixed=False, **fields)

    def test_source_pins_the_original_resort_and_target_records_the_new_one(self):
        from API.order_amendment_campus import apply_billing_resort
        pinned = self.row()
        apply_billing_resort(pinned, self.move('source'))
        self.assertEqual((pinned.billing_resort_id, pinned.billing_resort_fixed), (1, True))
        followed = self.row()
        apply_billing_resort(followed, self.move('target'))
        self.assertEqual((followed.billing_resort_id, followed.billing_resort_fixed), (2, False))

    def test_an_earlier_correction_is_kept_for_source_and_moved_for_target(self):
        from API.order_amendment_campus import apply_billing_resort
        earlier = self.row()
        earlier.billing_resort_id, earlier.billing_resort_fixed = 9, True
        apply_billing_resort(earlier, self.move('source'))
        self.assertEqual(earlier.billing_resort_id, 9)
        apply_billing_resort(earlier, self.move('target'))
        self.assertEqual((earlier.billing_resort_id, earlier.billing_resort_fixed), (2, False))

    def test_same_campus_moves_change_nothing(self):
        from API.order_amendment_campus import apply_billing_resort
        plain = self.row()
        apply_billing_resort(plain, {'previous_id': 1, 'new_id': 2})
        self.assertEqual((plain.billing_resort_id, plain.billing_resort_fixed), (None, False))
