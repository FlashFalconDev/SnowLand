import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client
from Coach.vehicle_models import Vehicle, VehicleTrip
from Coach.vehicle_payroll import JAPAN_TIME
from Control.models import TenantStaffMembership
from Resorts.models import Campus, Resorts

from .tests_vehicles import vehicle_fixture


class VehicleScheduleEditTests(TestCase):
    url = '/api/admin/qa-vehicles/vehicles/'
    personal = '/api/admin/qa-vehicles/coach/vehicles/'
    other_url = '/api/admin/qa-fleet-other/vehicles/'

    @classmethod
    def setUpTestData(cls):
        cls.tenant, cls.campus, cls.west, cls.resort, cls.exempt, coaches, cls.manager, cls.admin = vehicle_fixture()
        cls.driver, cls.rider, cls.west_coach = coaches
        cls.original = Vehicle.objects.create(campus=cls.campus, name='QA Original', plate='QA-01')
        cls.spare = Vehicle.objects.create(campus=cls.west, name='QA Shared', plate='QA-02')
        cls.spare.shared_campuses.add(cls.campus)
        cls.new_resort = Resorts.objects.create(client=cls.tenant, name='QA-Resort', display_name='QA 新雪場')
        cls.campus.resorts.add(cls.new_resort)
        cls.finance = User.objects.create_user('qa-finance-only')
        finance = TenantStaffMembership.objects.create(
            client=cls.tenant, user=cls.finance, is_manager=True, role='assistant', admin_permissions=['vehicle_finance'],
        )
        finance.campuses.add(cls.campus)
        other = Client.objects.create(name='QA Other Fleet', internal_code='qa-fleet-other')
        cls.foreign_campus = Campus.objects.create(client=other, name='QA 外部校區', code='other')
        cls.foreign_vehicle = Vehicle.objects.create(campus=cls.foreign_campus, name='QA External', plate='QA-03')
        cls.foreign_resort = Resorts.objects.create(client=other, name='QA-External', display_name='QA 外部雪場')
        cls.start = timezone.localtime(timezone.now(), JAPAN_TIME).replace(microsecond=0) + timedelta(days=2)
        cls.end = cls.start + timedelta(hours=3)

    def setUp(self):
        self.api = APIClient()

    def trip(self, **fields):
        return VehicleTrip.objects.create(**{
            'campus': self.campus, 'driver': self.driver, 'vehicle': self.original, 'resort': self.resort,
            'starts_at': self.start, 'ends_at': self.end, 'purpose': 'lesson', 'status': 'approved',
            'approved_by': self.admin, **fields,
        })

    def payload(self, trip, user=None, url=None):
        self.api.force_authenticate(user or self.manager)
        response = self.api.get(url or self.url)
        self.assertEqual(response.status_code, 200, response.data)
        return next(row for row in response.json()['data']['trips'] if row['id'] == trip.pk)

    def edit(self, trip, *, user=None, url=None, expected=200, **fields):
        self.api.force_authenticate(user or self.manager)
        response = self.api.post(url or self.url, {
            'action': 'edit_schedule', 'trip': trip.pk, 'expected_updated_at': trip.updated_at.isoformat(), **fields,
        }, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.json()

    def audit(self, trip):
        return LogEntry.objects.filter(content_type=ContentType.objects.get_for_model(VehicleTrip), object_id=str(trip.pk))

    def test_edit_approved_preserves_approval_and_records_before_and_after(self):
        trip = self.trip(note='QA 原備註')
        trip.participants.add(self.rider)
        current = self.payload(trip)
        start, end = self.start + timedelta(hours=2), self.end + timedelta(hours=2)
        result = self.edit(trip, vehicle=self.spare.pk, resort=self.new_resort.pk,
                           starts_at=start.isoformat(), ends_at=end.isoformat(),
                           expected_updated_at=current['schedule_edit']['updated_at'])['data']
        self.assertEqual((result['vehicle'], result['status'], result['resort']),
                         (self.spare.pk, 'approved', self.new_resort.display_name))
        trip.refresh_from_db()
        self.assertEqual((trip.approved_by, trip.driver, trip.note), (self.admin, self.driver, 'QA 原備註'))
        self.assertEqual(list(trip.participants.all()), [self.rider])
        self.assertEqual((trip.starts_at, trip.ends_at), (start, end))
        entry = self.audit(trip).get()
        self.assertEqual((entry.user, entry.action_flag), (self.manager, CHANGE))
        self.assertIsNotNone(entry.action_time)
        self.assertEqual(json.loads(entry.change_message), {
            'action': 'edit_schedule',
            'old': {'vehicle': self.original.pk, 'resort': self.resort.pk,
                    'starts_at': self.start.isoformat(), 'ends_at': self.end.isoformat()},
            'new': {'vehicle': self.spare.pk, 'resort': self.new_resort.pk,
                    'starts_at': start.isoformat(), 'ends_at': end.isoformat()},
        })
        self.assertEqual(self.payload(trip, user=self.driver.user, url=self.personal)['vehicle'], self.spare.pk)
        self.assertNotIn('schedule_edit', self.payload(trip, user=self.driver.user, url=self.personal))

    def test_pending_can_save_vehicle_and_must_recheck_conflicts_on_approval(self):
        trip = self.trip(status='pending', vehicle=None, approved_by=None)
        edited = self.edit(trip, vehicle=self.spare.pk)['data']
        self.assertEqual((edited['vehicle'], edited['status']), (self.spare.pk, 'pending'))
        trip.refresh_from_db()
        self.assertIsNone(trip.approved_by)
        self.assertEqual(self.audit(trip).count(), 1)
        personal = self.payload(trip, user=self.driver.user, url=self.personal)
        self.assertEqual((personal['status'], personal['vehicle'], personal['vehicle_name']), ('pending', None, ''))
        self.assertNotIn('updated_at', personal)
        self.api.force_authenticate(self.manager)
        occupied = self.trip(vehicle=self.spare)
        approval = {'action': 'approve', 'trip': trip.pk, 'vehicle': self.spare.pk,
                    'expected_updated_at': edited['updated_at']}
        response = self.api.post(self.url, approval, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('占用', str(response.data))
        occupied.status = 'rejected'
        occupied.save(update_fields=['status'])
        response = self.api.post(self.url, approval, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.json()['data']['status'], 'approved')
        self.assertEqual(self.payload(trip, user=self.driver.user, url=self.personal)['vehicle'], self.spare.pk)

        rejected = self.trip(status='pending', vehicle=None, approved_by=None)
        self.edit(rejected, vehicle=self.original.pk)
        response = self.api.post(self.url, {'action': 'reject', 'trip': rejected.pk, 'note': 'QA 退回'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        personal = self.payload(rejected, user=self.driver.user, url=self.personal)
        self.assertEqual((personal['status'], personal['vehicle']), ('rejected', None))
        self.assertTrue(self.audit(rejected).exists())

    def test_stale_or_missing_approval_version_cannot_replace_saved_vehicle(self):
        trip = self.trip(status='pending', approved_by=None)
        previous = self.payload(trip)
        edited = self.edit(trip, user=self.admin, vehicle=self.spare.pk)['data']
        self.api.force_authenticate(self.manager)
        approval = {'action': 'approve', 'trip': trip.pk, 'vehicle': self.original.pk}

        for payload in ({**approval, 'expected_updated_at': previous['updated_at']}, approval):
            with self.subTest(payload=payload):
                response = self.api.post(self.url, payload, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('重新載入', str(response.data))
                trip.refresh_from_db()
                self.assertEqual((trip.status, trip.vehicle_id, trip.approved_by_id),
                                 ('pending', self.spare.pk, None))

        current = self.payload(trip)
        self.assertEqual(current['updated_at'], edited['schedule_edit']['updated_at'])
        response = self.api.post(self.url, {
            **approval, 'vehicle': current['vehicle'], 'expected_updated_at': current['updated_at'],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.json()['data']['status'], response.json()['data']['vehicle']),
                         ('approved', self.spare.pk))

    def test_same_vehicle_ignores_own_booking_and_rejects_overlapping_other_booking(self):
        trip = self.trip()
        self.trip(starts_at=self.end, ends_at=self.end + timedelta(hours=2))
        self.edit(trip, starts_at=(self.start + timedelta(minutes=20)).isoformat())
        trip.refresh_from_db()
        error = self.edit(trip, ends_at=(self.end + timedelta(minutes=1)).isoformat(), expected=400)
        self.assertIn('課程用車占用', str(error))
        trip.refresh_from_db()
        self.assertEqual(trip.ends_at, self.end)
        self.assertEqual(self.audit(trip).count(), 1)

    def test_conflict_with_other_campus_explains_without_details(self):
        trip = self.trip()
        self.trip(campus=self.west, driver=self.west_coach, vehicle=self.spare, purpose='private')
        error = self.edit(trip, vehicle=self.spare.pk, expected=400)
        self.assertIn('其他校區的行程', str(error))
        self.assertNotIn('私用', str(error))
        self.assertFalse(self.audit(trip).exists())

    def test_write_requires_review_scope_for_both_trip_and_selected_resources(self):
        trip = self.trip()
        self.assertNotIn('schedule_edit', self.payload(trip, user=self.finance))
        self.edit(trip, vehicle=self.spare.pk, user=self.finance, expected=403)
        self.edit(trip, vehicle=self.spare.pk, user=self.driver.user, expected=403)
        self.edit(trip, vehicle=self.spare.pk, user=self.driver.user, url=self.personal, expected=400)
        self.edit(trip, vehicle=self.spare.pk, url=self.other_url, expected=403)
        self.edit(trip, vehicle=self.spare.pk, user=self.admin, url=self.other_url, expected=404)
        self.edit(self.trip(campus=self.west, driver=self.west_coach), vehicle=self.spare.pk, expected=404)
        self.edit(trip, vehicle=self.foreign_vehicle.pk, expected=404)
        self.edit(trip, resort=self.foreign_resort.pk, expected=404)
        unshared = Vehicle.objects.create(campus=self.west, name='QA West only', plate='QA-04')
        self.edit(trip, vehicle=unshared.pk, user=self.admin, expected=400)
        trip.refresh_from_db()
        self.assertEqual(trip.vehicle, self.original)
        self.assertFalse(self.audit(trip).exists())

    def test_closed_departed_and_non_lesson_trips_cannot_be_edited(self):
        for fields in (
            {'status': 'driving'}, {'status': 'returned'}, {'status': 'reviewed'}, {'status': 'settled'},
            {'status': 'rejected'}, {'purpose': 'private'}, {'departed_at': self.start},
            {'starts_at': self.start - timedelta(days=4), 'ends_at': self.end - timedelta(days=4)},
        ):
            with self.subTest(fields=fields):
                trip = self.trip(**fields)
                self.assertNotIn('schedule_edit', self.payload(trip))
                self.edit(trip, vehicle=self.spare.pk, expected=400)
                self.assertFalse(self.audit(trip).exists())

    def test_invalid_times_exempt_resort_and_stale_edit_leave_original_data(self):
        trip = self.trip()
        self.edit(trip, ends_at=self.start.isoformat(), expected=400)
        self.edit(trip, starts_at=(self.start - timedelta(days=4)).isoformat(),
                  ends_at=(self.end - timedelta(days=4)).isoformat(), expected=400)
        self.edit(trip, resort=self.exempt.pk, expected=400)
        self.edit(trip, vehicle=self.original.pk)
        self.assertFalse(self.audit(trip).exists())
        self.edit(trip, vehicle=self.spare.pk)
        self.assertIn('重新載入', str(self.edit(trip, resort=self.new_resort.pk, expected=400)))
        trip.refresh_from_db()
        self.assertEqual((trip.vehicle, trip.resort, trip.ends_at), (self.spare, self.resort, self.end))
        self.assertEqual(self.audit(trip).count(), 1)

    def test_audit_failure_rolls_back_schedule(self):
        trip = self.trip()
        with patch('API.vehicle_views.LogEntry.objects.create', side_effect=RuntimeError('QA audit write failed')):
            with self.assertRaisesMessage(RuntimeError, 'QA audit write failed'):
                self.edit(trip, vehicle=self.spare.pk)
        trip.refresh_from_db()
        self.assertEqual(trip.vehicle, self.original)
        self.assertFalse(self.audit(trip).exists())
