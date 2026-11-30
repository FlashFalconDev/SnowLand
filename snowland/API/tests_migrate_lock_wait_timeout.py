import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.db import OperationalError, connection, connections
from django.db.backends.signals import connection_created
from django.test import SimpleTestCase, TransactionTestCase

import migrate_with_lock_wait_timeout as migrate


BACKEND_ROOT = Path(__file__).resolve().parents[1]


class MigrateLockWaitTimeoutTests(SimpleTestCase):
    def setUp(self):
        self.default = MagicMock(alias="default", vendor="mysql", connection=None)
        self.cursor = self.default.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = (3,)
        self.enterContext(patch.object(migrate, "connections", {"default": self.default}))
        self.setup_django = self.enterContext(patch.object(migrate.django, "setup"))
        self.migrate_command = self.enterContext(patch.object(migrate, "call_command"))
        self.output = StringIO()
        self.errors = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.errors))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(migrate.TIMEOUT_ENV, None)

    def open_connection(self, db):
        connection_created.send(sender=type(db), connection=db)

    def assert_timeout_set(self, seconds):
        self.cursor.execute.assert_any_call(
            "SET SESSION lock_wait_timeout = "
            "CAST(LEAST(@@SESSION.lock_wait_timeout, %s) AS UNSIGNED)",
            [seconds],
        )
        self.cursor.execute.assert_any_call("SELECT @@SESSION.lock_wait_timeout")
        self.assertIn("lock_wait_timeout=3", self.output.getvalue())
        self.migrate_command.assert_called_once_with("migrate", interactive=False)

    def test_default_limit_applies_to_new_and_reopened_default_connections(self):
        self.setup_django.side_effect = lambda: self.open_connection(self.default)
        self.migrate_command.side_effect = lambda *args, **kwargs: self.open_connection(
            self.default
        )
        migrate.main()
        self.assert_timeout_set(10)
        self.assertEqual(self.cursor.execute.call_count, 4)
        self.open_connection(self.default)
        self.assertEqual(self.cursor.execute.call_count, 4)

    def test_custom_limit_applies_to_the_existing_default_connection(self):
        os.environ[migrate.TIMEOUT_ENV] = "15"
        self.default.connection = object()
        self.setup_django.side_effect = lambda: self.cursor.execute.assert_any_call(
            "SET SESSION lock_wait_timeout = "
            "CAST(LEAST(@@SESSION.lock_wait_timeout, %s) AS UNSIGNED)",
            [15],
        )
        migrate.main()
        self.assert_timeout_set(15)

    def test_invalid_values_fail_before_setup(self):
        for value in ("", "0", "-1", "1.5", "1_0", "abc", "31536001"):
            with self.subTest(value=value), patch.dict(os.environ, {migrate.TIMEOUT_ENV: value}):
                with self.assertRaisesRegex(SystemExit, migrate.TIMEOUT_ENV) as error:
                    migrate.main()
                self.assertNotEqual(error.exception.code, 0)
        self.setup_django.assert_not_called()
        self.migrate_command.assert_not_called()

    def test_ignores_sqlite_and_non_default_mysql(self):
        self.default.vendor = "sqlite"
        replica = MagicMock(alias="replica", vendor="mysql")

        def open_connections():
            self.open_connection(self.default)
            self.open_connection(replica)

        self.setup_django.side_effect = open_connections
        migrate.main()
        self.default.cursor.assert_not_called()
        replica.cursor.assert_not_called()
        self.migrate_command.assert_called_once_with("migrate", interactive=False)

    def test_mysql_errno_1205_from_error_or_cause_exits_with_marker(self):
        raw = OperationalError(1205, "lock wait")
        wrapped = OperationalError("wrapped MySQL error")
        wrapped.__cause__ = raw
        for error in (raw, wrapped):
            with self.subTest(error=error):
                def fail_after_progress(*args, **kwargs):
                    print("  Applying migration...", end="")
                    raise error

                self.migrate_command.side_effect = fail_after_progress
                with self.assertRaises(SystemExit) as exit_info:
                    migrate.main()
                self.assertEqual(exit_info.exception.code, 75)
        self.assertEqual(
            self.output.getvalue().splitlines(),
            ["  Applying migration...", migrate.TIMEOUT_MARKER] * 2,
        )
        self.assertEqual(self.errors.getvalue().splitlines(), [migrate.TIMEOUT_MARKER] * 2)

    def test_other_errors_propagate_unchanged(self):
        error = OperationalError(1213, "deadlock")
        self.migrate_command.side_effect = error
        with self.assertRaises(OperationalError) as raised:
            migrate.main()
        self.assertIs(raised.exception, error)
        self.assertNotIn(migrate.TIMEOUT_MARKER, self.output.getvalue())
        self.assertNotIn(migrate.TIMEOUT_MARKER, self.errors.getvalue())

    def test_cli_exit_codes(self):
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": "snowland.test_settings"}
        for value, expected in (("10", 0), ("0", 1)):
            with self.subTest(value=value):
                result = subprocess.run(
                    [sys.executable, str(BACKEND_ROOT / "migrate_with_lock_wait_timeout.py")],
                    cwd=BACKEND_ROOT,
                    env={**env, migrate.TIMEOUT_ENV: value},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn(migrate.TIMEOUT_ENV, result.stderr)

    def test_eb_hook_runs_the_script_only_on_the_leader(self):
        path = BACKEND_ROOT / ".ebextensions" / "02_migrate.config"
        self.assertIn(
            '  01_migrate:\n'
            '    command: "source /var/app/venv/*/bin/activate && python migrate_with_lock_wait_timeout.py"\n'
            '    leader_only: true\n',
            path.read_text(encoding="utf-8"),
        )


@skipUnless(connection.vendor == "mysql", "Requires MySQL metadata locks")
class MySQLMigrateLockWaitTimeoutTests(TransactionTestCase):
    def test_metadata_lock_wait_uses_session_cap_and_exits_with_marker(self):
        table = "test_migrate_lock_wait_timeout"
        db = connections["default"]
        with db.cursor() as cursor:
            cursor.execute(f"CREATE TABLE `{table}` (id INT PRIMARY KEY) ENGINE=InnoDB")
            cursor.execute("SELECT @@SESSION.lock_wait_timeout")
            original_timeout = cursor.fetchone()[0]
            cursor.execute("SET SESSION lock_wait_timeout = 5")

        blocker = db.copy()
        try:
            blocker.set_autocommit(False)
            with blocker.cursor() as cursor:
                cursor.execute(f"SELECT id FROM `{table}`")

            def migrate_under_lock(*args, **kwargs):
                with db.cursor() as cursor:
                    cursor.execute("SELECT @@SESSION.lock_wait_timeout")
                    self.assertEqual(cursor.fetchone()[0], 1)
                    with self.assertRaises(OperationalError) as error:
                        cursor.execute(f"ALTER TABLE `{table}` ADD COLUMN added INT")
                    self.assertEqual(error.exception.args[0], 1205)
                    raise error.exception

            output, errors = StringIO(), StringIO()
            with (
                patch.dict(os.environ, {migrate.TIMEOUT_ENV: "1"}),
                patch.object(migrate, "call_command", side_effect=migrate_under_lock),
                redirect_stdout(output),
                redirect_stderr(errors),
                self.assertRaises(SystemExit) as exit_info,
            ):
                migrate.main()
            self.assertEqual(exit_info.exception.code, 75)
            self.assertIn("lock_wait_timeout=1", output.getvalue())
            self.assertIn(migrate.TIMEOUT_MARKER, output.getvalue().splitlines())
            self.assertEqual(errors.getvalue().splitlines(), [migrate.TIMEOUT_MARKER])
        finally:
            blocker.close()
            with db.cursor() as cursor:
                cursor.execute(f"DROP TABLE `{table}`")
                cursor.execute("SET SESSION lock_wait_timeout = %s", [original_timeout])
