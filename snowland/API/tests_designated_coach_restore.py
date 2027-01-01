from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Coach.models import CoachLeaveRequest
from Control.models import TenantStaffMembership
from booking.models import Booking, OrderRevision, Reservation, ReservationGroup, StaffBookingLink, StaffLinkCapacityHold

from . import tests_order_assignment_scope as fixtures


class DesignatedCoachRestoreTests(TestCase):
    def setUp(self):
        fixtures.OrderAssignmentScopeTests.setUp(self)
        self.coach = fixtures.OrderAssignmentScopeTests.coach(self)
        self.reservation.preferred_coach = self.coach
        self.reservation.is_preferred_coach = True
        self.reservation.status = 'auto_assignment_failed'
        self.reservation.save()
        # Historical negotiated total does not match a fresh fee calculation.
        Reservation.objects.filter(pk=self.reservation.pk).update(total_fee=10321, payment_amount=10009, coach_fee=500)
        self.payment.status = 'unpaid'
        self.payment.save(update_fields=['status'])
        self.action = f'{self.url}reservations/{self.reservation.pk}/restore-designated-coach/'
        detail = self.api.get(self.url, HTTP_X_CAMPUS_ID='all')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.csrf = detail.cookies['csrftoken'].value

    def restore(self, coach_id=None, api=None, **headers):
        return (api or self.api).post(
            self.action, {'coach_id': coach_id or self.coach.pk}, format='json',
            HTTP_X_CSRFTOKEN=self.csrf, **headers,
        )

    def assert_unchanged(self):
        self.booking.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertFalse(self.booking.is_scheduled)
        self.assertEqual(self.reservation.status, 'auto_assignment_failed')
        self.assertEqual(self.reservation.payment_amount, 10009)
        self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())

    def occupy(self):
        another = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        reservation = Reservation.objects.create(
            group=another, status='auto_assigned', preferred_coach=self.coach,
            assignment_unpublished_until=timezone.now() + timedelta(days=1),
        )
        Booking.objects.create(
            reservation=reservation, date=self.booking.date, start_time=self.booking.start_time,
            end_time=self.booking.end_time, is_scheduled=True,
        )
        return reservation

    def test_stale_picker_blocks_occupied_slot_then_releases_and_restores_original_price(self):
        row = self.api.get(self.url).data['data']['reservations'][0]
        self.assertTrue(row['can_restore_designated_coach'])
        blocker = self.occupy()
        denied = self.restore()
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertEqual(denied.data['reason_codes'], ['schedule_conflict'])
        self.assert_unchanged()
        blocker.delete()

        response = self.restore()
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        restored, = data['reservations']
        self.assertEqual(restored['preferred_coach_id'], self.coach.pk)
        self.assertTrue(restored['is_preferred_coach'])
        self.assertFalse(restored.get('can_restore_designated_coach', False))
        self.assertEqual(restored['status'], 'manually_assigned')
        self.assertEqual(len(data['revisions']), 1)
        self.booking.refresh_from_db()
        self.reservation.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertTrue(self.booking.is_scheduled)
        self.assertEqual(self.reservation.total_fee, 10321)
        self.assertEqual(self.reservation.payment_amount, 10009)
        self.assertEqual(self.reservation.coach_fee, 500)
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertGreater(self.payment.expires_at, timezone.now())
        self.assertEqual(self.restore().status_code, 409)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 1)

    def test_passive_coach_keeps_payment_closed(self):
        self.coach.availability_status = 'passive'
        self.coach.save(update_fields=['availability_status'])
        result = self.restore()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['data']['reservations'][0]['status'], 'pending_coach_confirmation')
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.expires_at)

    def test_paid_order_retains_original_payment(self):
        self.payment.status = 'paid'
        self.payment.save(update_fields=['status'])
        self.assertEqual(self.restore().status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'paid')
        self.assertEqual(self.group.payments.live().count(), 1)

    def test_import_uses_original_designation_from_creation_revision(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(
            preferred_coach=None, status='manual_assignment_needed',
        )
        self.assertEqual(self.restore().status_code, 409)
        OrderRevision.objects.create(
            group=self.group, version=1, change_type='create', snapshot={'import_manual_assignments': {
                str(self.booking.pk): {'requested_coach_id': self.coach.pk, 'designated': True, 'reason': '時段已占用'},
            }},
        )
        self.assertTrue(self.api.get(self.url).data['data']['reservations'][0]['can_restore_designated_coach'])
        response = self.restore()
        self.assertEqual(response.status_code, 200, response.data)
        restored, = response.data['data']['reservations']
        self.assertEqual(restored['preferred_coach_id'], self.coach.pk)
        self.assertTrue(restored['is_preferred_coach'])
        self.assertNotIn('import_designation', restored)

    def test_checks_original_started_payment_leave_and_staff_hold(self):
        self.assertEqual(self.restore(self.coach.pk + 1).status_code, 409)
        day = self.booking.date
        Booking.objects.filter(pk=self.booking.pk).update(date=day - timedelta(days=5))
        self.assertEqual(self.restore().status_code, 409)
        Booking.objects.filter(pk=self.booking.pk).update(date=day)
        self.payment.expires_at = timezone.now() - timedelta(seconds=1)
        self.payment.save(update_fields=['expires_at'])
        self.assertEqual(self.restore().status_code, 409)
        self.payment.expires_at = None
        self.payment.save(update_fields=['expires_at'])

        leave = CoachLeaveRequest.objects.create(coach=self.coach, start_date=day, end_date=day, status='approved')
        self.assertEqual(self.restore().data['reason_codes'], ['on_leave'])
        leave.delete()
        self.coach.languages = ['en']
        self.coach.save(update_fields=['languages'])
        self.assertEqual(self.restore().data['reason_codes'], ['missing_language'])
        self.coach.languages = ['zh']
        self.coach.save(update_fields=['languages'])

        until = timezone.now() + timedelta(hours=1)
        link = StaffBookingLink.objects.create(
            client=self.tenant, campus=self.campus, expires_at=until, created_by=User.objects.get(username='hq'),
            cart_snapshot=[{'coach': self.coach.pk, 'resort': self.resort.name, 'courses': [{
                'courseTemplateId': self.template.pk, 'date': day.isoformat(),
                'timeSlotStart': '09:00', 'timeSlotEnd': '13:00',
            }]}],
        )
        StaffLinkCapacityHold.objects.create(
            client=self.tenant, staff_link=link, course_template=self.template, resort=self.resort, date=day,
            start_time=self.booking.start_time, end_time=self.booking.end_time, expires_at=until,
        )
        self.assertEqual(self.restore().data['reason_codes'], ['staff_link_hold'])
        self.assert_unchanged()

    def test_only_post_with_csrf_and_scoped_scheduling_permissions(self):
        self.assertEqual(self.api.get(self.action).status_code, 405)
        self.assertEqual(self.api.put(self.action).status_code, 405)
        csrf_api = APIClient(enforce_csrf_checks=True)
        self.assertTrue(csrf_api.login(username='hq', password='test-password'))
        self.assertEqual(csrf_api.post(self.action, {'coach_id': self.coach.pk}, format='json').status_code, 403)
        response = self.restore(HTTP_X_CAMPUS_ID=str(self.other_campus.pk))
        self.assertEqual(response.status_code, 404, response.data)
        viewer = User.objects.create_user('viewer')
        TenantStaffMembership.objects.create(client=self.tenant, user=viewer, role='campus_manager', is_manager=True)
        self.api.force_authenticate(viewer)
        self.assertEqual(self.restore().status_code, 403)
        self.assert_unchanged()

    def test_restore_checks_employment_on_the_lesson_day(self):
        self.coach.employment_end = self.booking.date - timedelta(days=1)
        self.coach.save(update_fields=['employment_end'])
        denied = self.restore()
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertEqual(denied.data['reason_codes'], ['outside_employment'])
        self.assert_unchanged()
        self.coach.employment_end = None
        self.coach.save(update_fields=['employment_end'])
        restored = self.restore()
        self.assertEqual(restored.status_code, 200, restored.data)
