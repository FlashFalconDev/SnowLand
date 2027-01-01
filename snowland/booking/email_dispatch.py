"""Email-only delivery of already-scheduled notices, separate from the full SnowLand job runner."""
import os
from datetime import datetime

from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q

from booking.management.commands.process_snowland_jobs import Command as JobCommand
from booking.models import NotificationDelivery, ReservationGroup
from booking.operations import payment_confirmation_timestamp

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
    """Reuses the existing send logic, narrowed to scheduled Email rows in a time window.

    It never retries failed rows, and never creates reminders or touches orders. A payment email is
    claimed with a conditional update and receives a fresh, unlocked snapshot before SMTP.
    A row left in ``sending`` (crash, unknown result)
    is never sent again automatically; use ``stuck_count`` to list how many there are.
    """
    window_start = None  # inclusive lower bound on scheduled_at
    window_end = None    # exclusive upper bound (backlog resend only)
    only_ids = None      # when set, restrict candidates to these delivery ids (backlog resend only)
    client_id = None     # when set, restrict to one tenant's orders (backlog only)
    include_inactive_templates = False  # backlog listing only; sending always needs an active template
    recheck = None       # optional callable(delivery) -> bool, evaluated under the order lock

    def _due_status(self):
        condition = Q(status='scheduled', template__channel='email', scheduled_at__gte=self.window_start)
        if not self.include_inactive_templates:
            condition &= Q(template__is_active=True)
        if self.window_end is not None:
            condition &= Q(scheduled_at__lt=self.window_end)
        return condition

    def candidate_queryset(self, now):
        from booking.order_testing import exclude_test_orders
        queryset = exclude_test_orders(NotificationDelivery.objects.all(), 'group').filter(
            self._due_status(), scheduled_at__lte=now,
        )
        if self.client_id is not None:
            queryset = queryset.filter(group__client_id=self.client_id)
        if self.only_ids is not None:
            queryset = queryset.filter(pk__in=self.only_ids)
        return queryset.order_by('scheduled_at', 'pk')

    def stuck_count(self):
        """Email rows left in ``sending`` (result unknown). They are never sent again automatically."""
        queryset = NotificationDelivery.objects.filter(status='sending', template__channel='email')
        if self.client_id is not None:
            queryset = queryset.filter(group__client_id=self.client_id)
        return queryset.count()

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

    def _claim(self, delivery_id, now, dry_run):
        """Locked step: re-check everything, then mark ``sending``. Returns the delivery to send, or None."""
        with transaction.atomic():
            group_id = NotificationDelivery.objects.filter(pk=delivery_id).values_list('group_id', flat=True).first()
            if group_id is not None:
                list(ReservationGroup.objects.select_for_update().filter(pk=group_id).values_list('pk', flat=True))
            from booking.order_testing import exclude_test_orders
            delivery = exclude_test_orders(NotificationDelivery.objects.select_for_update(), 'group').filter(
                self._due_status(), pk=delivery_id, scheduled_at__lte=now,
            ).select_related('group', 'template').first()
            if delivery is None:
                if self.window_end is not None and NotificationDelivery.objects.filter(
                        pk=delivery_id, status='scheduled', scheduled_at__gte=self.window_end).exists():
                    self.reclassified += 1  # re-scheduled to/after --before since the scan
                return None
            if delivery.template.channel != 'email' or delivery.template.event == 'payment_confirmed':
                return None
            if self.recheck is not None and not self.recheck(delivery):
                self.reclassified += 1
                return None
            reason = self.ineligible_reason(delivery)
            if reason:
                self.skipped += 1
                if not dry_run:
                    delivery.status = 'cancelled'
                    delivery.error_message = f'{INELIGIBLE_ERROR}:{reason}'
                    delivery.save(update_fields=['status', 'error_message'])
                return None
            # Same checks as the full job, without sending (dry run). If it would not send, run it for real
            # so its own cancel / reschedule / tenant-missing bookkeeping applies; it still cannot send.
            would_send, _ = JobCommand._send_delivery(self, delivery, now, True)
            if not would_send:
                if not dry_run:
                    self._bookkeeping_only = True  # the real pass may cancel / reschedule, never transmit
                    try:
                        JobCommand._send_delivery(self, delivery, now, False)
                    finally:
                        self._bookkeeping_only = False
                return None
            if dry_run:
                self.would_send += 1
                return None
            if delivery.template.event == 'order_created' and delivery.group.line_group_url:
                # Capture substitutions before releasing the order lock. A concurrent edit can clear the link.
                self._render(delivery.template.subject, delivery, part='subject')
                self._render(delivery.template.body, delivery)
            delivery.status = 'sending'
            delivery.save(update_fields=['status', 'payload'])
            return delivery

    def _claim_payment(self, delivery_id, now, dry_run):
        from booking import payment_confirmation_fields as managed

        delivery = self.candidate_queryset(now).filter(
            pk=delivery_id, template__event=managed.EVENT, template__is_active=True,
        ).select_related('group', 'template').first()
        if delivery is None:
            if self.window_end is not None and NotificationDelivery.objects.filter(
                    pk=delivery_id, status='scheduled', scheduled_at__gte=self.window_end).exists():
                self.reclassified += 1
            return None
        if self.recheck is not None and not self.recheck(delivery):
            self.reclassified += 1
            return None
        if dry_run:
            current = managed.payment_email_snapshot(delivery_id, 'scheduled')
            if current is not None and not managed.payment_email_ineligible(current):
                self.would_send += 1
            elif current is not None:
                self.skipped += 1
            return None

        # A direct UPDATE of one row owns the claim. Its commit must precede
        # the final read and SMTP, even if a caller tries to nest the send.
        if not connection.in_atomic_block and not transaction.get_autocommit():
            raise transaction.TransactionManagementError('Payment email requires autocommit.')
        with transaction.atomic(durable=True):
            claimed = NotificationDelivery.all_objects.filter(
                pk=delivery_id, status='scheduled', is_deleted=False, group_id=delivery.group_id,
                template_id=delivery.template_id, scheduled_at=delivery.scheduled_at, recipient=delivery.recipient,
            ).update(status='sending')
        return delivery if claimed else None

    _bookkeeping_only = False

    def _transmit(self, delivery, now):
        """The only SMTP entry point of this sender. Refuses unless the row was already committed as ``sending``."""
        if self._bookkeeping_only or NotificationDelivery.objects.filter(pk=delivery.pk).values_list('status', flat=True).first() != 'sending':
            return 0, 0
        return super()._transmit(delivery, now)

    def _deliver_due(self, delivery_id, now, dry_run):
        payment_email = NotificationDelivery.objects.filter(
            pk=delivery_id, template__channel='email', template__event='payment_confirmed',
        ).exists()
        if payment_email:
            delivery = self._claim_payment(delivery_id, now, dry_run)
            return self._transmit_payment_email(delivery, now) if delivery is not None else (0, 0)

        delivery = self._claim(delivery_id, now, dry_run)
        if delivery is None:
            return 0, 0
        return self._transmit(delivery, now)  # The claim is committed before opening the transport.

    def run(self, now, *, dry_run=False, limit=200):
        """Return (sent_or_would_send, failed, skipped). Fails closed when no window start is set."""
        self.skipped = self.reclassified = self.would_send = 0
        if self.window_start is None:
            return 0, 0, 0
        sent = failed = 0
        for delivery_id in list(self.candidate_queryset(now).values_list('pk', flat=True)[:limit]):
            delivery_sent, delivery_failed = self._deliver_due(delivery_id, now, dry_run)
            sent += delivery_sent
            failed += delivery_failed
        return sent + self.would_send, failed, self.skipped


def automatic_payment_confirmation_filter(window_start):
    """Keep payment mail with no proven confirmation event out of automatic delivery."""
    payment_email = Q(template__channel='email', template__event='payment_confirmed')
    if window_start is None:
        return ~payment_email
    return ~payment_email | (
        payment_email & Q(
            created_at__gte=window_start, scheduled_at__gte=window_start, template__is_active=True,
            payload__payment_confirmed_at_us__gte=payment_confirmation_timestamp(window_start),
        )
    )


def automatic_order_created_filter(window_start):
    """Only the notice bound to the order's first arrangement is sent automatically."""
    order_email = Q(template__channel='email', template__event='order_created')
    if window_start is None:
        return ~order_email
    return ~order_email | (
        order_email & Q(
            created_at__gte=window_start, scheduled_at__gte=window_start,
            template__is_active=True, payload__has_key='first_arranged_at_us',
            group__arrangement_tracked=True, group__first_arranged_at__gte=window_start,
        )
    )


class AutomaticEmailSender(EmailOnlySender):
    def _due_status(self):
        historical_order_email = NotificationDelivery.all_objects.filter(
            group_id=OuterRef('group_id'),
            template__event='order_created',
            template__channel='email',
            created_at__lt=self.window_start,
        )
        order_email = Q(template__event='order_created')
        first_order_email = Q(created_at__gte=self.window_start) & ~Q(Exists(historical_order_email))
        return (
            super()._due_status()
            & (~order_email | first_order_email)
            & automatic_payment_confirmation_filter(self.window_start)
            & automatic_order_created_filter(self.window_start)
        )
