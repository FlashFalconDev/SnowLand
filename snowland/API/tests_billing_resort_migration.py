from django.db import connection
from django.test import TestCase


class BillingResortColumnDefaultTests(TestCase):
    """Rolling deploys: the old app version INSERTs reservations without the new columns, so the DB must default them."""

    def test_new_not_null_column_keeps_a_database_default(self):
        if connection.vendor != 'mysql':
            self.skipTest('column defaults are checked on MySQL')
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COLUMN_DEFAULT, IS_NULLABLE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'booking_reservation' "
                "AND COLUMN_NAME = 'billing_resort_fixed'")
            default, nullable = cursor.fetchone()
        self.assertEqual(nullable, 'NO')
        self.assertIsNotNone(default)
        self.assertEqual(str(default), '0')
