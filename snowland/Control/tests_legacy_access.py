from datetime import date, time
from unittest.mock import patch

from django.contrib.auth.models import User
from django.http import JsonResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient
from Control.legacy_access import platform_only


class LegacyControlAccessTests(TestCase):
    def setUp(self):
        self.api=APIClient()
        self.user=User.objects.create_user('school-staff',email='staff@example.test')
        self.user.userprofile.is_manager=True;self.user.userprofile.save()

    def test_email_header_is_not_authentication(self):
        response=self.api.get('/control/api/manager/member_list/',HTTP_JWT='1|staff@example.test')
        self.assertEqual(response.status_code,401)

    def test_school_staff_cannot_use_old_unscoped_management_but_can_logout(self):
        self.api.force_login(self.user)
        response=self.api.get('/control/api/manager/member_list/')
        self.assertEqual(response.status_code,403)
        response=self.api.post('/control/api/logout/')
        self.assertEqual(response.status_code,200,response.content)

    def test_platform_account_can_use_legacy_wrapper(self):
        self.user.is_superuser=True;self.user.save()
        request=RequestFactory().get('/control/api/manager/member_list/');request.user=self.user
        response=platform_only(lambda req:JsonResponse({'ok':True}))(request)
        self.assertEqual(response.status_code,200)


class LegacyTemporaryPageTests(TestCase):
    item_template = 'Control/tmp/Item/food/item_info_form.html'

    @classmethod
    def setUpTestData(cls):
        from Client.models import Client
        from Control.models import TenantStaffMembership

        cls.platform_user = User.objects.create_user('platform', is_superuser=True)
        cls.school_user = User.objects.create_user('school-staff', is_staff=True)
        school = Client.objects.create(name='School', internal_code='school')
        TenantStaffMembership.objects.create(user=cls.school_user, client=school, is_manager=True)

    def setUp(self):
        self.item_url = reverse('control:tmp_page', args=('Item', 'item_info_form.html'))

    @override_settings(TEMPLATES=[{
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'OPTIONS': {
            'loaders': [('django.template.loaders.locmem.Loader', {
                'Control/tmp/Item/food/item_info_form.html': '<h1>Item form</h1>',
            })],
        },
    }])
    def test_platform_user_can_render_item_page(self):
        self.client.force_login(self.platform_user)

        response = self.client.get(self.item_url, {'item_type': 'food'})

        self.assertContains(response, '<h1>Item form</h1>')
        self.assertTemplateUsed(response, self.item_template)

    def test_anonymous_and_tenant_users_are_rejected_before_rendering(self):
        with patch('Control.views.render') as render_page:
            anonymous = self.client.get(self.item_url, {'item_type': 'food'})
            self.assertEqual(anonymous.status_code, 401)

            self.client.force_login(self.school_user)
            staff = self.client.get(self.item_url, {'item_type': 'food'})
            self.assertEqual(staff.status_code, 403)
            render_page.assert_not_called()

    def test_unknown_or_incomplete_selection_returns_404_before_rendering(self):
        self.client.force_login(self.platform_user)

        test_cases = (
            ('Item', 'item_info_form.html', {}),
            ('Item', 'item_info_form.html', {'item_type': 'unknown'}),
            ('Item', 'other.html', {'item_type': 'food'}),
            ('coach', 'other.html', {}),
            ('other', 'item_info_form.html', {}),
        )
        with patch('Control.views.render') as render_page:
            for page, page_name, params in test_cases:
                with self.subTest(page=page, page_name=page_name, params=params):
                    url = reverse('control:tmp_page', args=(page, page_name))
                    self.assertEqual(self.client.get(url, params).status_code, 404)
            render_page.assert_not_called()


class LegacyPaymentStatusTests(TestCase):
    def setUp(self):
        from Client.models import Client
        from booking.models import Payment, ReservationGroup
        self.api = APIClient()
        self.user = User.objects.create_user('platform', is_superuser=True)
        self.api.force_login(self.user)
        self.client_row = Client.objects.create(name='A', internal_code='a')
        self.group = ReservationGroup.objects.create(client=self.client_row, user=self.user)
        self.payment = Payment.objects.create(
            reservation_group=self.group, status='pending', payment_method='TT',
            bank_account='12345', DataJSON={'keep': 1})

    def post(self, status):
        return self.api.post('/control/api/manager/all_course_permission/',
                             {'id': self.group.pk, 'payment_status': status}, format='json')

    def test_unknown_status_is_rejected_and_nothing_written(self):
        response = self.post('whatever')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['code'], 400)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'pending')

    def test_known_status_saves_only_status_columns(self):
        from unittest.mock import patch
        from booking.models import Payment
        with patch.object(Payment, 'save', autospec=True, side_effect=Payment.save) as save:
            self.assertEqual(self.post('paid').json()['code'], 100)
        self.assertEqual(save.call_args.kwargs.get('update_fields'), ['status', 'updated_at'])
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, self.payment.bank_account), ('paid', '12345'))

    def test_every_existing_status_is_accepted(self):
        for status in ('unpaid', 'pending', 'paid', 'expired', 'refunded'):
            self.assertEqual(self.post(status).json()['code'], 100, status)

    def test_status_goes_to_latest_payment_when_group_has_two_rows(self):
        from booking.models import Payment
        newer = Payment.objects.create(reservation_group=self.group, status='unpaid')
        self.assertEqual(self.post('paid').json()['code'], 100)
        newer.refresh_from_db(); self.payment.refresh_from_db()
        self.assertEqual((newer.status, self.payment.status), ('paid', 'pending'))

    def test_no_payment_row_creates_one_with_valid_status(self):
        from booking.models import Payment
        Payment.objects.filter(reservation_group=self.group).delete()
        self.assertEqual(self.post('unpaid').json()['code'], 100)
        self.assertEqual(Payment.objects.live().get(reservation_group=self.group).status, 'unpaid')

    def test_wrong_type_status_is_400_not_500(self):
        for bad in (['paid'], {'a': 1}, 123, False):
            response = self.api.post('/control/api/manager/all_course_permission/',
                                     {'id': self.group.pk, 'payment_status': bad}, format='json')
            self.assertEqual(response.status_code, 400, bad)
        self.payment.refresh_from_db(); self.assertEqual(self.payment.status, 'pending')

    def test_direct_assignment_checks_employment_before_writing_payment_or_coach(self):
        from Coach.models import Coach
        from booking.models import Booking, Reservation

        lesson_day = date(2027, 1, 11)
        coach = Coach.objects.create(client=self.client_row, employment_end=date(2027, 1, 10))
        reservation = Reservation.objects.create(group=self.group)
        Booking.objects.create(reservation=reservation, date=lesson_day, start_time=time(9), end_time=time(13))
        result = self.api.post('/control/api/manager/all_course_permission/', {
            'id': self.group.pk, 'payment_status': 'paid',
            'reservation_updates': [{'reservation_id': reservation.pk, 'coach_id': coach.pk}],
        }, format='json')
        self.assertEqual(result.status_code, 400, result.content)
        self.assertIn('不在職', result.json()['msg'])
        self.payment.refresh_from_db()
        reservation.refresh_from_db()
        self.assertEqual(self.payment.status, 'pending')
        self.assertIsNone(reservation.preferred_coach_id)

    def test_legacy_save_and_schedule_cannot_replace_a_split_orders_designated_coach(self):
        import json

        from Coach.models import Coach
        from booking.models import Booking, Reservation
        from booking.operations import record_order_revision
        from booking.split_history import SPLIT_AMENDMENT_MESSAGE, SPLIT_AUDIT_PREFIX

        original = Coach.objects.create(client=self.client_row)
        replacement = Coach.objects.create(client=self.client_row)
        reservation = Reservation.objects.create(group=self.group, is_preferred_coach=True, preferred_coach=original)
        child = Reservation.objects.create(group=self.group, is_preferred_coach=True, preferred_coach=original)
        retained = Booking.objects.create(reservation=reservation, date=date(2027, 1, 11),
                                         start_time=time(9), end_time=time(13))
        moved = Booking.objects.create(reservation=child, date=date(2027, 1, 12),
                                      start_time=time(9), end_time=time(13))
        reason = SPLIT_AUDIT_PREFIX + json.dumps({
            'source_reservation_id': reservation.pk, 'new_reservation_id': child.pk,
            'retained_booking_ids': [retained.pk], 'moved_booking_ids': [moved.pk],
        })
        record_order_revision(self.group, user=self.user, reason=reason)

        for action in ('save', 'schedule'):
            with self.subTest(action=action):
                response = self.api.post('/control/api/manager/all_course_permission/', {
                    'action': action, 'id': self.group.pk, 'payment_status': 'paid',
                    'reservation_updates': [{'reservation_id': reservation.pk, 'coach_id': replacement.pk}],
                }, format='json')
                self.assertEqual(response.status_code, 409, response.content)
                self.assertEqual(response.json()['msg'], SPLIT_AMENDMENT_MESSAGE)
                reservation.refresh_from_db()
                self.payment.refresh_from_db()
                self.assertEqual((reservation.preferred_coach_id, self.payment.status), (original.pk, 'pending'))

    def test_list_shows_the_same_row_that_save_changes(self):
        from booking.models import Payment, Reservation
        Reservation.objects.create(group=self.group, course_fee=1000)
        Payment.objects.create(reservation_group=self.group, status='paid', payment_method='newebpay')
        self.assertEqual(self.post('refunded').json()['code'], 100)
        rows = self.api.get('/control/api/manager/all_course_info/').json()
        text = str(rows)
        self.assertIn('refunded', text)
        self.payment.refresh_from_db(); self.assertEqual(self.payment.status, 'pending')
