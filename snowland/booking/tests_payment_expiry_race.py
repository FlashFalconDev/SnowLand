from datetime import time, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach
from Control.models import TenantStaffMembership
from Resorts.models import Campus, OperatingPolicy
from booking.capacity import customer_coach_occupancy
from booking.models import Booking, Payment, Reservation, ReservationGroup
from booking.scheduler import manual_assignment_occupancy
from booking.tasks import auto_cancel_unpaid_reservations, expire_unpaid_payment


class PaymentExpiryRaceTests(TestCase):
    """Payment state may change after the job selects its unpaid candidates."""

    def setUp(self):
        tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        owner = User.objects.create_user('expiry-race', 'expiry-race@example.test')
        campus = Campus.objects.create(client=tenant, name='到期校區', code='expiry-race')
        self.policy = OperatingPolicy.objects.create(client=tenant, campus=campus, unpaid_hold_days=1)
        self.group = ReservationGroup.objects.create(client=tenant, campus=campus, user=owner, order_number='QA-EXPIRY-RACE')
        self.reservation = Reservation.objects.create(group=self.group, status='auto_assigned', number_of_people=1, course_fee=1000)
        self.payment = Payment.objects.create(reservation_group=self.group, user=owner, status='unpaid', expires_at=None)
        Payment.objects.filter(pk=self.payment.pk).update(created_at=timezone.now()-timedelta(days=3))
        self.api = APIClient()
        self.api.force_authenticate(owner)
        tenant.bank_name = 'QA銀行'
        tenant.bank_branch = 'QA分行'
        tenant.bank_account_number = 'QA-ONLY-ACCOUNT'
        tenant.bank_account_holder = 'QA收款方'
        tenant.save()

    def report(self):
        return self.api.post('/booking/snowland/api/process-payment/', {
            'reservation_group_id': self.group.pk, 'payment_type': 'bank_transfer', 'sender_account': '12345',
        }, format='json')

    def run_with_change_after_candidate_selection(self, **changes):
        def changed_while_job_was_reading_policy(group):
            self.assertEqual(group.pk, self.group.pk)
            Payment.objects.filter(pk=self.payment.pk).update(**changes)
            return self.policy
        with patch('booking.tasks.get_operating_policy', side_effect=changed_while_job_was_reading_policy):
            result = auto_cancel_unpaid_reservations()
        self.payment.refresh_from_db()
        self.reservation.refresh_from_db()
        return result

    def test_reported_transfer_cannot_be_overwritten_by_stale_expiry_candidate(self):
        result = self.run_with_change_after_candidate_selection(status='pending')
        self.assertEqual(self.payment.status, 'pending')
        self.assertEqual(self.reservation.status, 'auto_assigned')
        self.assertIn('Expired 0 unpaid payments', result)

    def test_confirmed_payment_cannot_be_overwritten_by_stale_expiry_candidate(self):
        result = self.run_with_change_after_candidate_selection(status='paid')
        self.assertEqual(self.payment.status, 'paid')
        self.assertEqual(self.reservation.status, 'auto_assigned')
        self.assertIn('Expired 0 unpaid payments', result)

    def test_extended_deadline_is_rechecked_before_cancelling(self):
        future = timezone.now()+timedelta(days=2)
        result = self.run_with_change_after_candidate_selection(expires_at=future)
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.payment.expires_at, future)
        self.assertEqual(self.reservation.status, 'auto_assigned')
        self.assertIn('Expired 0 unpaid payments', result)

    def test_explicit_deadline_releases_coach_before_job_and_job_is_repeatable(self):
        now = timezone.now()
        coach = Coach.objects.create(client=self.group.client, name='QA coach')
        self.reservation.preferred_coach = coach
        self.reservation.is_preferred_coach = True
        self.reservation.save(update_fields=['preferred_coach', 'is_preferred_coach'])
        day = timezone.localdate() + timedelta(days=10)
        slot = (day, time(9), time(11))
        Booking.objects.create(reservation=self.reservation, date=day, start_time=slot[1],
                               end_time=slot[2], is_scheduled=True)
        Payment.objects.filter(pk=self.payment.pk).update(expires_at=now)

        def check_occupied(occupied):
            public = customer_coach_occupancy(self.group.client, [coach.pk], [day])
            manual = manual_assignment_occupancy([coach.pk], [day])
            self.assertEqual(public.get(coach.pk, []), [slot] if occupied else [])
            self.assertEqual(manual.get(coach.pk, []), [(self.reservation.pk, slot)] if occupied else [])

        with patch('booking.capacity.timezone.now', return_value=now - timedelta(seconds=1)):
            check_occupied(True)
        with patch('booking.capacity.timezone.now', return_value=now):
            check_occupied(False)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'auto_assigned')

        self.reservation.status = 'pending_coach_confirmation'
        self.reservation.save(update_fields=['status'])
        check_occupied(True)
        self.reservation.status = 'auto_assigned'
        self.reservation.save(update_fields=['status'])
        other = Payment.objects.create(reservation_group=self.group, status='pending')
        check_occupied(True)
        other.delete()
        check_occupied(False)

        out = StringIO()
        call_command('expire_unpaid_payments', stdout=out)
        call_command('expire_unpaid_payments', stdout=out)
        self.assertEqual(out.getvalue().splitlines(), [
            'Expired 1 unpaid payments and cancelled 1 reservations',
            'Expired 0 unpaid payments and cancelled 0 reservations',
        ])
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual((self.reservation.status, self.payment.status), ('cancelled', 'expired'))

    def test_admin_expired_transfer_releases_coach_slot_even_with_last_five_digits(self):
        coach = Coach.objects.create(client=self.group.client, name='QA coach')
        self.reservation.preferred_coach = coach
        self.reservation.save(update_fields=['preferred_coach'])
        day = timezone.localdate() + timedelta(days=10)
        slot = (day, time(9), time(11))
        Booking.objects.create(reservation=self.reservation, date=day, start_time=slot[1],
                               end_time=slot[2], is_scheduled=True)
        self.assertEqual(self.report().status_code, 200)
        self.assertEqual(customer_coach_occupancy(self.group.client, [coach.pk], [day]).get(coach.pk), [slot])
        self.assertEqual(manual_assignment_occupancy([coach.pk], [day]).get(coach.pk), [(self.reservation.pk, slot)])

        api, _ = self.admin_api()
        response = api.patch(f'/api/admin/snowland/orders/{self.group.pk}/', {'payment_status': 'expired'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(customer_coach_occupancy(self.group.client, [coach.pk], [day]).get(coach.pk))
        self.assertFalse(manual_assignment_occupancy([coach.pk], [day]).get(coach.pk))
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, self.payment.bank_account), ('expired', '12345'))

    def test_expiring_older_attempt_cannot_cancel_new_open_payment(self):
        latest = Payment.objects.create(reservation_group=self.group, status='unpaid',
                                        expires_at=timezone.now() + timedelta(days=1))
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (1, 0))
        self.reservation.refresh_from_db()
        latest.refresh_from_db()
        self.assertEqual((self.reservation.status, latest.status), ('auto_assigned', 'unpaid'))

    def expired_coach_booking(self, *, reported=False):
        coach = Coach.objects.create(client=self.group.client, name='QA coach')
        self.reservation.preferred_coach = coach
        self.reservation.save(update_fields=['preferred_coach'])
        booking = Booking.objects.create(
            reservation=self.reservation, date=timezone.localdate() + timedelta(days=10),
            start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        Payment.objects.filter(pk=self.payment.pk).update(
            status='expired', expires_at=timezone.now() - timedelta(days=1),
            bank_account='12345' if reported else None,
        )
        return booking

    def test_admin_cannot_reopen_expired_payment_when_coach_slot_has_been_taken(self):
        booking = self.expired_coach_booking(reported=True)
        coach_id = self.reservation.preferred_coach_id
        group = ReservationGroup.objects.create(client=self.group.client, campus=self.group.campus)
        occupied = Reservation.objects.create(group=group, preferred_coach_id=coach_id, status='manually_assigned')
        Booking.objects.create(reservation=occupied, date=booking.date, start_time=time(10),
                               end_time=time(12), is_scheduled=True)
        api, _ = self.admin_api()

        detail_url = f'/api/admin/snowland/orders/{self.group.pk}/'
        for status in ('pending', 'unpaid'):
            with self.subTest(payment_status=status):
                response = api.patch(detail_url, {'payment_status': status}, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertIn('撞期', str(response.data))
                self.payment.refresh_from_db()
                self.assertEqual(self.payment.status, 'expired')
                self.assertFalse(self.group.revisions.exists())
                self.assertEqual(manual_assignment_occupancy([coach_id], [booking.date])[coach_id],
                                 [(occupied.pk, (booking.date, time(10), time(12)))])

        # A separate older report may already keep the order visible to scheduling.
        older = Payment.objects.create(reservation_group=self.group, status='unpaid', bank_account='54321')
        Payment.objects.filter(pk=older.pk).update(created_at=self.payment.created_at - timedelta(days=1))
        response = api.patch(detail_url, {'action': 'schedule', 'payment_status': 'unpaid'}, format='json')
        self.assertEqual(response.status_code, 409, response.data)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'expired')

    def test_admin_can_reopen_expired_payment_and_hold_free_coach_slot(self):
        booking = self.expired_coach_booking()
        coach_id = self.reservation.preferred_coach_id
        self.assertFalse(manual_assignment_occupancy([coach_id], [booking.date]).get(coach_id))
        api, _ = self.admin_api()

        response = api.patch(f'/api/admin/snowland/orders/{self.group.pk}/', {'payment_status': 'unpaid'}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertGreater(self.payment.expires_at, timezone.now())
        self.assertEqual(manual_assignment_occupancy([coach_id], [booking.date])[coach_id],
                         [(self.reservation.pk, (booking.date, time(9), time(11)))])

    def test_admin_can_move_expired_payment_to_pending_when_coach_slot_is_free(self):
        booking = self.expired_coach_booking(reported=True)
        coach_id = self.reservation.preferred_coach_id
        api, _ = self.admin_api()

        response = api.patch(f'/api/admin/snowland/orders/{self.group.pk}/', {'payment_status': 'pending'}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'pending')
        self.assertEqual(manual_assignment_occupancy([coach_id], [booking.date])[coach_id],
                         [(self.reservation.pk, (booking.date, time(9), time(11)))])

    def test_latest_attempt_accepts_report_and_old_attempt_cannot_cancel_it(self):
        latest = Payment.objects.create(reservation_group=self.group, user=self.group.user,
            status='unpaid', expires_at=timezone.now()+timedelta(days=1))
        result = self.report()
        self.assertEqual(result.status_code, 200, result.data)
        latest.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(latest.status, 'pending')
        self.assertEqual(latest.bank_account, '12345')
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.group.payments.count(), 2)
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (1, 0))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'auto_assigned')

    def test_report_wins_then_expiry_preserves_it_and_second_run_is_noop(self):
        result = self.report()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (0, 0))
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (0, 0))
        self.payment.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual(self.payment.status, 'pending')
        self.assertEqual(self.reservation.status, 'auto_assigned')

    def test_cron_keeps_customer_report_after_deadline(self):
        Payment.objects.filter(pk=self.payment.pk).update(expires_at=timezone.now()+timedelta(days=1))
        self.assertEqual(self.report().status_code, 200)
        Payment.objects.filter(pk=self.payment.pk).update(expires_at=timezone.now())
        call_command('expire_unpaid_payments', stdout=StringIO())
        self.payment.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual((self.payment.status, self.reservation.status), ('pending', 'auto_assigned'))

    def test_cron_keeps_order_when_older_attempt_has_pending_report(self):
        self.assertEqual(self.report().status_code, 200)
        latest = Payment.objects.create(reservation_group=self.group, status='unpaid', expires_at=timezone.now())
        call_command('expire_unpaid_payments', stdout=StringIO())
        self.payment.refresh_from_db()
        latest.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual((self.payment.status, latest.status, self.reservation.status),
                         ('pending', 'expired', 'auto_assigned'))

    def test_cron_keeps_order_with_only_transfer_digits_after_status_returns_to_unpaid(self):
        self.assertEqual(self.report().status_code, 200)
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid', DataJSON={})
        now = timezone.now()
        Payment.objects.filter(pk=self.payment.pk).update(expires_at=now)
        out = StringIO()
        call_command('expire_unpaid_payments', stdout=out)
        self.payment.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual((self.payment.status, self.reservation.status), ('unpaid', 'auto_assigned'))
        self.assertIn('Expired 0 unpaid payments', out.getvalue())

    def admin_api(self):
        admin = User.objects.create_superuser('expiry-admin', 'expiry-admin@example.test')
        api = APIClient()
        api.force_authenticate(admin)
        return api, admin

    def test_admin_can_explicitly_reject_report_and_release_expired_order(self):
        self.assertEqual(self.report().status_code, 200)
        api, admin = self.admin_api()
        detail = f'/api/admin/snowland/orders/{self.group.pk}/'
        response = api.patch(detail, {'payment_status': 'unpaid', 'reject_transfer_report': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.DataJSON['transfer_report_rejected_by_id'], admin.pk)
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (1, 1))

    def test_customer_can_report_again_before_deadline_after_rejection(self):
        self.assertEqual(self.report().status_code, 200)
        rejected_at = timezone.now().isoformat()
        Payment.objects.filter(pk=self.payment.pk).update(
            status='unpaid', DataJSON={'transfer_report_rejected_at': rejected_at,
                                      'transfer_report_rejected_by_id': self.group.user_id},
        )
        self.assertEqual(self.report().status_code, 200)
        self.assertEqual(self.report().status_code, 200)
        self.payment.refresh_from_db()
        self.assertNotIn('transfer_report_rejected_at', self.payment.DataJSON)
        self.assertEqual(self.payment.DataJSON['transfer_report_rejections'], [
            {'transfer_report_rejected_at': rejected_at, 'transfer_report_rejected_by_id': self.group.user_id},
        ])
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (0, 0))

    def rejection_url(self, payment, group=None):
        group = group or self.group
        return f'/api/admin/snowland/orders/{group.pk}/payments/{payment.pk}/reject-transfer-report/'

    def test_admin_can_reject_older_and_latest_report_independently(self):
        Payment.objects.filter(pk=self.payment.pk).update(bank_account='12345', DataJSON={'history': 'QA'})
        latest = Payment.objects.create(reservation_group=self.group, status='pending', bank_account='54321')
        api, admin = self.admin_api()
        detail_url = f'/api/admin/snowland/orders/{self.group.pk}/'
        detail = api.get(detail_url, {'workflow': 'payments'}).data['data']
        self.assertEqual([row['id'] for row in detail['older_unrejected_transfer_reports']], [self.payment.pk])

        response = api.post(self.rejection_url(self.payment))
        self.assertEqual(response.status_code, 200, response.data)
        self.payment.refresh_from_db()
        latest.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.payment.DataJSON['history'], 'QA')
        self.assertEqual(self.payment.DataJSON['transfer_report_rejected_by_id'], admin.pk)
        self.assertEqual((latest.status, latest.DataJSON), ('pending', {}))
        detail = api.get(detail_url, {'workflow': 'payments'}).data['data']
        self.assertEqual(detail['older_unrejected_transfer_reports'], [])
        self.assertEqual(api.post(self.rejection_url(self.payment)).status_code, 409)

        response = api.post(self.rejection_url(latest))
        self.assertEqual(response.status_code, 200, response.data)
        latest.refresh_from_db()
        self.assertEqual(latest.status, 'unpaid')
        self.assertEqual(latest.DataJSON['transfer_report_rejected_by_id'], admin.pk)

    def test_targeted_report_rejection_rejects_cross_tenant_payment_and_order(self):
        foreign = Client.objects.create(name='QA Other', internal_code='expiry-other')
        order = ReservationGroup.objects.create(client=foreign)
        payment = Payment.objects.create(reservation_group=order, status='pending', bank_account='12345')
        api, _ = self.admin_api()
        self.assertEqual(api.post(self.rejection_url(payment)).status_code, 404)
        self.assertEqual(api.post(self.rejection_url(payment, group=order)).status_code, 404)
        payment.refresh_from_db()
        self.assertEqual((payment.status, payment.DataJSON), ('pending', {}))

    def test_targeted_report_rejection_requires_payment_permission(self):
        self.assertEqual(self.report().status_code, 200)
        staff = User.objects.create_user('expiry-edit-only')
        TenantStaffMembership.objects.create(
            user=staff, client=self.group.client, is_manager=True, role='assistant',
            all_campuses=True, admin_permissions=['order_view', 'order_edit'],
        )
        api = APIClient()
        api.force_authenticate(staff)
        detail = api.get(f'/api/admin/snowland/orders/{self.group.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn('older_unrejected_transfer_reports', detail.data['data'])
        self.assertEqual(api.post(self.rejection_url(self.payment)).status_code, 403)

    def test_campus_roles_with_default_permissions_do_not_see_older_transfer_reports(self):
        Booking.objects.create(
            reservation=self.reservation, date=timezone.localdate() + timedelta(days=1),
            start_time=time(9), end_time=time(11), is_scheduled=True,
        )
        Payment.objects.filter(pk=self.payment.pk).update(status='pending', bank_account='12345')
        Payment.objects.create(reservation_group=self.group, status='pending')
        api = APIClient()
        detail_url = f'/api/admin/snowland/orders/{self.group.pk}/'
        for role in ('campus_principal', 'campus_manager'):
            with self.subTest(role=role):
                staff = User.objects.create_user(role)
                membership = TenantStaffMembership.objects.create(
                    user=staff, client=self.group.client, is_manager=True, role=role,
                )
                membership.campuses.add(self.group.campus)
                api.force_authenticate(staff)

                response = api.get(detail_url)

                self.assertEqual(response.status_code, 200)
                self.assertNotIn('older_unrejected_transfer_reports', response.data['data'])
                self.assertNotIn(b'12345', response.content)
                self.assertEqual(api.post(self.rejection_url(self.payment)).status_code, 403)

    def test_administrative_staff_with_payment_permission_can_see_older_transfer_reports(self):
        Payment.objects.filter(pk=self.payment.pk).update(bank_account='12345')
        self.payment.refresh_from_db()
        Payment.objects.create(reservation_group=self.group, status='pending')
        staff = User.objects.create_user('expiry-payments')
        membership = TenantStaffMembership.objects.create(
            user=staff, client=self.group.client, is_manager=True, role='assistant',
            admin_permissions=['order_view', 'order_payments'],
        )
        membership.campuses.add(self.group.campus)
        api = APIClient()
        api.force_authenticate(staff)

        response = api.get(f'/api/admin/snowland/orders/{self.group.pk}/', {'workflow': 'payments'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['older_unrejected_transfer_reports'], [
            {'id': self.payment.pk, 'bank_account': '12345', 'created_at': self.payment.created_at},
        ])

    def test_targeted_report_rejection_enforces_csrf(self):
        self.assertEqual(self.report().status_code, 200)
        _, admin = self.admin_api()
        api = APIClient(enforce_csrf_checks=True)
        api.force_authenticate(admin)
        self.assertEqual(api.post(self.rejection_url(self.payment)).status_code, 403)
        self.assertEqual(api.get(f'/api/admin/snowland/orders/{self.group.pk}/').status_code, 200)
        token = api.cookies['csrftoken'].value
        self.assertEqual(api.post(self.rejection_url(self.payment), HTTP_X_CSRFTOKEN=token).status_code, 200)

    def test_order_lists_flag_an_unrejected_transfer_on_an_older_live_attempt(self):
        self.assertEqual(self.report().status_code, 200)
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid')
        Payment.objects.create(reservation_group=self.group, status='expired')
        api, _ = self.admin_api()
        orders = '/api/admin/snowland/orders/'
        for workflow in ('', 'payments'):
            response = api.get(orders, {'workflow': workflow})
            self.assertEqual(response.status_code, 200, response.data)
            row = next(item for item in response.data['data']['list'] if item['id'] == self.group.pk)
            self.assertEqual(row['payment_status'], 'expired')
            self.assertTrue(row['has_unrejected_transfer_report'])
            self.assertFalse(row['latest_payment_has_unrejected_transfer_report'])
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'transfer_report_rejected_at': timezone.now().isoformat()})
        detail = api.get(f'{orders}{self.group.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertFalse(detail.data['data']['has_unrejected_transfer_report'])

    def test_expiry_wins_then_report_cannot_reopen_cancelled_order(self):
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (1, 1))
        result = self.report()
        self.assertEqual(result.status_code, 400, result.data)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'expired')
        self.assertEqual(self.group.payments.count(), 1)

    def test_paid_attempt_cannot_be_downgraded_by_transfer_report(self):
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        result = self.report()
        self.assertEqual(result.status_code, 400, result.data)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'paid')

    def test_reading_expired_payment_page_does_not_hide_order_from_expiry_job(self):
        Payment.objects.filter(pk=self.payment.pk).update(expires_at=timezone.now()-timedelta(minutes=1))
        response = self.api.get('/booking/snowland/api/payment-info/', {'reservation_group': self.group.pk})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['payment_status'], 'expired')
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid', 'A GET must not expire only the payment and leave its course forever reserved')
        self.assertEqual(expire_unpaid_payment(self.payment.pk), (1, 1))
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')

    def test_equal_timestamp_attempts_cannot_downgrade_latest_paid_record(self):
        latest = Payment.objects.create(reservation_group=self.group, user=self.group.user, status='paid')
        original_bank = latest.bank_account
        self.payment.refresh_from_db()
        Payment.objects.filter(pk=latest.pk).update(created_at=self.payment.created_at)
        response = self.report()
        self.assertEqual(response.status_code, 400, response.data)
        latest.refresh_from_db()
        self.assertEqual(latest.status, 'paid')
        self.assertEqual(latest.bank_account, original_bank)
