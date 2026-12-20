from datetime import time
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock

from django.db import connection, migrations
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from booking.models import Booking, LessonMemberOrigin, MemberDetail, OrderRevision, Reservation, ReservationGroup


migration = import_module('booking.migrations.0061_lesson_member_origin')


class LessonMemberOriginMigrationTests(SimpleTestCase):
    def test_reverse_guard_is_last_and_forward_is_noop(self):
        create, guard = migration.Migration.operations
        self.assertIsInstance(create, migrations.CreateModel)
        self.assertEqual(create.name, 'LessonMemberOrigin')
        self.assertIsInstance(guard, migrations.RunPython)
        self.assertIs(guard.code, migrations.RunPython.noop)
        self.assertIs(guard.reverse_code, migration.protect_lesson_member_origins)

    def test_guard_uses_historical_model_and_connection_alias(self):
        editor = SimpleNamespace(connection=SimpleNamespace(alias='other'))
        for has_origins in (False, True):
            with self.subTest(has_origins=has_origins):
                apps = Mock()
                manager = apps.get_model.return_value.objects
                queryset = manager.using.return_value
                queryset.exists.return_value = has_origins

                if has_origins:
                    with self.assertRaisesRegex(IrreversibleError, 'LessonMemberOrigin records exist'):
                        migration.protect_lesson_member_origins(apps, editor)
                else:
                    self.assertIsNone(migration.protect_lesson_member_origins(apps, editor))

                apps.get_model.assert_called_once_with('booking', 'LessonMemberOrigin')
                manager.using.assert_called_once_with('other')
                queryset.exists.assert_called_once_with()


class LessonMemberOriginMigrationDataTests(TestCase):
    @override_settings(MIGRATION_MODULES={})
    def test_guard_preserves_empty_and_populated_table(self):
        loader = MigrationLoader(None)
        apps = loader.project_state([('booking', '0061_lesson_member_origin')]).apps
        editor = SimpleNamespace(connection=connection)

        self.assertFalse(LessonMemberOrigin.objects.exists())
        with self.assertNumQueries(1) as queries:
            self.assertIsNone(migration.protect_lesson_member_origins(apps, editor))
        self.assertTrue(queries.captured_queries[0]['sql'].startswith('SELECT'))
        self.assertFalse(LessonMemberOrigin.objects.exists())

        group = ReservationGroup.objects.create()
        reservation = Reservation.objects.create(group=group)
        booking = Booking.objects.create(reservation=reservation, date=timezone.localdate(),
                                         start_time=time(9), end_time=time(13))
        member = MemberDetail.objects.create(reservation=reservation)
        revision = OrderRevision.objects.create(group=group, version=1)
        LessonMemberOrigin.objects.create(revision=revision, booking=booking, logical_member=member,
                                         original_member=member, original_reservation=reservation,
                                         evidence_kind='learner_profile')
        before = list(LessonMemberOrigin.objects.values())
        self.assertEqual(len(before), 1)

        with self.assertNumQueries(1) as queries:
            with self.assertRaisesRegex(IrreversibleError, 'LessonMemberOrigin records exist'):
                migration.protect_lesson_member_origins(apps, editor)
        self.assertTrue(queries.captured_queries[0]['sql'].startswith('SELECT'))
        self.assertEqual(list(LessonMemberOrigin.objects.values()), before)
