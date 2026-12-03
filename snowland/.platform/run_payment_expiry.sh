#!/bin/bash
set -euo pipefail
cd /var/app/current
source /var/app/venv/*/bin/activate

# Cron does not inherit the web process environment. Keep EB's JSON values
# out of shell evaluation, command arguments and logs.
exec python - <<'PY'
import json
import os
import subprocess
import sys

try:
    output = subprocess.check_output(
        ["/opt/elasticbeanstalk/bin/get-config", "environment"],
        stderr=subprocess.DEVNULL,
    )
    eb_environment = json.loads(output)
except (OSError, subprocess.CalledProcessError, ValueError):
    sys.exit("Unable to load Elastic Beanstalk environment for payment expiry")

os.execve(
    sys.executable,
    [sys.executable, "manage.py", "expire_unpaid_payments"],
    {**os.environ, **eb_environment},
)
PY
