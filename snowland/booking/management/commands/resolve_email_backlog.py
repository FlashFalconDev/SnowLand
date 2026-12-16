"""Handle the overdue Email backlog: cancel (reversible) or resend. Dry-run by default; prints counts only."""
import json
from datetime import datetime, timezone as dt_timezone
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from booking.email_dispatch import EmailOnlySender, parse_aware_datetime
from booking.models import Booking, NotificationDelivery

TAIPEI = ZoneInfo('Asia/Taipei')
IN_SCOPE_EVENTS = ('order_created', 'payment_confirmed')
CLASSES = ('resend', 'cancel', 'unpaid')  # resend = course not finished; cancel = finished / order cancelled / no course


def classify_group(group, today):
    """Return resend / cancel / unpaid for an order, following the reviewed production classification."""
    if group is None or group.is_deleted:
        return 'cancel'
    live_class = Q(reservation__shared_course_class__isnull=True) | (
        Q(reservation__shared_course_class__is_deleted=False) & ~Q(reservation__shared_course_class__status='cancelled'))
    last = Booking.objects.filter(live_class, reservation__group=group, reservation__is_deleted=False).exclude(
        reservation__status__in=['cancelled', 'deleted']).aggregate(m=Max('date'))['m']
    dates = [last] if last else []
    if not dates:
        return 'cancel'
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if payment is None or payment.status != 'paid':
        return 'unpaid'
    return 'resend' if max(dates) >= today else 'cancel'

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
        today = now.astimezone(TAIPEI).date()
        rows = list(sender.candidate_queryset(now).select_related('group', 'template'))
        classes, cache = defaultdict(list), {}
        unpaid_orders, other = set(), Counter()
        for delivery in rows:
            event = delivery.template.event
            if event not in IN_SCOPE_EVENTS:
                other[event] += 1
                continue
            if delivery.group_id not in cache:
                cache[delivery.group_id] = classify_group(delivery.group, today)
            kind = cache[delivery.group_id]
            classes[(event, kind)].append(delivery.pk)
            if kind == 'unpaid':
                unpaid_orders.add(delivery.group.order_number)
        scope_total = sum(len(v) for v in classes.values())
        self.stdout.write(f'today_taipei={today} in_scope={scope_total} other_events_untouched={sum(other.values())} {dict(other)}')
        for event in IN_SCOPE_EVENTS:
            counts = {kind: len(classes[(event, kind)]) for kind in CLASSES}
            self.stdout.write(f'{event}: resend={counts["resend"]} cancel={counts["cancel"]} '
                              f'unpaid={counts["unpaid"]} total={sum(counts.values())}')
        self.stdout.write(f'unpaid_untouched={sum(len(classes[(e, "unpaid")]) for e in IN_SCOPE_EVENTS)} '
                          f'orders={sorted(unpaid_orders)}')
        if not apply:
            self.stdout.write(f'DRY RUN: action={action}; nothing changed')
            return
        wanted = [pk for (event, kind), ids in classes.items() if kind == action for pk in ids]
        if action == 'cancel':
            self.cancel(wanted, options['record'])
        else:
            sender.only_ids = wanted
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
