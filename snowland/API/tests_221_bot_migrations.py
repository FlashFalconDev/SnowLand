from datetime import date, time
from unittest import skipUnless

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from Coach.models import PayrollStatement
from Coach.payroll_supplements import supplement_records
from booking.models import Booking


@skipUnless(not settings.MIGRATION_MODULES, 'requires the real migration graph')
class ExistingBotCompletionMigrationTests(TransactionTestCase):
    def test_existing_bot_keeps_legacy_evidence_and_backfills_only_known_orders(self):
        old = {('booking', '0071_payment_confirmation_template_db_defaults'), ('Coach', '0031_coach_employment_dates')}
        new = {('booking', '0072_booking_undivided_group'), ('Coach', '0032_payroll_supplement_awards')}
        executor = MigrationExecutor(connection)
        latest = set(executor.loader.graph.leaf_nodes())
        baseline = sorted((latest - new) | old)
        lesson_date = date(2027, 1, 5)
        try:
            apps = executor.migrate(baseline).apps
            school = apps.get_model('Client', 'Client').objects.create(internal_code='qa-migrate-221', name='QA')
            campus = apps.get_model('Resorts', 'Campus').objects.create(client_id=school.pk, code='qa', name='QA')
            coach = apps.get_model('Coach', 'Coach').objects.create(client_id=school.pk, name='QA coach')
            group = apps.get_model('booking', 'ReservationGroup').objects.create(client_id=school.pk, campus_id=campus.pk)
            reservation = apps.get_model('booking', 'Reservation').objects.create(group_id=group.pk)
            old_booking = apps.get_model('booking', 'Booking')
            lesson = old_booking.objects.create(
                reservation_id=reservation.pk, date=lesson_date, start_time=time(9), end_time=time(11),
                course_name='QA legacy', teaching_content='QA retained teaching content',
            )
            archived = old_booking.objects.create(
                reservation_id=reservation.pk, date=lesson_date, start_time=time(13), end_time=time(15),
                course_name='QA archived', is_deleted=True,
            )
            statement = apps.get_model('Coach', 'PayrollStatement').objects.create(
                coach_id=coach.pk, campus_id=campus.pk, period_start=lesson_date, period_end=lesson_date, status='paid',
            )
            for booking_id in (lesson.pk, archived.pk, 999_999):
                apps.get_model('Coach', 'PayrollCourseSupplement').objects.create(
                    source_statement_id=statement.pk, booking_id=booking_id, work_key=f'booking:{booking_id}',
                    amount=1_200, note='QA existing supplement', verified_by_id=999_999,
                )
            self.assertTrue(new.isdisjoint(MigrationRecorder(connection).applied_migrations()))
        finally:
            MigrationExecutor(connection).migrate(sorted(latest))

        self.assertTrue(new.issubset(MigrationRecorder(connection).applied_migrations()))
        restored = Booking.objects.get(pk=lesson.pk)
        self.assertEqual(restored.teaching_content, 'QA retained teaching content')
        self.assertIsNone(restored.undivided_group)
        records = supplement_records(PayrollStatement.objects.get(pk=statement.pk))
        self.assertEqual([row['source_order_id'] for row in records], [group.pk, group.pk, None])
        self.assertTrue(all(row['included_awards'] == [] and row['amount'] == 1_200 for row in records))
        self.assertEqual(records[0]['lesson'], {
            'date': lesson_date, 'start_time': time(9), 'name': 'QA legacy',
            'order_number': group.order_number or f'訂單 #{group.pk}',
        })
        self.assertEqual(records[1]['lesson']['name'], 'QA archived')
        self.assertIsNone(records[2]['lesson'])
        print(f'[221 migration] {self.id()} passed with {connection.vendor}')
