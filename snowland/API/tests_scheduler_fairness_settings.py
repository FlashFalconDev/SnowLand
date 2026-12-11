from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from rest_framework.test import APIClient

from API.tests_coach_workload import CoachWorkloadFixture
from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.models import Coach
from booking.models import Booking
from Control.models import TenantStaffMembership
from Resorts.models import Campus


class SchedulerFairnessSettingsApiTests(TestCase):
    url = '/api/admin/snowland/scheduler-fairness-settings/'

    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.campus = Campus.objects.create(client=self.tenant, name='測試校區', code='qa')
        self.module = ModuleInfo.objects.create(module_sid='booking', module_name='預約')
        self.hq = self.actor('fair-hq', role='hq_admin')

    def actor(self, username, *, role, permissions=None, all_campuses=None):
        user = User.objects.create_user(username, email=f'{username}@example.test')
        membership = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, is_manager=True, role=role, admin_permissions=permissions,
            all_campuses=(role == 'hq_admin') if all_campuses is None else all_campuses,
        )
        if not membership.all_campuses:
            membership.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(user)
        return api

    def stored(self):
        return ModuleSetting.objects.get(client=self.tenant, module=self.module).settings

    @patch('API.scheduler_fairness_settings.timezone.localdate', return_value=date(2027, 10, 1))
    def test_defaults_and_save(self, _today):
        response = self.hq.get(self.url)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual((data['season_start'], data['season_end'], data['band_hours']), ('11-01', '04-30', 2))
        self.assertIsNone(data['current_season'])  # 10/1 is outside the default season.
        ModuleSetting.objects.create(client=self.tenant, module=self.module, settings={'order_import_enabled': False})
        response = self.hq.put(self.url, {'season_start': '09-15', 'season_end': '05-15', 'band_hours': 1.5},
                               format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['current_season'], {'start': '2027-09-15', 'end': '2028-05-15'})
        self.assertEqual(self.stored(), {
            'order_import_enabled': False, 'scheduler_season_start': '09-15', 'scheduler_season_end': '05-15',
            'scheduler_fairness_band_hours': 1.5,
        })

    def test_creates_the_booking_setting_row_when_missing(self):
        response = self.hq.put(self.url, {'season_start': '11-01', 'season_end': '04-30', 'band_hours': 3},
                               format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.stored()['scheduler_fairness_band_hours'], 3)

    def test_rejects_bad_formats_without_saving(self):
        valid = {'season_start': '11-01', 'season_end': '04-30', 'band_hours': 2}
        cases = [
            {**valid, 'season_start': '11/01'}, {**valid, 'season_start': '2-29'}, {**valid, 'season_end': '02-29'},
            {**valid, 'season_end': '13-01'}, {**valid, 'season_end': '11-01'}, {**valid, 'band_hours': -1},
            {**valid, 'band_hours': 0.25}, {**valid, 'band_hours': 25}, {**valid, 'band_hours': '2'},
            {**valid, 'band_hours': True}, {'season_start': '11-01', 'season_end': '04-30'},
            {**valid, 'extra': 1}, [],
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                response = self.hq.put(self.url, payload, format='json')
                self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(ModuleSetting.objects.exists())

    def test_inactive_booking_module_is_rejected(self):
        ModuleSetting.objects.create(client=self.tenant, module=self.module, is_active=False)
        response = self.hq.put(self.url, {'season_start': '11-01', 'season_end': '04-30', 'band_hours': 2},
                               format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_only_headquarters_can_read_or_change(self):
        actors = {
            'campus_manager': self.actor('fair-campus', role='campus_manager', permissions=['coach_directory']),
            'campus_scoped_hq': self.actor('fair-scoped', role='hq_admin', all_campuses=False),
            'no_coach_permission': self.actor('fair-noperm', role='hq_admin', permissions=['order_view']),
        }
        for name, api in actors.items():
            with self.subTest(actor=name):
                self.assertEqual(api.get(self.url).status_code, 403)
                response = api.put(self.url, {'season_start': '11-01', 'season_end': '04-30', 'band_hours': 2},
                                   format='json')
                self.assertEqual(response.status_code, 403)
        self.assertFalse(ModuleSetting.objects.exists())


class CoachFairnessFieldsApiTests(CoachWorkloadFixture):
    def coach_url(self, coach):
        return f'/api/admin/snowland/coaches/{coach.pk}/'

    def test_hour_ratio_and_snowboard_share_round_trip(self):
        response = self.api.patch(self.coach_url(self.coach), {'hour_ratio': '1.10', 'snowboard_share_pct': 60},
                                  format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['data']['hour_ratio'], response.data['data']['snowboard_share_pct']),
                         ('1.10', 60))
        self.coach.refresh_from_db()
        self.assertEqual((self.coach.hour_ratio, self.coach.snowboard_share_pct), (Decimal('1.10'), 60))
        response = self.api.patch(self.coach_url(self.coach), {'snowboard_share_pct': None}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.coach.refresh_from_db()
        self.assertIsNone(self.coach.snowboard_share_pct)
        for payload in ({'hour_ratio': '0'}, {'hour_ratio': '0.05'}, {'hour_ratio': '5.01'}, {'hour_ratio': '1.234'},
                        {'snowboard_share_pct': 101}, {'snowboard_share_pct': -1}):
            with self.subTest(payload=payload):
                self.assertEqual(self.api.patch(self.coach_url(self.coach), payload, format='json').status_code, 400)
        self.coach.refresh_from_db()
        self.assertEqual(self.coach.hour_ratio, Decimal('1.10'))

    def test_new_coach_defaults(self):
        coach = Coach.objects.create(client=self.client_tenant, name='QA 新教練')
        self.assertEqual((coach.hour_ratio, coach.snowboard_share_pct), (Decimal('1.00'), None))


class CoachWorkloadSeasonTests(CoachWorkloadFixture):
    def test_report_shows_the_season_total_used_by_scheduling(self):
        day = date(2028, 1, 10)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=date(2026, 6, 1))  # Off-season.
        Coach.objects.filter(pk=self.coach.pk).update(hour_ratio=Decimal('2.00'))
        self.add_lesson(day=day, starts=9, ends=12)
        # Outside the report range, still in the season and in another campus: counted.
        self.add_lesson(day=date(2028, 2, 10), campus=self.second_campus, starts=9, ends=13)
        self.add_lesson(day=day, starts=14, ends=18, payment='expired')  # Excluded like the report.
        self.add_lesson(day=date(2027, 4, 1), starts=9, ends=17)  # Previous season.
        with patch('API.coach_workload.timezone.localdate', return_value=day):
            data = self.get_report(start=day.isoformat(), end=day.isoformat())
        self.assertEqual(data['scheduling_season'], {'start': '2027-11-01', 'end': '2028-04-30', 'band_hours': 2})
        row = next(item for item in data['coaches'] if item['id'] == self.coach.pk)
        settings = row['settings']
        self.assertEqual(row['assigned_seconds'], 3 * 3600)
        self.assertEqual(settings['hour_ratio'], '2.00')
        self.assertEqual(settings['season_seconds'], 7 * 3600)
        self.assertEqual(settings['season_adjusted_seconds'], 7 * 3600 // 2)
