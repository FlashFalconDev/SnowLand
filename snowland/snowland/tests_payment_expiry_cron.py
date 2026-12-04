import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless


SECRET_KEY = "dummy-secret = $(exit 99) # ${LITERAL}"
DB_PASSWORD = 'line "one"\nline \\ntwo'
EB_ENVIRONMENT = (
    f"DJANGO_SECRET_KEY={SECRET_KEY}\n"
    "DJANGO_SETTINGS_MODULE=snowland.settings\n"
    "Mysql_HOST=db.example.test\n"
    'Mysql_PASSWORD="line \\"one\\"\nline \\ntwo"\n'
    "RUN_HOST=https://example.test/\\\npath\n"
    "STATIC_URL=' static # literal \\'\n"
)
WEB_SETTINGS = {
    "DJANGO_SETTINGS_MODULE": "snowland.settings",
    "Mysql_HOST": "db.example.test",
    "RUN_HOST": "https://example.test/path",
    "STATIC_URL": " static # literal \\",
}
WEB_SECRETS = {"DJANGO_SECRET_KEY": SECRET_KEY, "Mysql_PASSWORD": DB_PASSWORD}
FILE_ERROR = "Unable to load Elastic Beanstalk environment for payment expiry\n"
WEB_ERROR = "Unable to load web process environment for payment expiry\n"


@skipUnless(sys.platform == "linux", "Elastic Beanstalk cron runs on Linux")
class PaymentExpiryCronTests(TestCase):
    def run_cron(self, environment_file=None, *, web_settings=WEB_SETTINGS, main_pid="4242",
                 load_state="loaded", unreadable=None, gunicorn_pids=(),
                 legacy_get_config=False):
        backend = Path(__file__).resolve().parents[1]
        runner = (backend / ".platform" / "run_payment_expiry.sh").read_text(encoding="utf-8")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "venv" / "staging" / "bin"
            bin_dir.mkdir(parents=True)
            python = bin_dir / "python"
            python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
            python.chmod(0o755)
            (bin_dir / "activate").write_text(f'export PATH="{bin_dir}:$PATH"\n')

            proc = root / "proc"
            processes = dict(gunicorn_pids)
            processes.setdefault("4242", "1")
            for pid, parent in processes.items():
                process = proc / pid
                process.mkdir(parents=True)
                (process / "cwd").symlink_to(root, target_is_directory=True)
                (process / "status").write_text(f"PPid:\t{parent}\n")
            environ = proc / "4242" / "environ"
            if web_settings is not None:
                contents = "".join(f"{key}={value}\0" for key, value in web_settings.items())
                environ.write_bytes(contents.encode("utf-8"))

            env_path = root / "env"
            if environment_file is not None:
                env_path.write_text(environment_file, encoding="utf-8")
            identity = {}
            if unreadable is not None:
                {"web": environ, "file": env_path}[unreadable].chmod(0)
                if os.geteuid() == 0:
                    root.chmod(0o755)
                    identity = {"user": 65534, "group": 65534, "extra_groups": []}

            commands = {
                "systemctl": (
                    '[ "$1 $2 $3 $5" = "show web.service -p --value" ] || exit 2\n'
                    'case "$4" in\n'
                    f"MainPID) printf '%s\\n' {shlex.quote(main_pid)} ;;\n"
                    f"LoadState) printf '%s\\n' {shlex.quote(load_state)} ;;\n"
                    "*) exit 2 ;;\nesac\n"
                ),
                "pgrep": (
                    '[ "$1 $2" = "-f --" ] || exit 2\n'
                    + (f"printf '%s\\n' {' '.join(processes)}\n" if gunicorn_pids else "exit 1\n")
                ),
            }
            if legacy_get_config:
                commands["get-config"] = (
                    '[ "$1" = environment ] || exit 2\n'
                    f"printf '%s\\n' {shlex.quote(json.dumps(WEB_SETTINGS))}\n"
                )
            for name, script in commands.items():
                command = bin_dir / name
                command.write_text("#!/bin/sh\n" + script, encoding="utf-8")
                command.chmod(0o755)

            (root / "manage.py").write_text(
                "import logging, os, sys\n"
                "from unittest.mock import patch\n"
                f"sys.path.insert(0, {str(backend)!r})\n"
                "from django.conf import settings\n"
                "logging.disable(logging.CRITICAL)\n"
                "print('loading Django settings', flush=True)\n"
                "with patch('dotenv.load_dotenv'), patch('dotenv.dotenv_values', return_value={}):\n"
                f"    assert settings.SECRET_KEY == {SECRET_KEY!r}\n"
                f"    assert settings.DATABASES['default']['PASSWORD'] == {DB_PASSWORD!r}\n"
                "assert os.environ['DJANGO_SETTINGS_MODULE'] == 'snowland.settings'\n"
                "assert os.environ['Mysql_HOST'] == 'db.example.test'\n"
                "assert os.environ['RUN_HOST'] == 'https://example.test/path'\n"
                "assert os.environ['STATIC_URL'] == ' static # literal \\\\'\n"
                "assert os.environ['LOGNAME'] == 'root'\n"
                "assert os.environ['PATH'].split(os.pathsep)[0].endswith('/venv/staging/bin')\n"
                "assert sys.argv[1:] == ['expire_unpaid_payments']\n"
                "print('expiry command received EB environment')\n",
                encoding="utf-8",
            )
            runner = (
                runner.replace("/var/app/current", str(root))
                .replace("/var/app/venv/", str(root / "venv") + "/")
                .replace("/opt/elasticbeanstalk/deployment/env", str(env_path))
                .replace("/opt/elasticbeanstalk/bin/get-config", str(bin_dir / "get-config"))
                .replace('"/proc"', f'"{proc}"')
            )
            return subprocess.run(
                ["/bin/bash", "-s"],
                input=runner,
                cwd=root,
                env={"HOME": str(root), "LOGNAME": "root", "SHELL": "/bin/sh", "PATH": os.defpath},
                capture_output=True,
                text=True,
                timeout=10,
                **identity,
            )

    def assert_settings_loaded(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "loading Django settings\nexpiry command received EB environment\n")
        self.assertEqual(result.stderr, "")

    def assert_stopped(self, result, message):
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, message)

    def missing_message(self, *keys):
        return f"Elastic Beanstalk environment is missing {', '.join(keys)} for payment expiry\n"

    def test_web_environment_loads_django_when_get_config_lacks_secrets(self):
        result = self.run_cron(
            'DJANGO_SECRET_KEY="dummy-private-value\n',
            web_settings={**WEB_SETTINGS, **WEB_SECRETS, "PATH": "/unused-web-path"},
            legacy_get_config=True,
        )
        self.assert_settings_loaded(result)

    def test_sparse_cron_environment_receives_eb_settings(self):
        self.assert_settings_loaded(self.run_cron(EB_ENVIRONMENT, web_settings={"PORT": "8000"}))

    def test_environment_file_failure_stops_before_management_command(self):
        for contents, unreadable in [(None, None), (EB_ENVIRONMENT, "file")]:
            with self.subTest(unreadable=unreadable):
                result = self.run_cron(contents, unreadable=unreadable)
                self.assert_stopped(result, FILE_ERROR + self.missing_message(*WEB_SECRETS))

    def test_malformed_environment_file_keeps_values_out_of_logs(self):
        result = self.run_cron('DJANGO_SECRET_KEY="dummy-private-value\n')
        self.assert_stopped(result, FILE_ERROR + self.missing_message(*WEB_SECRETS))

    def test_missing_keys_stop_before_management_command(self):
        self.assert_stopped(
            self.run_cron("PORT=8000\n"), self.missing_message(*WEB_SECRETS),
        )
        for key, other in [("DJANGO_SECRET_KEY", "Mysql_PASSWORD"), ("Mysql_PASSWORD", "DJANGO_SECRET_KEY")]:
            with self.subTest(key=key):
                web_settings = {**WEB_SETTINGS, other: WEB_SECRETS[other]}
                self.assert_stopped(self.run_cron("PORT=8000\n", web_settings=web_settings),
                                    self.missing_message(key))

    def test_file_fills_invalid_web_keys_without_overriding_valid_web_values(self):
        file_contents = EB_ENVIRONMENT + "Mysql_HOST=wrong.example.test\n"
        for key in WEB_SECRETS:
            for value in (None, "", "arn:aws:secretsmanager:dummy"):
                with self.subTest(key=key, value=value):
                    web_settings = {**WEB_SETTINGS, **WEB_SECRETS}
                    if value is None:
                        del web_settings[key]
                    else:
                        web_settings[key] = value
                    self.assert_settings_loaded(self.run_cron(file_contents, web_settings=web_settings))

    def test_file_rejects_empty_and_arn_secret_values(self):
        for key in WEB_SECRETS:
            for value in ("", "arn:aws:secretsmanager:dummy"):
                with self.subTest(key=key, value=value):
                    result = self.run_cron(EB_ENVIRONMENT + f"{key}='{value}'\n")
                    self.assert_stopped(result, self.missing_message(key))

    def test_invalid_or_stopped_web_pid_does_not_use_a_fallback(self):
        for pid in ("", "0", "-1", "abc", "1/../4242", "9999"):
            with self.subTest(pid=pid):
                result = self.run_cron(EB_ENVIRONMENT, main_pid=pid, gunicorn_pids=(("4242", "1"),))
                self.assert_stopped(result, WEB_ERROR)

    def test_web_environ_failure_stops_even_with_valid_environment_file(self):
        for settings, unreadable in [(None, None), ({}, None), (WEB_SETTINGS, "web")]:
            with self.subTest(missing=settings is None, unreadable=unreadable):
                self.assert_stopped(
                    self.run_cron(EB_ENVIRONMENT, web_settings=settings, unreadable=unreadable),
                    WEB_ERROR,
                )

    def test_missing_unit_selects_gunicorn_parent_over_worker(self):
        result = self.run_cron(
            web_settings={**WEB_SETTINGS, **WEB_SECRETS},
            main_pid="0",
            load_state="not-found",
            gunicorn_pids=(("4243", "4242"), ("4242", "1")),
        )
        self.assert_settings_loaded(result)

    def test_missing_unit_stops_when_gunicorn_master_is_absent_or_ambiguous(self):
        for processes in ((), (("4242", "1"), ("4243", "1"))):
            with self.subTest(processes=processes):
                result = self.run_cron(
                    EB_ENVIRONMENT, main_pid="0", load_state="not-found", gunicorn_pids=processes,
                )
                self.assert_stopped(result, WEB_ERROR)
