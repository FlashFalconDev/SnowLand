from django.core.management.base import BaseCommand
from django.utils import timezone

from booking.email_dispatch import NOT_BEFORE_ENV, AutomaticEmailSender, configured_not_before


class Command(BaseCommand):
    help = (
        'Send only already-due, already-scheduled Email notices. Needs '
        f'{NOT_BEFORE_ENV} (ISO time with UTC offset); older rows are never sent. '
        'Each row is marked sending before the send, so it is sent at most once. '
        'No order cancellation, previews, reminders, payroll, Instagram or failed retries.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Count without sending or changing data.')
        parser.add_argument('--limit', type=int, default=200, help='Maximum rows per run (default 200).')

    def handle(self, *args, **options):
        start = configured_not_before()
        if start is None:
            self.stdout.write(f'SKIPPED: {NOT_BEFORE_ENV} is missing or invalid; sent=0')
            return
        sender = AutomaticEmailSender()
        sender.window_start = start
        sent, failed, skipped = sender.run(timezone.now(), dry_run=options['dry_run'], limit=max(options['limit'], 0))
        mode = 'DRY RUN' if options['dry_run'] else 'DONE'
        self.stdout.write(f'{mode}: sent={sent}, failed={failed}, skipped={skipped}, '
                          f'stuck_sending={sender.stuck_count()} (never re-sent automatically)')
