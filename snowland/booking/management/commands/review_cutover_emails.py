"""List ambiguous scheduled mail and explicitly retire a reviewed row before rollback."""
import csv

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from booking.email_dispatch import (
    NOT_BEFORE_ENV, automatic_order_created_filter, automatic_payment_confirmation_filter,
    configured_not_before, parse_aware_datetime,
)
from booking.models import NotificationDelivery, ReservationGroup

EVENT_KEYS = {'order_created': 'first_arranged_at_us', 'payment_confirmed': 'payment_confirmed_at_us'}


class Command(BaseCommand):
    help = 'Read-only list of ambiguous scheduled mail. A reviewed row can be explicitly closed without sending.'

    def add_arguments(self, parser):
        parser.add_argument('--since', help='Inclusive scheduled time (ISO with offset). Use cutover minus at least 10 minutes.')
        parser.add_argument('--rollback', action='store_true',
                            help='Include all rows the new automatic rules block, across the entire queue.')
        parser.add_argument('--close-order', help='Explicit write: close exactly one reviewed row for this order number.')
        parser.add_argument('--event', choices=EVENT_KEYS)
        parser.add_argument('--scheduled-at', help='Exact scheduled time from the listing, with offset.')
        parser.add_argument('--reason', choices=('not_eligible', 'manual_replacement'))

    def handle(self, *args, **options):
        after = parse_aware_datetime(options['since'])
        if options['since'] and after is None:
            raise CommandError('--since requires an ISO time with an offset.')
        if options['rollback'] and after is not None:
            raise CommandError('--rollback must scan the whole queue, without --since.')
        pending = NotificationDelivery.objects.filter(
            status='scheduled', template__channel='email', template__event__in=EVENT_KEYS, group__is_test=False,
        )
        blocked = Q()
        if options['rollback']:
            start = configured_not_before()
            if start is None:
                raise CommandError(f'--rollback requires {NOT_BEFORE_ENV} set to an ISO time with an offset.')
            allowed = automatic_order_created_filter(start) & automatic_payment_confirmation_filter(start)
            blocked = ~Q(pk__in=NotificationDelivery.objects.filter(allowed).values('pk'))
        else:
            for event, key in EVENT_KEYS.items():
                blocked |= Q(template__event=event) & ~Q(payload__has_key=key)
        if after is not None:
            pending = pending.filter(scheduled_at__gte=after)

        if options['close_order']:
            self.close_one(pending, blocked, options)
            return
        if any(options[key] for key in ('event', 'scheduled_at', 'reason')):
            raise CommandError('--event, --scheduled-at and --reason are only used with --close-order.')
        writer = csv.writer(self.stdout, lineterminator='\n')
        writer.writerow(('order_number', 'event', 'scheduled_at', 'reason'))
        for row in pending.filter(blocked).select_related('group', 'template').order_by('scheduled_at', 'pk').iterator():
            event = row.template.event
            if row.error_message == 'first_arrangement_unproven':
                reason = row.error_message
            else:
                reason = ('missing_event_marker' if EVENT_KEYS[event] not in (row.payload or {})
                          else 'blocked_by_current_sender')
            writer.writerow((row.group.order_number, event, row.scheduled_at.isoformat(), reason))

    @transaction.atomic
    def close_one(self, pending, blocked, options):
        at = parse_aware_datetime(options['scheduled_at'])
        if at is None or not options['event'] or not options['reason']:
            raise CommandError('Closing requires --event, --scheduled-at with offset, and --reason.')
        pool = pending if options['reason'] == 'manual_replacement' else pending.filter(blocked)
        matches = list(pool.filter(
            group__order_number=options['close_order'], template__event=options['event'], scheduled_at=at,
        ).order_by('pk')[:2])
        if len(matches) != 1:
            raise CommandError('Expected one matching scheduled row; nothing was changed.')
        row = matches[0]
        if not ReservationGroup.objects.select_for_update().filter(pk=row.group_id, is_test=False).exists():
            raise CommandError('The order is no longer eligible for review; nothing was changed.')
        if not pool.filter(pk=row.pk, template__event=options['event'], scheduled_at=at).exists():
            raise CommandError('The scheduled row changed while being reviewed; nothing was closed.')
        if options['reason'] == 'manual_replacement' and not NotificationDelivery.all_objects.filter(
            group_id=row.group_id, template__event='manual', template__channel='email', recipient=row.recipient,
            status='sent',
        ).exclude(payload__has_key='in_app_mirror_of').exists():
            raise CommandError('No sent manual receipt for this order and recipient; nothing was changed.')
        changed = NotificationDelivery.all_objects.filter(
            pk=row.pk, is_deleted=False, status='scheduled', scheduled_at=at, template_id=row.template_id,
        ).update(status='cancelled', error_message=f"cutover:{options['reason']}")
        if changed != 1:
            raise CommandError('The scheduled row changed while being reviewed; nothing was closed.')
        self.stdout.write('Closed exactly one scheduled row without sending.')
