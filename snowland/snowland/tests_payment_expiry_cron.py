import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless


@skipUnless(sys.platform == "linux", "Elastic Beanstalk cron runs on Linux")
class PaymentExpiryCronTests(TestCase):
    def run_cron(self, environment_file):
        backend = Path(__file__).resolve().parents[1]
        runner = (backend / ".platform" / "run_payment_expiry.sh").read_text(encoding="utf-8")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "venv" / "staging" / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "python").symlink_to(sys.executable)
            (bin_dir / "activate").write_text(f'export PATH="{bin_dir}:$PATH"\n')

            env_path = root / "env"
            if environment_file is not None:
                env_path.write_text(environment_file, encoding="utf-8")

            (root / "manage.py").write_text(
                "import os, sys\n"
                "secret = os.environ['DJANGO_SECRET_KEY']\n"
                "assert secret == 'dummy-secret = $(exit 99) # ${LITERAL}'\n"
                "assert os.environ['DJANGO_SETTINGS_MODULE'] == 'snowland.settings'\n"
                "assert os.environ['Mysql_HOST'] == 'db.example.test'\n"
                "assert os.environ['Mysql_PASSWORD'] == 'line \"one\"\\nline \\\\ntwo'\n"
                "assert os.environ['RUN_HOST'] == 'https://example.test/path'\n"
                "assert os.environ['STATIC_URL'] == ' static # literal \\\\'\n"
                "assert os.environ['PATH'].split(os.pathsep)[0].endswith('/venv/staging/bin')\n"
                "assert sys.argv[1:] == ['expire_unpaid_payments']\n"
                "print('expiry command received EB environment')\n",
                encoding="utf-8",
            )
            runner = (
                runner.replace("/var/app/current", str(root))
                .replace("/var/app/venv/", str(root / "venv") + "/")
                .replace("/opt/elasticbeanstalk/deployment/env", str(env_path))
            )
            return subprocess.run(
                ["/bin/bash", "-s"],
                input=runner,
                cwd=root,
                env={"HOME": str(root), "LOGNAME": "root", "SHELL": "/bin/sh", "PATH": os.defpath},
                capture_output=True,
                text=True,
                timeout=10,
            )

    def test_sparse_cron_environment_receives_eb_settings(self):
        result = self.run_cron(
            "DJANGO_SECRET_KEY=dummy-secret = $(exit 99) # ${LITERAL}\n"
            "DJANGO_SETTINGS_MODULE=snowland.settings\n"
            "Mysql_HOST=db.example.test\n"
            'Mysql_PASSWORD="line \\"one\\"\nline \\ntwo"\n'
            "RUN_HOST=https://example.test/\\\npath\n"
            "STATIC_URL=' static # literal \\'\n"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "expiry command received EB environment\n")
        self.assertEqual(result.stderr, "")

    def test_environment_file_failure_stops_before_management_command(self):
        result = self.run_cron(None)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "Unable to load Elastic Beanstalk environment for payment expiry\n")

    def test_malformed_environment_file_keeps_values_out_of_logs(self):
        result = self.run_cron('DJANGO_SECRET_KEY="dummy-private-value\n')

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "Unable to load Elastic Beanstalk environment for payment expiry\n")

    def test_missing_key_stops_before_management_command(self):
        result = self.run_cron("DJANGO_SETTINGS_MODULE=snowland.settings\n")

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "Elastic Beanstalk environment is missing DJANGO_SECRET_KEY for payment expiry\n")
