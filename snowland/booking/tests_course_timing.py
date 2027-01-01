from datetime import datetime, date, time, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from Client.models import Client, ModuleInfo, ModuleSetting
from Resorts.models import Campus
from booking.course_timing import course_timezone, ended_sessions
from booking.models import Booking, Reservation, ReservationGroup


class CourseTimezoneTests(SimpleTestCase):
    def reservation(self, internal_code='snowland', resort_name='QA new resort'):
        client = SimpleNamespace(internal_code=internal_code)
        group = SimpleNamespace(client=client, campus_id=20)
        resort = SimpleNamespace(name=resort_name) if resort_name is not None else None
        return SimpleNamespace(group=group, resort=resort, resort_id=10 if resort is not None else None)

    def test_snowland_defaults_to_tokyo_with_renamed_new_or_missing_resort(self):
        for title in ('坎莫爾', 'Canmore Ski Village - Higashikawa（北海道）', 'QA new resort', None):
            with self.subTest(title=title):
                self.assertEqual(course_timezone(self.reservation(resort_name=title), {}).key, 'Asia/Tokyo')

    def test_resort_and_campus_id_overrides_take_precedence(self):
        reservation = self.reservation()
        places = {'resorts': {'10': 'America/Edmonton'}, 'campuses': {'20': 'America/Vancouver'}}
        self.assertEqual(course_timezone(reservation, places).key, 'America/Edmonton')
        self.assertEqual(course_timezone(self.reservation(resort_name=None), places).key, 'America/Vancouver')

    def test_bad_override_returns_the_school_default(self):
        for key in ('snowland', 'qa-other-school'):
            expected = 'Asia/Tokyo' if key == 'snowland' else 'Asia/Taipei'
            for invalid in ('Asia/Tokyoo', '/Asia/Tokyo', 'Asia', 'America', 9):
                with self.subTest(school=key, invalid=invalid):
                    places = {'resorts': {'10': invalid}, 'campuses': {'20': 'America/Vancouver'}}
                    self.assertEqual(course_timezone(self.reservation(key), places).key, expected)
                    campuses = {'campuses': {'20': invalid}}
                    self.assertEqual(course_timezone(self.reservation(key), campuses).key, expected)

    def test_other_schools_default_to_taipei(self):
        for title in ('坎莫爾', None):
            with self.subTest(title=title):
                self.assertEqual(course_timezone(self.reservation('qa-other-school', title), {}).key, 'Asia/Taipei')


class EndedSessionTests(TestCase):
    def test_custom_zone_uses_real_instants_during_the_repeated_hour(self):
        school = Client.objects.create(internal_code='snowland', name='QA School')
        campus = Campus.objects.create(client=school, name='QA Campus', code='qa')
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA Booking'})
        ModuleSetting.objects.create(client=school, module=module, settings={
            'course_timezones': {'campuses': {str(campus.pk): 'America/Vancouver'}},
        })
        reservation = Reservation.objects.create(group=ReservationGroup.objects.create(client=school, campus=campus))
        first = Booking.objects.create(reservation=reservation, date=date(2024, 11, 3),
                                       start_time=time(0, 45), end_time=time(1, 45))
        Booking.objects.create(reservation=reservation, date=date(2024, 11, 3),
                               start_time=time(0, 30), end_time=time(2))
        during_second_one_am = datetime(2024, 11, 3, 9, 5, tzinfo=timezone.utc)
        with patch('django.utils.timezone.now', return_value=during_second_one_am):
            self.assertEqual(list(ended_sessions(reservation.bookings.all(), school)), [first])
