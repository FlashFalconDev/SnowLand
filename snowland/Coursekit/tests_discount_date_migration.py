from unittest import skipUnless

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from Client.models import Client
from Coursekit.models import CourseType, DiscountCode


@skipUnless(not settings.MIGRATION_MODULES, 'requires the real migration graph')
class DiscountDateMigrationTests(TransactionTestCase):
    def test_fresh_schema_and_upgrade_from_admin_display_order(self):
        sorting = ('Coursekit', '0022_coursetype_admin_display_order')
        discount_dates = ('Coursekit', '0022_discountcode_lesson_date_ranges')
        merge = ('Coursekit', '0023_merge_discount_dates_and_course_type_order')
        applied = MigrationRecorder(connection).applied_migrations()
        self.assertTrue({sorting, discount_dates, merge}.issubset(applied))
        client = Client.objects.create(name='Migration test school', internal_code='migration-test')

        try:
            executor = MigrationExecutor(connection)
            executor.migrate([('Coursekit', '0021_order_usage_rollups')])
            executor = MigrationExecutor(connection)
            executor.migrate([sorting])
            applied = MigrationRecorder(connection).applied_migrations()
            self.assertIn(sorting, applied)
            self.assertNotIn(discount_dates, applied)
            self.assertNotIn(merge, applied)

            old_apps = executor.loader.project_state([sorting]).apps
            category = old_apps.get_model('Coursekit', 'CourseCategory').objects.create(
                client_id=client.pk, name='Ski',
            )
            course_type = old_apps.get_model('Coursekit', 'CourseType').objects.create(
                category_id=category.pk, name='Private lesson', admin_display_order=7,
            )
            discount = old_apps.get_model('Coursekit', 'DiscountCode').objects.create(
                client_id=client.pk, code='MIGRATION-TEST',
            )
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())

        applied = MigrationRecorder(connection).applied_migrations()
        self.assertTrue({sorting, discount_dates, merge}.issubset(applied))
        self.assertEqual(CourseType.objects.get(pk=course_type.pk).admin_display_order, 7)
        self.assertIsNone(DiscountCode.objects.get(pk=discount.pk).lesson_date_ranges)
        print(f'{self.id()} passed with {connection.vendor}')
