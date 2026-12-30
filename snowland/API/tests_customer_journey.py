from django.conf import settings
"""One real-cookie journey across member, school, coach and participant APIs.

No forced authentication, scheduler/payment mocks or external delivery. Only the
clock advances after booking, so completion is exercised without backdating rows.
"""
from booking.tests_policy_support import checkout_policy_acknowledgement
from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from Coach.models import CoachPayRule
from Resorts.models import PaymentAccount
from booking.models import CourseEvaluation, Reservation, ReservationGroup
from booking import tests_participants as fixtures


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class CustomerJourneyTests(TestCase):
    center = '/booking/snowland/api/member-center/'
    password = 'QA-journey-password!'

    def setUp(self):
        fixtures.MemberEnrollmentTests.setUp(self)
        self.owner.set_password(self.password)
        self.owner.save(update_fields=['password'])
        self.hq_user = User.objects.create_superuser('journey-hq', 'journey-hq@example.test', self.password)
        self.coach_user = User.objects.create_user('journey-coach', 'journey-coach@example.test', self.password)
        self.coach_user.userprofile.is_coach = True
        self.coach_user.userprofile.save(update_fields=['is_coach'])
        self.coach.user = self.coach_user
        self.coach.availability_status = 'passive'
        self.coach.save(update_fields=['user', 'availability_status'])
        self.participant = User.objects.create_user('journey-participant', 'journey-participant@example.test', self.password)
        bank = PaymentAccount.objects.create(client=self.tenant, name='QA only', bank_name='QA bank',
            bank_branch='QA branch', account_number='QA-NO-REAL-ACCOUNT', account_holder='QA only')
        bank.campuses.add(self.campus)
        self.day = timezone.localdate() + timedelta(days=2)
        self.api = self.login(self.owner)
        self.hq = self.login(self.hq_user)
        self.coach_api = self.login(self.coach_user)

    def login(self, user):
        api = APIClient(enforce_csrf_checks=True)
        response = api.post('/booking/snowland/api/member-auth/',
            {'action': 'login', 'email': user.email, 'password': self.password}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(settings.SESSION_COOKIE_NAME, api.cookies)
        self.assertIn('csrftoken', api.cookies)
        api.credentials(HTTP_X_CSRFTOKEN=api.cookies['csrftoken'].value)
        return api

    def create_order(self, overrides=None, endpoint='create-reservation', expected_status=200):
        response = self.api.post(f'/booking/snowland/api/{endpoint}/', {
            **checkout_policy_acknowledgement(),
            'contact': {'name': 'QA訂課人', 'email': self.owner.email, 'phone': '0900000000',
                'messengerType': 'line', 'messengerId': 'qa-only', 'referralSource': '其他'},
            'cart': [{'coach': 'any', 'peopleCount': 2, 'abilityLevel': 'no_exp',
                'abilityLevelCounts': {'no_exp': 2}, 'equipment': False, 'equipmentOption': 'own_equipment',
                'language': 'zh', 'resort': self.resort.name, 'campusId': self.campus.pk, 'courseCategory': '單板',
                'courses': [{'date': self.day.isoformat(), 'courseTypeId': self.template.course_type_id,
                    'courseTemplateId': self.template.pk, 'courseTemplateName': self.template.name,
                    'timeSlotStart': '09:00', 'timeSlotEnd': '13:00'}]}],
            **(overrides or {}),
        }, format='json')
        self.assertEqual(response.status_code, expected_status, response.data)
        if expected_status != 200:
            return response
        return Reservation.objects.get(group_id=response.data['reservation_group_ids'][0])

    def test_configured_discount_code_applies_at_checkout(self):
        result = self.hq.post('/api/admin/snowland/discount-codes/', {
            'code': ' qa-season ', 'name': 'QA seasonal offer', 'discount_type': 'percent',
            'discount_value': 10, 'apply_scope': 'ski',
        }, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        order = self.create_order({'discount_code': 'qa-season'})
        self.assertEqual((order.discount_code, order.discount_amount, order.payment_amount), ('QA-SEASON', 1000, 9000))

    def test_both_booking_paths_reject_missing_partial_and_stale_policy_without_writes(self):
        proof = checkout_policy_acknowledgement()['policy_acceptance']
        for endpoint in ('create-reservation', 'super-schedule'):
            for invalid in (None, {**proof, 'privacy': False}, {**proof, 'terms_version': 'old'}):
                self.create_order({'policy_acceptance': invalid, 'checkout_consent_channel': 'legacy_chat'}, endpoint=endpoint, expected_status=400)
                self.assertFalse(ReservationGroup.objects.exists())
                self.assertFalse(Reservation.objects.exists())

    def test_publishing_new_policy_does_not_rewrite_existing_order_receipt(self):
        from Client.models import SiteContent
        reservation = self.create_order()
        group = reservation.group
        receipt = group.booking_contact['policy_acceptance']
        SiteContent.objects.create(client=group.client,content_type='page',location_key='policy.privacy-policy',
            title='QA新版隱私政策',body='QA新的無法律效力正文',status='active')
        group.refresh_from_db()
        self.assertEqual(group.booking_contact['policy_acceptance'], receipt)
        self.assertEqual(ReservationGroup.objects.count(), 1)
        self.assertNotEqual(checkout_policy_acknowledgement()['policy_acceptance']['privacy_version'], receipt['privacy']['version'])

    def test_jpy_checkout_locks_rate_and_bank_before_coach_acceptance(self):
        from Resorts.models import PaymentCurrencySettings
        config = PaymentCurrencySettings.objects.create(client=self.tenant, jpy_enabled=True, jpy_per_twd='4.5')
        bank = PaymentAccount.objects.create(client=self.tenant, name='QA日幣', currency='JPY',
            bank_name='QA日幣銀行', bank_branch='QA分行', account_number='QA-JPY-NOT-REAL', account_holder='QA戶名')
        reservation = self.create_order({'currency': 'JPY', 'currency_rate':'4.50000000',
            'currency_snapshot':{'currency':'JPY','rate':'0.00001','amount':1}})
        relabel = self.hq.patch(f'/api/admin/snowland/payment-accounts/{bank.pk}/',{'currency':'TWD'},format='json')
        self.assertEqual(relabel.status_code,400,relabel.data)
        member_order=next(row for row in self.api.get(self.center).data['orders'] if row['id']==reservation.group_id)
        self.assertEqual(member_order['settlement']['currency'],'JPY')
        self.assertEqual(member_order['settlement']['amount'],45000)
        self.assertNotIn('bank_info',member_order['settlement'])
        admin_order=self.hq.get(f'/api/admin/snowland/orders/{reservation.group_id}/').data['data']
        self.assertEqual(admin_order['settlement']['amount'],45000)
        self.assertNotIn('bank_info',admin_order['settlement'])
        config.jpy_per_twd='9';config.jpy_enabled=False;config.save()
        bank.account_number='QA-CHANGED';bank.save()
        accepted = self.coach_api.post(f'/api/admin/snowland/coach/confirm/{reservation.pk}/', {'action': 'accept'}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        info = self.api.get('/booking/snowland/api/payment-info/', {'reservation_group': reservation.group_id})
        self.assertEqual(info.status_code, 200, info.data)
        self.assertEqual(info.data['total_amount'], 10000)
        self.assertEqual(info.data['settlement']['currency'], 'JPY')
        self.assertEqual(info.data['settlement']['amount'], 45000)
        self.assertEqual(info.data['settlement']['rate'], '4.50000000')
        self.assertEqual(info.data['bank_info']['bank_account_number'], 'QA-JPY-NOT-REAL')
        self.assertEqual(APIClient().get('/booking/snowland/api/payment-info/',{'reservation_group':reservation.group_id}).status_code,404)
        wrong = self.api.post('/booking/snowland/api/process-payment/', {'reservation_group_id':reservation.group_id,
            'payment_type':'bank_transfer','sender_account':'12345','currency':'TWD','expected_amount':10000}, format='json')
        self.assertEqual(wrong.status_code,409,wrong.data)
        reported = self.api.post('/booking/snowland/api/process-payment/', {'reservation_group_id':reservation.group_id,
            'payment_type':'bank_transfer','sender_account':'12345','currency':'JPY','expected_amount':45000}, format='json')
        self.assertEqual(reported.status_code,200,reported.data)
        self.assertEqual(self.api.get('/booking/snowland/api/payment-info/', {'reservation_group':reservation.group_id}).data['payment_status'],'pending')
        unsafe=self.hq.patch(f'/api/admin/snowland/orders/{reservation.group_id}/',{'action':'save','payment_status':'paid'},format='json')
        self.assertEqual(unsafe.status_code,400,unsafe.data)
        mismatch=self.hq.patch(f'/api/admin/snowland/orders/{reservation.group_id}/',{'action':'save','payment_status':'paid',
            'payment_currency':'TWD','payment_received_amount':10000},format='json')
        self.assertEqual(mismatch.status_code,400,mismatch.data)
        confirmed=self.hq.patch(f'/api/admin/snowland/orders/{reservation.group_id}/',{'action':'save','payment_status':'paid',
            'payment_currency':'JPY','payment_received_amount':45000},format='json')
        self.assertEqual(confirmed.status_code,200,confirmed.data)
        receipt=self.hq.get(f'/api/admin/snowland/orders/{reservation.group_id}/').data['data']['received_settlement']
        self.assertEqual(receipt['currency'],'JPY')
        self.assertEqual(receipt['amount'],45000)
        member_receipt=next(row for row in self.api.get(self.center).data['orders'] if row['id']==reservation.group_id)['received_settlement']
        self.assertEqual(member_receipt,receipt)
        self.assertNotIn('bank_info',member_receipt)

    def test_jpy_disabled_missing_account_and_unknown_currency_roll_back_checkout(self):
        from Resorts.models import PaymentCurrencySettings
        for endpoint in ('create-reservation','super-schedule'):
            self.create_order({'currency':'JPY'},endpoint=endpoint,expected_status=400)
            self.create_order({'currency':'USD'},endpoint=endpoint,expected_status=400)
        self.assertFalse(ReservationGroup.objects.exists())
        PaymentCurrencySettings.objects.create(client=self.tenant,jpy_enabled=True,jpy_per_twd='4.5')
        self.create_order({'currency':'JPY'},expected_status=400)
        self.assertFalse(ReservationGroup.objects.exists())

    def _exercise_foreign_payment(self, currency, rate, expected_minor, expected_refund_minor):
        settings_url = '/api/admin/snowland/payment-settings/'
        options_url = '/booking/snowland/api/currency-options/'
        account_url = '/api/admin/snowland/payment-accounts/'
        config = {'jpy_enabled':False, 'jpy_per_twd':'', 'foreign_rates':{currency:rate}}
        self.assertEqual(self.hq.put(settings_url, {'currency_settings':config}, format='json').status_code, 200)
        self.assertEqual([row['code'] for row in self.api.get(options_url).data['currencies']], ['TWD'])
        account = {'name':'QA外幣', 'currency':currency, 'bank_name':'QA銀行', 'bank_branch':'QA分行',
                   'account_number':'QA-FOREIGN', 'account_holder':'QA戶名'}
        self.assertEqual(self.hq.post(account_url, account, format='json').status_code, 201)
        self.assertEqual([row['code'] for row in self.api.get(options_url).data['currencies']], ['TWD', currency])
        self.create_order({'currency':currency,'currency_rate':'9'}, expected_status=400)
        self.assertFalse(ReservationGroup.objects.exists())
        self.day = timezone.localdate() + timedelta(days=20)
        reservation = self.create_order({'currency':currency,'currency_rate':rate})
        self.assertEqual(self.hq.put(settings_url, {'currency_settings':{**config,'foreign_rates':{}}}, format='json').status_code, 200)
        self.assertEqual([row['code'] for row in self.api.get(options_url).data['currencies']], ['TWD'])
        accepted = self.coach_api.post(f'/api/admin/snowland/coach/confirm/{reservation.pk}/', {'action':'accept'}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        info = self.api.get('/booking/snowland/api/payment-info/', {'reservation_group':reservation.group_id})
        self.assertEqual(info.status_code, 200, info.data)
        self.assertEqual((info.data['settlement']['currency'],info.data['settlement']['amount']), (currency,expected_minor))
        self.assertEqual(info.data['payment_methods'], ['bank_transfer'])
        self.assertEqual(info.data['bank_info']['bank_account_number'], 'QA-FOREIGN')
        pay_url = '/booking/snowland/api/process-payment/'
        pay = {'reservation_group_id':reservation.group_id,'sender_account':'12345','payment_type':'bank_transfer',
               'currency':currency,'expected_amount':expected_minor}
        self.assertEqual(self.api.post(pay_url, {**pay,'expected_amount':expected_minor-1}, format='json').status_code, 409)
        self.assertEqual(self.api.post(pay_url, pay, format='json').status_code, 200)
        order_url = f'/api/admin/snowland/orders/{reservation.group_id}/'
        paid = {'action':'save','payment_status':'paid','payment_currency':currency,'payment_received_amount':expected_minor}
        self.assertEqual(self.hq.patch(order_url, {**paid,'payment_currency':'TWD'}, format='json').status_code, 400)
        self.assertEqual(self.hq.patch(order_url, paid, format='json').status_code, 200)
        cancellation_url = f'/booking/snowland/api/member-cancellations/{reservation.group_id}/'
        preview = self.api.get(cancellation_url).data
        self.assertEqual(preview['handling_fee_amount'], 500)
        self.assertEqual(preview['settlement']['refund_amount'], expected_refund_minor)
        cancel = {'reason':'schedule','bank_name':'QA銀行','account_number':'QA-ONLY','account_holder':'QA戶名',
                  'currency':currency,'expected_refund_amount':expected_refund_minor}
        requested = self.api.post(cancellation_url, cancel, format='json')
        self.assertEqual(requested.status_code, 201, requested.data)
        review_url = f"/api/admin/snowland/cancellations/{requested.data['id']}/process/"
        review = {'status':'approved','currency':currency,'expected_refund_amount':expected_refund_minor}
        self.assertEqual(self.hq.post(review_url, {**review,'expected_refund_amount':expected_refund_minor+1}, format='json').status_code, 400)
        self.assertEqual(self.hq.post(review_url, review, format='json').status_code, 200)
        refunded = self.hq.post(review_url, {**review,'status':'refunded','confirmed_refund':True}, format='json')
        self.assertEqual(refunded.status_code, 200, refunded.data)

    def test_usd_checkout_and_cancellation_use_cents(self):
        self._exercise_foreign_payment('USD', '0.0312345', 31235, 23426)

    def test_usd_receipt_and_refund_keep_loyalty_in_twd(self):
        from Resorts.models import PaymentCurrencySettings
        from booking.models import MemberLoyaltyAccount, MemberLoyaltyPolicy

        MemberLoyaltyPolicy.objects.create(client=self.tenant, revision=1, rules={'enabled': True, 'earn_on': 'paid'})
        account = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.owner, reward_balance=275)
        PaymentCurrencySettings.objects.create(client=self.tenant, foreign_rates={'USD': '0.03123450'})
        PaymentAccount.objects.create(client=self.tenant, name='QA USD', currency='USD', bank_name='QA Bank',
                                      bank_branch='QA Branch', account_number='QA-ONLY', account_holder='QA Holder')
        self.day = timezone.localdate() + timedelta(days=20)
        reservation = self.create_order({'currency': 'USD', 'currency_rate': '0.03123450',
                                         'reward_points': 100, 'loyalty_revision': 1, 'loyalty_discount': 100})
        self.assertEqual(reservation.payment_amount, 9900)
        self.assertEqual(reservation.group.currency_snapshot['amount'], 30922)
        accepted = self.coach_api.post(f'/api/admin/snowland/coach/confirm/{reservation.pk}/', {'action': 'accept'}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        pay_url = '/booking/snowland/api/process-payment/'
        pay = {'reservation_group_id': reservation.group_id, 'payment_type': 'bank_transfer',
               'sender_account': '12345', 'currency': 'USD', 'expected_amount': 30922}
        self.assertEqual(self.api.post(pay_url, pay, format='json').status_code, 200)
        order_url = f'/api/admin/snowland/orders/{reservation.group_id}/'
        paid = {'action': 'save', 'payment_status': 'paid', 'payment_currency': 'USD', 'payment_received_amount': 30922}
        for _ in range(2):
            response = self.hq.patch(order_url, paid, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        account.refresh_from_db()
        self.assertEqual((account.points, account.reward_balance), (9900, 571))

        cancellation_url = f'/booking/snowland/api/member-cancellations/{reservation.group_id}/'
        preview = self.api.get(cancellation_url).data
        self.assertEqual((preview['handling_fee_amount'], preview['settlement']['refund_amount']), (495, 23192))
        cancellation = self.api.post(cancellation_url, {'reason': 'schedule', 'bank_name': 'QA Bank',
            'account_number': 'QA-ONLY', 'account_holder': 'QA Holder',
            'currency': 'USD', 'expected_refund_amount': 23192}, format='json')
        self.assertEqual(cancellation.status_code, 201, cancellation.data)
        review_url = f"/api/admin/snowland/cancellations/{cancellation.data['id']}/process/"
        for status in ('approved', 'refunded'):
            response = self.hq.post(review_url, {'status': status, 'currency': 'USD',
                'expected_refund_amount': 23192, 'confirmed_refund': status == 'refunded'}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        account.refresh_from_db()
        self.assertEqual((account.points, account.reward_balance), (2475, 349))

    def test_hkd_checkout_and_cancellation_use_cents(self):
        self._exercise_foreign_payment('HKD', '0.245678', 245678, 184259)

    def test_cny_checkout_and_cancellation_use_cents(self):
        self._exercise_foreign_payment('CNY', '0.215678', 215678, 161759)

    def test_jpy_checkout_rounds_half_yen_up_once_on_order_total(self):
        from Resorts.models import PaymentCurrencySettings
        PaymentCurrencySettings.objects.create(client=self.tenant,jpy_enabled=True,jpy_per_twd='4.50005')
        PaymentAccount.objects.create(client=self.tenant,name='QA日幣',currency='JPY',bank_name='QA銀行',bank_branch='QA分行',account_number='QA-ONLY',account_holder='QA戶名')
        reservation=self.create_order({'currency':'JPY','currency_rate':'4.50005000'})
        accepted=self.coach_api.post(f'/api/admin/snowland/coach/confirm/{reservation.pk}/',{'action':'accept'},format='json')
        self.assertEqual(accepted.status_code,200,accepted.data)
        info=self.api.get('/booking/snowland/api/payment-info/',{'reservation_group':reservation.group_id})
        self.assertEqual(info.status_code,200,info.data)
        self.assertEqual(info.data['settlement']['amount'],45001)

    def test_jpy_checkout_rejects_a_stale_displayed_rate_before_creating_any_order(self):
        from Resorts.models import PaymentCurrencySettings
        PaymentCurrencySettings.objects.create(client=self.tenant,jpy_enabled=True,jpy_per_twd='4.5')
        PaymentAccount.objects.create(client=self.tenant,name='QA日幣',currency='JPY',bank_name='QA銀行',bank_branch='QA分行',account_number='QA-ONLY',account_holder='QA戶名')
        self.create_order({'currency':'JPY','currency_rate':'4.6'},expected_status=400)
        self.assertFalse(ReservationGroup.objects.exists())

    def test_completed_course_days_do_not_wait_for_coach_to_finish_evaluation(self):
        from booking.models import Booking
        reservation=self.create_order()
        reservation.status='completed';reservation.save(update_fields=['status'])
        member=reservation.members.first();member.user=self.owner;member.save(update_fields=['user'])
        first=reservation.bookings.get();first.date=timezone.localdate()-timedelta(days=2);first.save(update_fields=['date'])
        second=Booking.objects.create(reservation=reservation,date=timezone.localdate()-timedelta(days=1),start_time=time(9),end_time=time(13))
        future=Booking.objects.create(reservation=reservation,date=self.day,start_time=time(9),end_time=time(13))
        for booking in [first,second,future]:
            CourseEvaluation.objects.create(booking=booking,member=member,coach=self.coach,
                completed_at=timezone.now() if booking==first else None)
        response=self.api.get(self.center)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['journey']['completed_course_days'],2)
        self.assertEqual(len(response.data['learning_records']),2)

    def test_learning_record_uses_seat_display_name_only_for_authorized_members(self):
        reservation = self.create_order()
        reservation.status = 'completed'
        reservation.save(update_fields=['status'])
        booking = reservation.bookings.get()
        booking.date = timezone.localdate() - timedelta(days=1)
        booking.save(update_fields=['date'])
        member, other_member = reservation.members.order_by('pk')
        member.user = self.owner
        member.save(update_fields=['user'])
        other_member.user = self.participant
        other_member.guardian = None
        other_member.evaluation_display_name = 'QA other seat'
        other_member.save(update_fields=['user', 'guardian', 'evaluation_display_name'])
        evaluation = CourseEvaluation.objects.create(booking=booking, member=member, coach=self.coach)
        other_evaluation = CourseEvaluation.objects.create(booking=booking, member=other_member, coach=self.coach)

        for value in ('ZZ', '', '   ', None):
            with self.subTest(value=value):
                member.evaluation_display_name = value
                member.save(update_fields=['evaluation_display_name'])
                response = self.api.get(self.center)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(
                    [(row['id'], row['member_name']) for row in response.data['learning_records']],
                    [(evaluation.pk, 'ZZ' if value == 'ZZ' else member.display_name)],
                )
                self.assertEqual(response.data['pre_course_forms'][0]['member_name'], member.display_name)

        participant = self.login(self.participant).get(self.center)
        self.assertEqual(participant.status_code, 200, participant.data)
        self.assertEqual(
            [(row['id'], row['member_name']) for row in participant.data['learning_records']],
            [(other_evaluation.pk, 'QA other seat')],
        )

    def test_same_order_real_sessions_payment_binding_completion_feedback_and_payroll(self):
        reservation = self.create_order()
        group = reservation.group
        self.assertTrue(group.booking_contact['policy_acceptance']['terms']['body'])
        self.assertTrue(group.booking_contact['policy_acceptance']['privacy']['version'])
        self.assertEqual(reservation.status, 'pending_coach_confirmation')
        self.assertEqual(reservation.preferred_coach_id, self.coach.pk)
        self.assertEqual(reservation.course_fee, 10000)
        pay_url = '/booking/snowland/api/process-payment/'
        pay_body = {'reservation_group_id': group.pk, 'payment_type': 'bank_transfer', 'sender_account': '12345'}
        self.assertEqual(self.api.post(pay_url, pay_body, format='json').status_code, 400)
        accepted = self.coach_api.post(f'/api/admin/snowland/coach/confirm/{reservation.pk}/', {'action': 'accept'}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(self.api.post(pay_url, {**pay_body, 'sender_account': '１２３４５'}, format='json').status_code, 400)
        self.assertEqual(self.api.post(pay_url, pay_body, format='json').status_code, 200)
        self.assertEqual(group.payments.get().status, 'pending')
        paid = self.hq.patch(f'/api/admin/snowland/orders/{group.pk}/', {'action': 'save', 'payment_status': 'paid'}, format='json')
        self.assertEqual(paid.status_code, 200, paid.data)
        self.assertEqual(self.api.get(self.center).data['orders'][0]['payment_status'], 'paid')
        self.assertEqual(self.api.post(pay_url, pay_body, format='json').status_code, 400)

        learner = reservation.members.order_by('pk').last()
        invited = self.api.post(self.center, {'action': 'invite_participant', 'member_id': learner.pk}, format='json')
        self.assertEqual(invited.status_code, 201, invited.data)
        participant_api = self.login(self.participant)
        invitation_url = f"/booking/snowland/api/participant-invitations/{invited.data['token']}/"
        bound = participant_api.post(invitation_url, {'confirmed': True, 'role': 'self'}, format='json')
        self.assertEqual(bound.status_code, 200, bound.data)
        saved = participant_api.post(self.center, {'action': 'update_pre_course_form', 'member_id': learner.pk,
            'age_range': '25-35y', 'insurance_data': {'full_name': 'QA同行學員', 'birth_date': '1995-01-01',
                'id_type': 'national_id', 'id_number': 'I234567895', 'phone': '0900000001', 'waiver_signer_role': 'self'}}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertNotIn(learner.pk, [row['id'] for row in self.api.get(self.center).data['pre_course_forms']])
        own_view = participant_api.get(self.center).data
        self.assertEqual(own_view['orders'], [])
        self.assertEqual([row['id'] for row in own_view['pre_course_forms']], [learner.pk])
        self.assertEqual(self.api.post(self.center, {'action': 'update_pre_course_form', 'member_id': learner.pk,
            'insurance_data': {'full_name': 'cannot override'}}, format='json').status_code, 404)

        finish = timezone.make_aware(datetime.combine(self.day + timedelta(days=1), time(14)))
        with patch('django.utils.timezone.localtime', return_value=finish), patch('django.utils.timezone.localdate', return_value=finish.date()):
            from booking.completion_test_fixtures import seed_completion_evidence
            seed_completion_evidence(reservation)
            completed = self.hq.post(f'/api/admin/snowland/orders/{group.pk}/complete-course/', {'reservation_id': reservation.pk}, format='json')
            self.assertEqual(completed.status_code, 200, completed.data)
            self.assertEqual(CourseEvaluation.objects.filter(booking__reservation=reservation).count(), 2)
            evaluation = CourseEvaluation.objects.get(member=learner)
            marked = self.coach_api.patch(f'/api/admin/snowland/coach/evaluations/{evaluation.pk}/',
                {'coach_notes': 'QA可安全煞車', 'learning_progress': {'next': 'QA連續轉彎'}, 'completed_at': finish.isoformat()}, format='json')
            self.assertEqual(marked.status_code, 200, marked.data)
            records = participant_api.get(self.center).data['learning_records']
            self.assertEqual([row['id'] for row in records], [evaluation.pk])
            self.assertEqual(records[0]['coach_notes'], 'QA可安全煞車')
            for invalid_rating in [True, False, 2.5, 5.0, '５', '2.0', '6', {}, []]:
                invalid = participant_api.post(self.center, {'action': 'submit_satisfaction',
                    'evaluation_id': evaluation.pk, 'rating': invalid_rating}, format='json')
                self.assertEqual(invalid.status_code, 400, (invalid_rating, invalid.data))
                evaluation.refresh_from_db()
                self.assertNotIn('satisfaction_rating', evaluation.self_assessment)
            feedback = participant_api.post(self.center, {'action': 'submit_satisfaction', 'evaluation_id': evaluation.pk,
                'rating': 5, 'feedback': 'QA清楚好理解'}, format='json')
            self.assertEqual(feedback.status_code, 200, feedback.data)
            self.assertEqual(self.api.post(self.center, {'action': 'submit_satisfaction', 'evaluation_id': evaluation.pk,
                'rating': 1}, format='json').status_code, 404)
            self.assertEqual(self.coach_api.get(f'/api/admin/snowland/coach/evaluations/{evaluation.pk}/').data['self_assessment']['satisfaction_rating'], 5)
            CoachPayRule.objects.create(coach=self.coach, discipline='snowboard', hourly_rate=1000, referral_percent=0)
            payroll = self.hq.post('/api/admin/snowland/payroll-statements/calculate/', {'coach': self.coach.pk,
                'campus': self.campus.pk, 'period_start': self.day.isoformat(), 'period_end': self.day.isoformat()}, format='json')
            self.assertEqual(payroll.status_code, 200, payroll.data)
            self.assertEqual(payroll.data['data']['course_pay'], 4000)
            self.assertEqual(group.payments.get().status, 'paid')
            self.assertEqual(ReservationGroup.objects.count(), 1)
