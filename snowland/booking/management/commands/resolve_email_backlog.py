"""Handle the overdue Email backlog: cancel (reversible) or resend. Dry-run by default; prints counts only."""
import json
from datetime import datetime, timezone as dt_timezone
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from booking.email_dispatch import EmailOnlySender, parse_aware_datetime
from booking.models import NotificationDelivery

MARK = 'backlog_cancelled'


class Command(BaseCommand):
    help = (
        'Backlog = scheduled Email rows with scheduled_at before --before. Actions: cancel (needs --record), '
        'resend (batched, no retry), restore (needs --record). Without --apply only counts are printed.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--action', choices=['cancel', 'resend', 'restore'], required=True)
        parser.add_argument('--before', help='ISO time with UTC offset; rows scheduled before it are the backlog.')
        parser.add_argument('--record', help='JSON file listing cancelled row ids and original values (no personal data).')
        parser.add_argument('--limit', type=int, default=50, help='Resend batch size per run (default 50).')
        parser.add_argument('--apply', action='store_true', help='Actually change data. Default is dry-run.')

    def handle(self, *args, **options):
        action, apply = options['action'], options['apply']
        if action == 'restore':
            return self.restore(options['record'], apply)
        before = parse_aware_datetime(options['before'])
        if before is None:
            raise CommandError('--before is required, as an ISO time with UTC offset')
        sender = EmailOnlySender()
        sender.window_start = datetime(2000, 1, 1, tzinfo=dt_timezone.utc)
        sender.window_end = before
        now = timezone.now()
        queryset = sender.candidate_queryset(now)
        rows = list(queryset.values_list('pk', 'template__event', 'group__client_id'))
        by_event = Counter(event for _, event, _ in rows)
        by_tenant = Counter(client for _, _, client in rows)
        self.stdout.write(f'backlog={len(rows)} by_event={dict(by_event)} by_tenant={dict(by_tenant)}')
        if not apply:
            self.stdout.write(f'DRY RUN: action={action}; nothing changed')
            return
        if action == 'cancel':
            self.cancel([pk for pk, _, _ in rows], options['record'])
        else:
            sent, failed, skipped = sender.run(now, limit=max(options['limit'], 0))
            self.stdout.write(f'DONE resend: sent={sent}, failed={failed}, skipped={skipped}')

    def cancel(self, ids, record_path):
        if not record_path:
            raise CommandError('--record is required with --apply for cancel')
        entries = []
        with transaction.atomic():
            for delivery in NotificationDelivery.objects.select_for_update().filter(pk__in=ids, status='scheduled'):
                entries.append({'id': delivery.pk, 'status': delivery.status, 'error_message': delivery.error_message})
                delivery.status = 'cancelled'
                delivery.error_message = MARK
                delivery.save(update_fields=['status', 'error_message'])
            with open(record_path, 'w', encoding='utf-8') as handle:
                json.dump(entries, handle)
        self.stdout.write(f'DONE cancel: cancelled={len(entries)}; record saved')

    def restore(self, record_path, apply):
        if not record_path:
            raise CommandError('--record is required for restore')
        with open(record_path, encoding='utf-8') as handle:
            entries = json.load(handle)
        restorable = NotificationDelivery.objects.filter(
            pk__in=[item['id'] for item in entries], status='cancelled', error_message=MARK,
        )
        self.stdout.write(f'restorable={restorable.count()} of {len(entries)}')
        if not apply:
            self.stdout.write('DRY RUN: action=restore; nothing changed')
            return
        restored = 0
        with transaction.atomic():
            for item in entries:
                restored += NotificationDelivery.objects.filter(
                    pk=item['id'], status='cancelled', error_message=MARK,
                ).update(status=item['status'], error_message=item['error_message'])
        self.stdout.write(f'DONE restore: restored={restored}')
