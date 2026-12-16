#!/bin/bash
set -euo pipefail
# Same environment loading as the payment expiry job, but runs only the Email sender.
exec /bin/bash "$(dirname "$0")/run_payment_expiry.sh" send_due_notification_emails
