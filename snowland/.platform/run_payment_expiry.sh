#!/bin/bash
set -euo pipefail
cd /var/app/current
source /var/app/venv/*/bin/activate

# Cron does not inherit EB's service environment. Parse the deployment file as
# data so that values never reach the shell, command arguments or cron log.
exec python - <<'PY'
import os
from pathlib import Path
import re
import sys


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


try:
    eb_environment = read_eb_environment()
except (OSError, ValueError):
    sys.exit("Unable to load Elastic Beanstalk environment for payment expiry")

if not eb_environment.get("DJANGO_SECRET_KEY"):
    sys.exit("Elastic Beanstalk environment is missing DJANGO_SECRET_KEY for payment expiry")

os.execve(
    sys.executable,
    [sys.executable, "manage.py", "expire_unpaid_payments"],
    {**os.environ, **eb_environment},
)
PY
