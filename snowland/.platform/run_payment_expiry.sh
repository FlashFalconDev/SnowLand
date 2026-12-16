#!/bin/bash
set -euo pipefail
cd /var/app/current
source /var/app/venv/*/bin/activate

# EB secret environment variables are unavailable through get-config. Read the
# serving process and the fallback file as data inside Python.
exec python - "${1:-expire_unpaid_payments}" <<'PY'
import os
from pathlib import Path
import re
import subprocess
import sys


# Only these jobs may be started; the argument comes from our own cron files.
ALLOWED_COMMANDS = {"expire_unpaid_payments", "send_due_notification_emails"}
COMMAND = sys.argv[1] if len(sys.argv) > 1 else "expire_unpaid_payments"
if COMMAND not in ALLOWED_COMMANDS:
    sys.exit("Unknown job command")
REQUIRED_SECRETS = ("DJANGO_SECRET_KEY", "Mysql_PASSWORD")
PROC = Path("/proc")
APP_ENV_PREFIXES = ("DJANGO_", "Mysql_", "SNOWLAND_", "EMAIL_", "NEWEBPAY_", "LINE_", "OPENAI_")
APP_ENV_KEYS = {
    "AWS_REGION", "AWS_STORAGE_BUCKET_NAME", "DEFAULT_FROM_EMAIL", "FRONTEND_URL",
    "GOOGLE_OAUTH_CLIENT_ID", "PAYMENT_HOST", "RUN_HOST", "STATIC_URL",
}


def proc_directory(pid):
    if not re.fullmatch(rb"[1-9][0-9]*", pid):
        raise ValueError
    process = PROC / pid.decode("ascii")
    if not process.is_dir():
        raise ValueError
    return process


def gunicorn_pid():
    # The Procfile starts gunicorn application:application. Without
    # setproctitle, workers inherit the same argv, so exclude matched children.
    # Require a single candidate in this deployment directory. Custom argv
    # and masters from a previous release are outside this fallback.
    pattern = (
        r"^(([^[:space:]]*/)?python([0-9]+(\.[0-9]+)?)?[[:space:]]+)?"
        r"([^[:space:]]*/)?gunicorn[[:space:]]+application:application[[:space:]]*$"
        r"|^gunicorn: master \[application:application\][[:space:]]*$"
    )
    pids = subprocess.check_output(["pgrep", "-f", "--", pattern], stderr=subprocess.DEVNULL)
    parents = {}
    for pid in pids.split():
        process = proc_directory(pid)
        if (process / "cwd").samefile("."):
            parent = re.search(rb"^PPid:[ \t]+([0-9]+)$", (process / "status").read_bytes(), re.MULTILINE)
            if not parent:
                raise ValueError
            parents[pid] = parent[1]
    masters = [pid for pid, parent in parents.items() if parent not in parents]
    if len(masters) != 1:
        raise ValueError
    return masters[0]


def web_service_property(property_name):
    return subprocess.run(
        ["systemctl", "show", "web.service", "-p", property_name, "--value"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def read_web_environment():
    main_pid = web_service_property("MainPID")
    pid = main_pid.stdout.strip()
    if main_pid.returncode or pid in (b"", b"0"):
        if web_service_property("LoadState").stdout.strip() != b"not-found":
            raise ValueError
        pid = gunicorn_pid()

    contents = (proc_directory(pid) / "environ").read_bytes()
    if not contents.endswith(b"\0"):
        raise ValueError
    environment = {}
    for entry in contents[:-1].split(b"\0"):
        name, separator, value = entry.partition(b"=")
        if not separator or not name:
            raise ValueError
        name = os.fsdecode(name)
        # Keep process runtime variables such as PATH and loader settings out
        # of the root cron command's environment.
        if name in APP_ENV_KEYS or name.startswith(APP_ENV_PREFIXES):
            environment[name] = os.fsdecode(value)
    return environment


def read_eb_environment():
    # EB's systemd EnvironmentFile supports quoted values and line continuations.
    contents = Path("/opt/elasticbeanstalk/deployment/env").read_bytes().decode("utf-8")
    if "\0" in contents:
        raise ValueError

    ignored_line = re.compile(r"[ \t]*(?:[#;](?:\\.|[^\\\r\n])*)?(?:\r?\n|\r|\Z)", re.DOTALL)
    assignment = re.compile(r"[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*")
    quoted = re.compile(r"""'([^']*)'|"((?:[^"\\]|\\.)*)["]""", re.DOTALL)
    unquoted = re.compile(r"(?:\\.|[^\\\r\n])+", re.DOTALL)
    environment = {}
    position = 0

    while position < len(contents):
        ignored = ignored_line.match(contents, position)
        if ignored:
            position = ignored.end()
            continue

        name = assignment.match(contents, position)
        if not name:
            raise ValueError

        value = []
        position = name.end()
        while position < len(contents) and contents[position] not in "\r\n":
            if contents[position] in " \t":
                position += 1
                continue
            if contents[position] in "'\"":
                part = quoted.match(contents, position)
                if not part:
                    raise ValueError
                if part[1] is not None:
                    value.append(part[1])
                else:
                    value.append(re.sub(r'\\(["$`\\\n])', lambda escape: escape[1].rstrip("\n"), part[2]))
            else:
                part = unquoted.match(contents, position)
                if not part:
                    raise ValueError
                value.append(re.sub(r"\\(.)|[ \t]+\Z", lambda escape: (escape[1] or "").rstrip("\r\n"),
                                    part[0], flags=re.DOTALL))
            position = part.end()
        environment[name[1]] = "".join(value)

    return environment


def missing_secrets(environment):
    return [
        name for name in REQUIRED_SECRETS
        if not environment.get(name) or environment[name].startswith("arn:aws")
    ]


def missing_message(missing):
    return f"Elastic Beanstalk environment is missing {', '.join(missing)} for payment expiry"


try:
    environment = read_web_environment()
except (OSError, ValueError, subprocess.SubprocessError):
    sys.exit("Unable to load web process environment for payment expiry")

# Use the file only to complete a readable web environment. Keep the live
# settings and require both secrets from these sources before starting Django.
missing = missing_secrets(environment)
if missing:
    try:
        file_environment = read_eb_environment()
    except (OSError, ValueError):
        sys.exit(
            "Unable to load Elastic Beanstalk environment for payment expiry\n"
            + missing_message(missing)
        )
    environment = {
        **file_environment,
        **{name: value for name, value in environment.items() if name not in missing},
    }
    missing = missing_secrets(environment)
    if missing:
        sys.exit(missing_message(missing))

try:
    os.execve(
        sys.executable,
        [sys.executable, "manage.py", COMMAND],
        {**os.environ, **environment},
    )
except (OSError, ValueError):
    sys.exit("Unable to start payment expiry command")
PY
