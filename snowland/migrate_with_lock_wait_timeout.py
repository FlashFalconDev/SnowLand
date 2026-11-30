"""Run Elastic Beanstalk migrations with a per-session MySQL lock wait limit."""

import os
import sys

import django
from django.core.management import call_command
from django.db import connections
from django.db.backends.signals import connection_created


TIMEOUT_ENV = "SNOWLAND_MIGRATE_LOCK_WAIT_TIMEOUT"
TIMEOUT_MARKER = "SNOWLAND_MIGRATE_LOCK_WAIT_TIMED_OUT"


def main():
    value = os.environ.get(TIMEOUT_ENV, "10")
    try:
        seconds = int(value) if value.isascii() and value.isdecimal() else 0
    except ValueError:
        seconds = 0
    if not 1 <= seconds <= 31_536_000:
        sys.exit(f"{TIMEOUT_ENV} must be an integer from 1 to 31536000 seconds")

    def limit_lock_wait(sender, connection, **kwargs):
        if connection.alias != "default" or connection.vendor != "mysql":
            return
        with connection.cursor() as cursor:
            # MySQL rejects the uncast LEAST result when assigning this integer variable.
            cursor.execute(
                "SET SESSION lock_wait_timeout = "
                "CAST(LEAST(@@SESSION.lock_wait_timeout, %s) AS UNSIGNED)",
                [seconds],
            )
            cursor.execute("SELECT @@SESSION.lock_wait_timeout")
            applied = cursor.fetchone()[0]
        print(f"MySQL migration session lock_wait_timeout={applied}", flush=True)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "snowland.settings")
    default_connection = connections["default"]
    connection_created.connect(limit_lock_wait)
    try:
        if default_connection.connection is not None:
            limit_lock_wait(sender=None, connection=default_connection)
        django.setup()
        call_command("migrate", interactive=False)
    except Exception as error:
        cause = error
        while cause is not None and default_connection.vendor == "mysql":
            if cause.args and cause.args[0] == 1205:
                # Django leaves its "Applying ..." progress line open until DDL completes.
                print(f"\n{TIMEOUT_MARKER}", flush=True)
                print(TIMEOUT_MARKER, file=sys.stderr, flush=True)
                sys.exit(75)
            cause = cause.__cause__
        raise
    finally:
        connection_created.disconnect(limit_lock_wait)


if __name__ == "__main__":
    main()
