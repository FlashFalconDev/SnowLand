"""Handle the overdue Email backlog of one tenant: cancel (reversible) or resend. Dry-run by default; prints counts only."""
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from Client.models import Client
from booking.email_dispatch import EmailOnlySender, configured_not_before, parse_aware_datetime
from booking.models import Booking, NotificationDelivery, ReservationGroup

TAIPEI = ZoneInfo('Asia/Taipei')
IN_SCOPE_EVENTS = ('order_created', 'payment_confirmed')
# resend = a valid course is still ahead; done = all valid courses are over; cancel = order gone/cancelled or no valid course;
# unpaid = latest payment is not paid. The four classes always add up to the in-scope total.
CLASSES = ('resend', 'done', 'cancel', 'unpaid')
CANCEL_CLASSES = ('done', 'cancel')
MARK = 'backlog_cancelled'


def classify_group(group, today):
    """Return resend / done / cancel / unpaid for an order."""
    if group is None or group.is_deleted:
        return 'cancel'
    live_class = Q(reservation__shared_course_class__isnull=True) | (
        Q(reservation__shared_course_class__is_deleted=False) & ~Q(reservation__shared_course_class__status='cancelled'))
    last = Booking.objects.filter(
        live_class, is_deleted=False, reservation__group=group, reservation__is_deleted=False,
    ).exclude(reservation__status__in=['cancelled', 'deleted']).aggregate(m=Max('date'))['m']
    if last is None:
        return 'cancel'  # only soft-deleted / cancelled lessons left: no valid course
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if payment is None or payment.status != 'paid':
        return 'unpaid'
    return 'resend' if last >= today else 'done'


class Command(BaseCommand):
    help = (
        'Backlog = one tenant\'s scheduled Email rows with scheduled_at before --before. Actions: cancel (needs --record, '
        'a new file), resend (batched, no retry), restore (needs --record). '
        'Without --apply only counts are printed.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--client-code', required=True, help='Tenant internal_code; only this tenant is touched.')
        parser.add_argument('--action', choices=['cancel', 'resend', 'restore'], required=True)
        parser.add_argument('--before', help='ISO time with UTC offset; rows scheduled before it are the backlog. '
                                             'Must not be later than SNOWLAND_EMAIL_SEND_NOT_BEFORE when that is set.')
        parser.add_argument('--record', help='JSON file for cancelled row ids and original values (no personal data). '
                                             'Cancel refuses to overwrite an existing file.')
        parser.add_argument('--limit', type=int, default=50, help='Resend batch size per run (default 50).')
        parser.add_argument('--apply', action='store_true', help='Actually change data. Default is dry-run.')

    def handle(self, *args, **options):
        action, apply = options['action'], options['apply']
        tenant = Client.objects.filter(internal_code=options['client_code']).first()
        if tenant is None:
            raise CommandError('unknown --client-code')
        if action == 'restore':
            return self.restore(tenant, options['record'], apply)
        before = parse_aware_datetime(options['before'])
        if before is None:
            raise CommandError('--before is required, as an ISO time with UTC offset')
        not_before = configured_not_before()
        if not_before is not None and before > not_before:
            raise CommandError('--before must not be later than SNOWLAND_EMAIL_SEND_NOT_BEFORE')
        if action == 'cancel' and apply:
            if not options['record']:
                raise CommandError('--record is required with --apply for cancel')
            if os.path.exists(options['record']):
                raise CommandError('--record file already exists; choose a new path (it is never overwritten)')
        sender = EmailOnlySender()
        sender.window_start = datetime(2000, 1, 1, tzinfo=dt_timezone.utc)
        sender.window_end = before
        sender.client_id = tenant.pk
        sender.include_inactive_templates = True
        now = timezone.now()
        today = now.astimezone(TAIPEI).date()
        rows = list(sender.candidate_queryset(now).select_related('group', 'template'))
        classes, cache = defaultdict(list), {}
        unpaid_orders, other, inactive = set(), Counter(), Counter()
        for delivery in rows:
            event = delivery.template.event
            if event not in IN_SCOPE_EVENTS:
                other[event] += 1
                continue
            if delivery.group_id not in cache:
                cache[delivery.group_id] = classify_group(delivery.group, today)
            kind = cache[delivery.group_id]
            classes[(event, kind)].append(delivery.pk)
            if not delivery.template.is_active:
                inactive[kind] += 1
            if kind == 'unpaid':
                unpaid_orders.add(delivery.group.order_number)
        scope_total = sum(len(v) for v in classes.values())
        self.stdout.write(f'today_taipei={today} in_scope={scope_total} other_events_untouched={sum(other.values())} {dict(other)}')
        for event in IN_SCOPE_EVENTS:
            counts = {kind: len(classes[(event, kind)]) for kind in CLASSES}
            self.stdout.write(f'{event}: resend={counts["resend"]} done={counts["done"]} cancel={counts["cancel"]} '
                              f'unpaid={counts["unpaid"]} total={sum(counts.values())}')
        self.stdout.write(f'inactive_template: ' + ' '.join(f'{kind}={inactive[kind]}' for kind in CLASSES)
                          + ' (resend never sends these; cancel can cancel them)')
        self.stdout.write(f'unpaid_untouched={sum(len(classes[(e, "unpaid")]) for e in IN_SCOPE_EVENTS)} '
                          f'orders={sorted(unpaid_orders)}')
        self.stdout.write(f'stuck_sending={sender.stuck_count()} (never re-sent automatically)')
        if not apply:
            self.stdout.write(f'DRY RUN: action={action}; nothing changed')
            return
        if action == 'cancel':
            wanted = {pk: kind for (event, kind), ids in classes.items() if kind in CANCEL_CLASSES for pk in ids}
            self.cancel(wanted, options['record'], today, before)
        else:
            wanted = [pk for (event, kind), ids in classes.items() if kind == 'resend' for pk in ids]
            sender.only_ids = wanted
            sender.include_inactive_templates = False
            sender.recheck = lambda delivery: (
                delivery.template.event in IN_SCOPE_EVENTS and classify_group(delivery.group, today) == 'resend')
            sent, failed, skipped = sender.run(now, limit=max(options['limit'], 0))
            self.stdout.write(f'DONE resend: sent={sent}, failed={failed}, skipped={skipped}, '
                              f'reclassified_skipped={sender.reclassified}')

    def cancel(self, wanted, record_path, today, before):
        """``wanted`` maps delivery id -> the class it had in the dry-run scan; the locked re-check must match exactly."""
        try:
            handle = open(record_path, 'x', encoding='utf-8')  # exclusive: never overwrite an earlier record
        except FileExistsError:
            raise CommandError('--record file already exists; choose a new path (it is never overwritten)')
        entries, reclassified = [], 0
        try:
            with handle, transaction.atomic():
                for delivery_id, scanned_kind in wanted.items():
                    group_id = NotificationDelivery.objects.filter(pk=delivery_id).values_list('group_id', flat=True).first()
                    if group_id is not None:
                        list(ReservationGroup.objects.select_for_update().filter(pk=group_id).values_list('pk', flat=True))
                    delivery = NotificationDelivery.objects.select_for_update().select_related('group', 'template').filter(
                        pk=delivery_id, status='scheduled').first()
                    if delivery is None:
                        continue
                    if (delivery.scheduled_at >= before or delivery.template.event not in IN_SCOPE_EVENTS
                            or delivery.template.channel != 'email'
                            or classify_group(delivery.group, today) != scanned_kind):
                        reclassified += 1  # changed since the scan (e.g. a lesson was added): leave it alone
                        continue
                    entries.append({'id': delivery.pk, 'status': delivery.status, 'error_message': delivery.error_message})
                    delivery.status = 'cancelled'
                    delivery.error_message = MARK
                    delivery.save(update_fields=['status', 'error_message'])
                json.dump(entries, handle)
                handle.flush()
        except BaseException:
            try:
                os.remove(record_path)
            except OSError:
                pass
            raise
        self.stdout.write(f'DONE cancel: cancelled={len(entries)}, reclassified_skipped={reclassified}; record saved')

    def restore(self, tenant, record_path, apply):
        if not record_path:
            raise CommandError('--record is required for restore')
        with open(record_path, encoding='utf-8') as handle:
            entries = json.load(handle)
        scope = NotificationDelivery.objects.filter(group__client=tenant)

        def written(item):  # only rows still in the state the cancel wrote
            return scope.filter(pk=item['id'], status='cancelled', error_message=MARK)
        restorable = sum(written(item).exists() for item in entries)
        self.stdout.write(f'restorable={restorable} of {len(entries)}')
        if not apply:
            self.stdout.write('DRY RUN: action=restore; nothing changed')
            return
        restored = 0
        with transaction.atomic():
            for item in entries:
                restored += written(item).update(status=item['status'], error_message=item['error_message'])
        self.stdout.write(f'DONE restore: restored={restored}')
