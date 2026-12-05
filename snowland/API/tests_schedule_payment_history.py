from datetime import time,timedelta
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from API import tests_operations as fixtures
from Resorts.models import EquipmentAssistanceTimeSlot
from booking.models import Payment


class SchedulePaymentHistoryTests(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        profile=self.coach_user.userprofile;profile.is_coach=True;profile.save()
        self.hq=User.objects.create_superuser('schedule-hq',password='test-password')
        self.day=timezone.localdate()+timedelta(days=1)
        self.reservation.bookings.update(date=self.day)
        slot=EquipmentAssistanceTimeSlot.objects.create(resort=self.resort,label='QA協助',start_time=time(8),end_time=time(8,30),day_type='same_day')
        self.reservation.equipment='purchaseAssistanceTime';self.reservation.equipment_assistance_time_slot=slot;self.reservation.save()
        self.old=Payment.objects.create(reservation_group=self.group,status='paid')
        self.latest=Payment.objects.create(reservation_group=self.group,status='refunded')
        self.api=APIClient()

    def assert_views(self,visible):
        self.api.force_authenticate(self.coach_user)
        for path in ('coach/my-courses/','coach/my-calendar/'):
            response=self.api.get('/api/admin/snowland/'+path)
            self.assertEqual(response.status_code,200,response.data)
            self.assertEqual(bool(response.data['data']['list']),visible,(path,self.latest.status))
        self.api.force_authenticate(self.hq)
        response=self.api.get('/api/admin/snowland/bookings/',{'start':str(self.day),'end':str(self.day)})
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(bool(response.data['data']['list']),visible)
        self.assertEqual(response.data['data']['daily_summary'][0]['booked_coaches'],int(visible))

    def test_latest_state_not_any_old_paid_attempt_controls_schedule(self):
        for state in ('refunded','expired','unpaid','pending','paid'):
            with self.subTest(state=state):
                self.latest.status=state;self.latest.save()
                self.assert_views(state in ('pending','paid'))

    def test_same_timestamp_breaks_ties_by_newest_payment_id(self):
        timestamp=timezone.now()
        Payment.objects.filter(pk__in=[self.old.pk,self.latest.pk]).update(created_at=timestamp)
        self.assert_views(False)
        self.old.status='refunded';self.old.save()
        self.latest.status='paid';self.latest.save()
        self.assert_views(True)

    def test_no_payment_never_becomes_a_visible_scheduled_course(self):
        self.group.payments.all().delete()
        self.assert_views(False)

    def test_archived_latest_payment_and_order_are_excluded_from_calendars(self):
        Payment.all_objects.filter(pk=self.latest.pk).update(is_deleted=True)
        self.assert_views(True)
        self.group.is_deleted = True
        self.group.save(update_fields=['is_deleted'])
        self.assert_views(False)

    def test_unassigned_courses_are_visible_to_staff_without_occupying_a_coach(self):
        self.reservation.preferred_coach = None
        self.api.force_authenticate(self.hq)
        url = '/api/admin/snowland/bookings/'
        params = {'start': str(self.day), 'end': str(self.day)}
        for status in ('created', 'manual_assignment_needed', 'auto_assignment_failed', 'pending_coach_confirmation'):
            self.reservation.status = status
            self.reservation.save(update_fields=['preferred_coach', 'status'])
            for payment_status in ('unpaid', 'pending', 'paid', 'expired', 'refunded'):
                with self.subTest(status=status, payment=payment_status):
                    self.latest.status = payment_status
                    self.latest.save(update_fields=['status'])
                    response = self.api.get(url, params)
                    self.assertEqual(response.status_code, 200)
                    data = response.data['data']
                    if payment_status in ('unpaid', 'pending', 'paid'):
                        self.assertTrue(data['list'])
                        self.assertTrue(all(row['coach_id'] is None for row in data['list']))
                    else:
                        self.assertEqual(data['list'], [])
                    self.assertEqual(data['daily_summary'][0]['booked_coaches'], 0)
        self.reservation.status = 'cancelled'
        self.reservation.save(update_fields=['status'])
        self.latest.status = 'paid'
        self.latest.save(update_fields=['status'])
        self.assertEqual(self.api.get(url, params).data['data']['list'], [])

    def test_preferred_coach_pending_assignment_is_visible_without_coach_occupancy(self):
        self.api.force_authenticate(self.hq)
        url = '/api/admin/snowland/bookings/'
        params = {'start': str(self.day), 'end': str(self.day)}
        self.reservation.is_preferred_coach = True
        self.reservation.bookings.update(is_scheduled=True)
        for status in ('created', 'manual_assignment_needed', 'auto_assignment_failed'):
            self.reservation.status = status
            self.reservation.save(update_fields=['is_preferred_coach', 'status'])
            for payment_status in ('unpaid', 'pending', 'paid', 'expired', 'refunded'):
                with self.subTest(status=status, payment=payment_status):
                    self.latest.status = payment_status
                    self.latest.save(update_fields=['status'])
                    response = self.api.get(url, params)
                    self.assertEqual(response.status_code, 200)
                    data = response.data['data']
                    if payment_status in ('expired', 'refunded'):
                        self.assertEqual(data['list'], [])
                    else:
                        self.assertEqual(len(data['list']), self.reservation.bookings.count())
                        for row in data['list']:
                            self.assertEqual(row['event_type'], 'course')
                            self.assertEqual(row['status'], status)
                            self.assertIsNone(row['coach_id'])
                            self.assertEqual(row['coach_name'], '')
                            self.assertFalse(row['is_scheduled'])
                            self.assertTrue(row['preferred_coach_unassigned'])
                            self.assertEqual(row['is_unpaid'], payment_status == 'unpaid')
                    self.assertEqual(data['daily_summary'][0]['booked_coaches'], 0)
