"""Email-only delivery of already-scheduled notices, separate from the full SnowLand job runner."""
import os
from datetime import datetime

from django.db.models import Q

from booking.management.commands.process_snowland_jobs import Command as JobCommand
from booking.models import NotificationDelivery

NOT_BEFORE_ENV = 'SNOWLAND_EMAIL_SEND_NOT_BEFORE'
INELIGIBLE_ERROR = 'order_not_eligible'


def parse_aware_datetime(value):
    """Return an aware datetime, or None when missing, malformed or lacking a UTC offset (fail closed)."""
    value = (value or '').strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def configured_not_before():
    return parse_aware_datetime(os.environ.get(NOT_BEFORE_ENV))


class EmailOnlySender(JobCommand):
    """Reuses the existing lock and send logic, narrowed to scheduled, active email rows in a time window.

    It never retries failed rows, and never creates reminders or touches orders.
    """
    window_start = None  # inclusive lower bound on scheduled_at
    window_end = None    # exclusive upper bound (backlog resend only)
    only_ids = None      # when set, restrict candidates to these delivery ids (backlog resend only)

    def _due_status(self):
        condition = Q(status='scheduled', template__channel='email', template__is_active=True,
                      scheduled_at__gte=self.window_start)
        if self.window_end is not None:
            condition &= Q(scheduled_at__lt=self.window_end)
        return condition

    def candidate_queryset(self, now):
        from booking.order_testing import exclude_test_orders
        queryset = exclude_test_orders(NotificationDelivery.objects.all(), 'group').filter(
            self._due_status(), scheduled_at__lte=now,
        )
        if self.only_ids is not None:
            queryset = queryset.filter(pk__in=self.only_ids)
        return queryset.order_by('scheduled_at', 'pk')

    @staticmethod
    def ineligible_reason(delivery):
        group = delivery.group
        if group is None or group.is_deleted or group.is_test:
            return 'order_gone'
        if not group.reservations.live().exclude(status__in=['cancelled', 'deleted']).exists():
            return 'order_cancelled'
        payment = group.payments.live().order_by('-created_at', '-pk').first()
        status = payment.status if payment else None
        event = delivery.template.event
        if event == 'order_created' and status in {'expired', 'refunded'}:
            return 'payment_closed'
        if event == 'payment_confirmed' and status != 'paid':
            return 'payment_not_paid'
        return None

    def _send_delivery(self, delivery, now, dry_run):
        if delivery.template.channel != 'email':
            return 0, 0
        reason = self.ineligible_reason(delivery)
        if reason:
            self.skipped += 1
            if not dry_run:
                delivery.status = 'cancelled'
                delivery.error_message = f'{INELIGIBLE_ERROR}:{reason}'
                delivery.save(update_fields=['status', 'error_message'])
            return 0, 0
        return super()._send_delivery(delivery, now, dry_run)

    def run(self, now, *, dry_run=False, limit=200):
        """Return (sent_or_would_send, failed, skipped). Fails closed when no window start is set."""
        self.skipped = 0
        if self.window_start is None:
            return 0, 0, 0
        sent = failed = 0
        for delivery_id in list(self.candidate_queryset(now).values_list('pk', flat=True)[:limit]):
            delivery_sent, delivery_failed = self._deliver_due(delivery_id, now, dry_run)
            sent += delivery_sent
            failed += delivery_failed
        return sent, failed, self.skipped
