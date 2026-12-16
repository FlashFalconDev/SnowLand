from django.contrib.auth.models import User
from django.http import JsonResponse
from django.test import TestCase,RequestFactory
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

    def test_list_shows_the_same_row_that_save_changes(self):
        from booking.models import Payment, Reservation
        Reservation.objects.create(group=self.group, course_fee=1000)
        Payment.objects.create(reservation_group=self.group, status='paid', payment_method='newebpay')
        self.assertEqual(self.post('refunded').json()['code'], 100)
        rows = self.api.get('/control/api/manager/all_course_info/').json()
        text = str(rows)
        self.assertIn('refunded', text)
        self.payment.refresh_from_db(); self.assertEqual(self.payment.status, 'pending')
