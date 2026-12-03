from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from booking.capacity import coach_occupancy_bookings
from booking.models import Payment


class UnpaidOrderCancellationTests(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.reservation.status = 'manually_assigned'
        self.reservation.save(update_fields=['status'])
        self.actor = User.objects.create_superuser('cancel-hq', 'cancel-hq@example.test', 'QA-only')
        self.api = APIClient()
        self.api.force_authenticate(self.actor)
        self.url = f'/api/admin/snowland/orders/{self.group.pk}/'

    def preview(self):
        response = self.api.get(self.url + 'refund-preview/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def cancel(self, **fields):
        return self.api.post(self.url + 'cancel/', {'reason': 'schedule', **fields}, format='json')

    def test_unpaid_bank_order_cancels_without_refund_and_closes_payment(self):
        payment = Payment.objects.create(reservation_group=self.group, status='unpaid', payment_method='TT')
        self.assertEqual(coach_occupancy_bookings([self.coach.pk]).count(), 2)
        preview = self.preview()
        self.assertEqual(preview['cancellation_mode'], 'direct')
        self.assertIsNone(preview['refund_amount'])
        self.assertEqual(preview['available_rules'], [])
        result = self.cancel(cancellation_mode='direct', reason_note='QA customer request', manual_refund_amount=9500)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertIsNone(result.data['data'])
        self.reservation.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual((self.reservation.status, payment.status), ('cancelled', 'expired'))
        self.assertFalse(coach_occupancy_bookings([self.coach.pk]).exists())
        self.assertFalse(self.reservation.bookings.filter(is_scheduled=True).exists())
        self.assertFalse(self.group.cancellation_requests.exists())
        self.assertFalse(self.group.amendments.exists())
        revision = self.group.revisions.get()
        self.assertEqual((revision.change_type, revision.created_by, revision.reason),
                         ('cancel', self.actor, 'QA customer request'))
        self.assertEqual(self.cancel(cancellation_mode='direct').status_code, 400)
        self.assertEqual(self.group.revisions.count(), 1)

    def test_cancel_without_payment_does_not_create_payment_or_refund(self):
        result = self.cancel(cancellation_mode='direct')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertFalse(self.group.payments.exists())
        self.assertFalse(self.group.cancellation_requests.exists())
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'cancelled')

    def test_paid_state_requires_fresh_confirmation_and_keeps_refund_review(self):
        payment = Payment.objects.create(reservation_group=self.group, status='unpaid', payment_method='credit_card')
        self.assertEqual(self.preview()['cancellation_mode'], 'direct')
        payment.status = 'paid'
        payment.save(update_fields=['status'])
        self.assertEqual(self.cancel(cancellation_mode='direct').status_code, 409)
        self.assertFalse(self.group.cancellation_requests.exists())
        self.assertEqual(self.preview()['cancellation_mode'], 'refund')
        result = self.cancel(cancellation_mode='refund')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.group.cancellation_requests.get().refund_amount, 9500)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.status, 'manually_assigned')

    def test_pending_transfer_and_issued_card_require_reconciliation(self):
        payment = Payment.objects.create(reservation_group=self.group, status='pending', payment_method='TT')
        for label, status, issued in [('pending transfer', 'pending', False), ('issued card form', 'unpaid', True)]:
            with self.subTest(label=label):
                Payment.objects.filter(pk=payment.pk).update(status=status)
                type(self.group).objects.filter(pk=self.group.pk).update(newebpay_form_issued=issued)
                preview = self.preview()
                self.assertEqual(preview['cancellation_mode'], 'reconcile')
                self.assertIsNone(preview['refund_amount'])
                self.assertEqual(self.cancel().status_code, 409)
                self.assertFalse(self.group.cancellation_requests.exists())

    def test_expired_unpaid_can_cancel_before_the_first_lesson(self):
        payment = Payment.objects.create(reservation_group=self.group, status='unpaid',
                                         expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.preview()['cancellation_mode'], 'direct')
        self.assertEqual(self.cancel(cancellation_mode='direct').status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'expired')

    def test_audit_failure_rolls_back_cancellation(self):
        payment = Payment.objects.create(reservation_group=self.group, status='unpaid')
        with patch('booking.operations.record_order_revision', side_effect=ValueError('QA audit failure')):
            self.assertEqual(self.cancel(cancellation_mode='direct').status_code, 400)
        self.reservation.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual((self.reservation.status, payment.status), ('manually_assigned', 'unpaid'))
        self.assertEqual(coach_occupancy_bookings([self.coach.pk]).count(), 2)
