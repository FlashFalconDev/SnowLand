import uuid
from copy import copy
from urllib.parse import urlsplit

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.management.base import BaseCommand
from django.db import OperationalError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from Client.email_policy import bcc_for
from Client.email_settings import EmailSettingsError
from Client.outbound_email import record_email_failure, send_tenant_email
from booking.group_qr_notifications import (
    GroupQRImageError, body_with_group_qr, notification_qr_name, send_inline_group_qr,
)
from booking.models import Booking, CourseEvaluation, NotificationDelivery, NotificationTemplate, Payment, ReservationGroup
from booking.lesson_member_origins import members_for_booking
from booking.operations import notification_template_matches_group, schedule_group_notifications
from booking.order_recovery import recovered_courses_await_assignment
from booking.order_testing import exclude_test_orders
from booking.notification_recipients import COURSE_RECIPIENT_EVENTS, channel_recipient, course_notification_recipients, email_notification_account_ids, group_documents_missing
from booking.tasks import auto_cancel_unpaid_reservations
from booking.order_import.service import purge_expired_previews


MISSING_PAYMENT_URL_ERROR = 'SNOWLAND_PUBLIC_PAYMENT_URL 未設定，無法寄送團體班付款連結'
INVALID_PAYMENT_URL_ERROR = 'SNOWLAND_PUBLIC_PAYMENT_URL 必須是前台 /snowland/payment 的完整網址'


class PaymentURLConfigurationError(ValueError):
    pass


class Command(BaseCommand):
    help = 'Expire unpaid orders, schedule reminders, and deliver due SnowLand notifications.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Show work without changing data or sending messages.')

    def handle(self, *args, **options):
        now = timezone.now()
        dry_run = options['dry_run']
        from Coach.payroll_review import confirm_due_statements
        payroll_confirmed = confirm_due_statements(now, dry_run=dry_run)
        expired = Payment.objects.live().filter(status='unpaid', expires_at__isnull=False, expires_at__lte=now)
        expired_count = expired.count()
        if not dry_run:
            auto_cancel_unpaid_reservations()
            purge_expired_previews(now=now)

        evaluation_count = 0
        completed_groups = ReservationGroup.objects.live().filter(
            reservations__is_deleted=False, reservations__status='completed',
        ).prefetch_related('reservations__bookings', 'reservations__members', 'reservations__preferred_coach').distinct()
        for group in completed_groups:
            for reservation in group.reservations.live().filter(status='completed'):
                for booking in reservation.bookings.live().all():
                    for member in members_for_booking(booking):
                        if not CourseEvaluation.objects.filter(booking=booking, member=member).exists():
                            evaluation_count += 1
                            if not dry_run:
                                CourseEvaluation.objects.create(
                                    booking=booking, member=member, coach=reservation.preferred_coach,
                                )

        scheduled_count = 0
        events = NotificationTemplate.objects.filter(
            is_active=True,
            event__in=['pre_course', 'missing_documents', 'line_group', 'evaluation_due'],
        ).values_list('client_id', 'event').distinct()
        # Importing an already-paid order must not start automatic customer notices.
        imported = Payment.all_objects.filter(reservation_group_id=OuterRef('pk'), DataJSON__import_batch_id__isnull=False)
        for client_id, event in events:
            for group in exclude_test_orders(ReservationGroup.objects.live()).filter(
                ~Exists(imported), client_id=client_id, payments__is_deleted=False, payments__status='paid',
            ).distinct():
                if dry_run:
                    continue
                if not self._event_is_applicable(group, event):
                    continue
                scheduled_count += len(schedule_group_notifications(group, event))

        # Include immediate notices created during this command, not only those present at startup.
        now = timezone.now()
        deliveries = exclude_test_orders(NotificationDelivery.objects.all(), 'group').filter(
            self._due_status(), scheduled_at__lte=now,
        )
        sent = failed = 0
        for delivery_id in deliveries.values_list('pk', flat=True):
            delivery_sent, delivery_failed = self._deliver_due(delivery_id, now, dry_run)
            sent += delivery_sent
            failed += delivery_failed
        if not dry_run:
            from booking.amendment_notifications import dispatch_pending_amendment_notices
            amendment_sent,amendment_failed=dispatch_pending_amendment_notices()
            sent+=amendment_sent;failed+=amendment_failed

        mode = 'DRY RUN' if dry_run else 'DONE'
        # Reuse this deployment-owned job instead of creating a second scheduler.
        # Authorization is opt-in and each connection checks its hourly due time.
        if not dry_run:
            from Client.models import InstagramConnection
            from Client.instagram_sync import InstagramError, run_sync
            for connection_id in InstagramConnection.objects.filter(enabled=True).values_list('pk', flat=True):
                try:
                    run_sync(connection_id, due_only=True)
                except InstagramError:
                    self.stderr.write('Instagram sync failed; see the headquarters social-sync page. Other jobs continue.')
        self.stdout.write(self.style.SUCCESS(
            f'{mode}: expired={expired_count}, evaluations={evaluation_count}, scheduled={scheduled_count}, sent={sent}, failed={failed}, payroll_confirmed={payroll_confirmed}'
        ))

    @staticmethod
    def _due_status():
        delivery_status = Q(status='scheduled')
        if settings.SNOWLAND_PUBLIC_PAYMENT_URL:
            delivery_status |= Q(
                status='failed', template__event='shared_class_ready',
                error_message__startswith='SNOWLAND_PUBLIC_PAYMENT_URL',
            )
        from booking.email_dispatch import (
            automatic_order_created_filter, automatic_payment_confirmation_filter, configured_not_before,
        )

        start = configured_not_before()
        return (delivery_status & automatic_payment_confirmation_filter(start)
                & automatic_order_created_filter(start))

    def _deliver_due(self, delivery_id, now, dry_run):
        # Order and payment mail goes through the claim-then-send sender: it commits
        # ``sending`` before SMTP, so an interrupted run is never sent again by either job.
        if NotificationDelivery.objects.filter(
            pk=delivery_id, template__channel='email', template__event__in=('order_created', 'payment_confirmed'),
        ).exists():
            from booking.email_dispatch import AutomaticEmailSender, configured_not_before

            sender = AutomaticEmailSender(stdout=self.stdout, stderr=self.stderr)
            sender.window_start = configured_not_before()
            if sender.window_start is None:
                return 0, 0
            sender.skipped = sender.reclassified = sender.would_send = 0
            sent, failed = sender._deliver_due(delivery_id, now, dry_run)
            return sent + sender.would_send, failed
        return self._deliver_locked(delivery_id, now, dry_run)

    @transaction.atomic
    def _deliver_locked(self, delivery_id, now, dry_run):
        # A second worker may have scanned this ID before the first worker sent it.
        # Share the order row with reoptimization before sending. The order
        # lock also prevents a send from starting between recheck and commit.
        group_id = NotificationDelivery.objects.filter(pk=delivery_id).values_list('group_id', flat=True).first()
        if group_id is not None:
            list(ReservationGroup.objects.select_for_update().filter(pk=group_id).values_list('pk', flat=True))
        delivery = exclude_test_orders(NotificationDelivery.objects.select_for_update(), 'group').filter(
            self._due_status(), pk=delivery_id, scheduled_at__lte=now,
        ).first()
        if delivery is None:
            return 0, 0
        if delivery.template.channel == 'email' and delivery.template.event in ('order_created', 'payment_confirmed'):
            return 0, 0  # The template became order or payment mail after routing; the next run claims it.
        return self._send_delivery(delivery, now, dry_run)

    def _send_delivery(self, delivery, now, dry_run):
        if delivery.template.channel == 'email' and delivery.group.client_id is None:
            if not dry_run:
                delivery.status = 'failed'
                delivery.error_message = record_email_failure(None, delivery.template.event, EmailSettingsError('tenant_missing'))
                delivery.save(update_fields=['status', 'error_message'])
            return 0, int(not dry_run)
        if (delivery.payload or {}).get('repeat_of') and (
            delivery.template.event != 'missing_documents' or not delivery.template.repeat_interval_days
        ):
            if not dry_run:
                delivery.status = 'cancelled'
                delivery.save(update_fields=['status'])
            return 0, 0
        repeat_of = (delivery.payload or {}).get('repeat_of')
        if repeat_of:
            previous = NotificationDelivery.objects.filter(pk=repeat_of, template_id=delivery.template_id,
                group_id=delivery.group_id, recipient=delivery.recipient, status='sent').first()
            if not previous:
                if not dry_run:
                    delivery.status = 'cancelled'
                    delivery.save(update_fields=['status'])
                return 0, 0
            from datetime import timedelta
            next_reminder = (previous.sent_at or previous.scheduled_at) + timedelta(days=delivery.template.repeat_interval_days)
            if next_reminder > now:
                if not dry_run:
                    delivery.scheduled_at = next_reminder
                    delivery.save(update_fields=['scheduled_at'])
                return 0, 0
        if not notification_template_matches_group(delivery.template, delivery.group):
            if not dry_run:
                delivery.status = 'cancelled'
                delivery.save(update_fields=['status'])
            return 0, 0
        if delivery.template.event == 'shared_class_ready' and not self._event_is_applicable(delivery.group, 'shared_class_ready'):
            if not dry_run:
                delivery.status = 'cancelled'
                delivery.save(update_fields=['status'])
            return 0, 0
        if delivery.template.event in {'pre_course', 'missing_documents', 'line_group', 'evaluation_due'}:
            latest_payment = delivery.group.payments.live().order_by('-created_at', '-pk').first()
            if not latest_payment or latest_payment.status != 'paid':
                if not dry_run and latest_payment and latest_payment.status in {'refunded', 'expired'}:
                    delivery.status = 'cancelled'
                    delivery.save(update_fields=['status'])
                return 0, 0
            if delivery.template.event in COURSE_RECIPIENT_EVENTS:
                recipients = course_notification_recipients(delivery.group, delivery.template)
                context = recipients.get(channel_recipient(delivery.template.channel, delivery.recipient))
                if not context:
                    if not dry_run:
                        delivery.status = 'cancelled'
                        delivery.save(update_fields=['status'])
                    return 0, 0
                # Refresh recipient audience at send-time; never render another person's saved name.
                delivery.payload = {**context['payload'], **(
                    {'repeat_of': delivery.payload['repeat_of']} if (delivery.payload or {}).get('repeat_of') else {}
                )}
            if not self._event_is_applicable(delivery.group, delivery.template.event):
                return 0, 0
        if dry_run:
            return 1, 0
        return self._transmit(delivery, now)

    def _transmit(self, delivery, now):
        """Render and send one delivery that already passed every check, then record sent or failed."""
        from booking import payment_confirmation_fields as managed
        if managed.applies(delivery.template):
            return 0, 0  # Only the worker that won the payment claim may bring it to SMTP.
        try:
            # Tenant templates can mention insurance even when the only outstanding
            # document for this recipient is an exempt learner's waiver.
            if (delivery.payload or {}).get('waiver_only') and delivery.template.event == 'missing_documents':
                subject = '課前聲明書待完成提醒'
                body = '您的課前聲明書尚未完成。請登入會員專區，在課前資料頁閱讀並簽署聲明書。'
            else:
                subject = self._render(delivery.template.subject, delivery, part='subject')
                body = self._render(delivery.template.body, delivery)
            body = body_with_group_qr(body, delivery)
            if notification_qr_name(delivery):
                delivery.payload = {**(delivery.payload or {}), 'in_app_group_qr_name': notification_qr_name(delivery)}
            if delivery.template.channel == 'email':
                bcc = bcc_for(delivery.group.client_id, delivery.template.event, delivery.recipient)
                if bcc:
                    delivery.payload = {**(delivery.payload or {}), 'bcc': bcc}
                self._persist_group_disclosure(delivery)
                delivered = send_inline_group_qr(subject, body, delivery, bcc=bcc)
                if delivered is None:
                    delivered = send_tenant_email(
                        EmailMessage(subject or 'SnowLand 通知', body, to=[delivery.recipient], bcc=bcc),
                        client_id=delivery.group.client_id,
                    )
                if delivered != 1:
                    raise EmailSettingsError('smtp_not_accepted')
            elif delivery.template.channel == 'line':
                from chatbooking.line import LineMessagingClient
                retry_key = uuid.uuid5(uuid.NAMESPACE_URL, f'snowland-notification-{delivery.pk}')
                LineMessagingClient().push(delivery.recipient, body, retry_key=retry_key)
            elif delivery.template.channel == 'in_app':
                delivery.payload = {**(delivery.payload or {}), 'in_app_subject': subject or 'SnowLand 通知',
                                    'in_app_body': body, 'in_app_group_url': delivery.group.line_group_url or ''}
            delivery.status = 'sent'
            delivery.sent_at = now
            delivery.error_message = ''
            delivery.save(update_fields=['status', 'sent_at', 'error_message', 'payload'])
            if delivery.template.channel == 'email':
                try:
                    self._sync_email_in_app(delivery, subject, body, now)
                except Exception as exc:
                    if delivery.template.event != 'order_created':
                        raise
                    # SMTP already accepted the order email. Keep that result when mirroring fails.
                    record_email_failure(delivery.group.client_id, 'order_created_in_app', exc)
            return 1, 0
        except Exception as exc:
            delivery.status = 'failed'
            if delivery.template.channel == 'email':
                code = record_email_failure(delivery.group.client_id, delivery.template.event, exc)
                delivery.error_message = (
                    str(exc) if isinstance(exc, (PaymentURLConfigurationError, GroupQRImageError)) else code
                )
            else:
                delivery.error_message = str(exc)[:1000]
            delivery.save(update_fields=['status', 'error_message'])
            return 0, 1

    def _transmit_payment_email(self, claimed, now):
        from booking import payment_confirmation_fields as managed

        claim = NotificationDelivery.all_objects.filter(pk=claimed.pk, status='sending', is_deleted=False)
        try:
            prepared = self._prepare_payment_email(claimed, claim)
        except Exception as exc:
            if isinstance(exc, OperationalError) and exc.args and exc.args[0] in (1205, 1213):
                # The prepare transaction has rolled back and SMTP has not started.
                claim.update(status='scheduled', error_message='')
                return 0, 0
            return self._payment_email_failed(claim, claimed, exc)
        if prepared is None:
            return 0, 0
        delivery, subject, body, bcc = prepared
        message = EmailMessage(subject or 'SnowLand 通知', body, to=[delivery.recipient], bcc=bcc)

        # All pre-send work has completed. A concurrent cancellation can win the
        # database update even when the mail server accepts this message.
        try:
            if send_tenant_email(message, client_id=delivery.group.client_id, track_outcome=True) != 1:
                raise EmailSettingsError('smtp_not_accepted')
        except EmailSettingsError as exc:
            if exc.code != 'smtp_result_unknown':
                return self._payment_email_failed(claim, claimed, exc)
            record_email_failure(claimed.group.client_id, managed.EVENT, exc)
            return 0, 1
        except Exception as exc:
            record_email_failure(claimed.group.client_id, managed.EVENT, exc)
            return 0, 1

        payload = dict(delivery.payload or {})
        if bcc:
            payload['bcc'] = bcc
        else:
            payload.pop('bcc', None)
        try:
            updated = claim.update(status='sent', sent_at=now, error_message='', payload=payload)
        except Exception as exc:
            # The committed claim remains in place even when acceptance cannot be recorded.
            record_email_failure(claimed.group.client_id, managed.EVENT, exc)
            return 0, 1
        if updated:
            delivery.payload = payload
            try:
                self._sync_email_in_app(delivery, subject, body, now)
            except Exception as exc:
                record_email_failure(claimed.group.client_id, 'payment_confirmed_in_app', exc)
        return 1, 0

    @transaction.atomic
    def _prepare_payment_email(self, claimed, claim):
        from Client.email_policy import bcc_from_policy
        from booking.email_dispatch import INELIGIBLE_ERROR
        from booking import payment_confirmation_fields as managed

        # Share the order-then-delivery lock order with coach transfer checkout. No SMTP under these locks.
        ReservationGroup.objects.select_for_update().filter(pk=claimed.group_id).exists()
        if not claim.select_for_update().exists():
            return None
        delivery = managed.payment_email_snapshot(claimed.pk, 'sending')
        if delivery is None:
            return None
        reason = managed.payment_email_ineligible(delivery)
        if (delivery.group_id != claimed.group_id or delivery.template_id != claimed.template_id
                or delivery.recipient != claimed.recipient or delivery.scheduled_at != claimed.scheduled_at
                or (delivery.payload or {}).get('payment_confirmed_at_us')
                != (claimed.payload or {}).get('payment_confirmed_at_us')
                or reason or delivery.group.client_id != claimed.group.client_id):
            cancelled = claim.update(status='cancelled', error_message=f'{INELIGIBLE_ERROR}:{reason}' if reason else '')
            if reason in {'order_gone', 'order_cancelled', 'payment_not_paid'}:
                self.skipped += cancelled
            return None
        bcc = bcc_from_policy(getattr(delivery.group.client, 'email_policy', None), managed.EVENT, delivery.recipient)
        delivery._confirmed_customer_name = managed.name_for_handoff(delivery, bcc)
        subject = self._render(delivery.template.subject, delivery, part='subject')
        body = self._render(delivery.template.body, delivery)
        if self._persist_group_disclosure(delivery, queryset=claim):
            return delivery, subject, body, bcc
        return None

    @staticmethod
    def _payment_email_failed(claim, delivery, exc):
        code = record_email_failure(delivery.group.client_id, 'payment_confirmed', exc)
        return 0, claim.update(status='failed', error_message=code)

    @staticmethod
    def _persist_group_disclosure(delivery, *, queryset=None):
        from booking.schedule_publication import GROUP_DETAILS_DISCLOSED, PRIVATE_ORDER_EMAIL_EVENTS

        if delivery.template.event in PRIVATE_ORDER_EMAIL_EVENTS and notification_qr_name(delivery):
            delivery.payload = {**(delivery.payload or {}), GROUP_DETAILS_DISCLOSED: True}
        if not (delivery.payload or {}).get(GROUP_DETAILS_DISCLOSED):
            return True
        if queryset is None:
            queryset = NotificationDelivery.all_objects.filter(pk=delivery.pk)
        # Persist before calling the provider, which can accept mail and then lose the response.
        return queryset.update(payload=delivery.payload)

    @staticmethod
    @transaction.atomic
    def _sync_email_in_app(delivery, subject, body, now):
        from booking.schedule_publication import GROUP_DETAILS_DISCLOSED, PRIVATE_ORDER_EMAIL_EVENTS

        if delivery.template.event in PRIVATE_ORDER_EMAIL_EVENTS:
            group = ReservationGroup.objects.select_for_update().filter(pk=delivery.group_id).only(
                'line_group_url', 'line_group_qr',
            ).first()
            if group is None:
                return
            delivery.group.line_group_url = group.line_group_url
            delivery.group.line_group_qr = group.line_group_qr.name
        # The source delivery has been recorded as sent. Keep a separate read state for each account.
        for user_id in email_notification_account_ids(delivery):
            recipient = str(user_id)
            if NotificationDelivery.objects.filter(template=delivery.template, group=delivery.group,
                recipient=recipient, payload__in_app_mirror_of=delivery.pk).exists():
                continue
            member_subject, member_body = subject, body
            participant = user_id != delivery.group.user_id
            payload = delivery.payload or {}
            from booking import payment_confirmation_fields as managed
            if managed.applies(delivery.template):
                # In-app copies never carry the confirmed name (it was confirmed for the Email recipient only).
                member_delivery = copy(delivery)
                member_delivery._suppress_customer_name = True
                if participant:
                    member_delivery.payload = {**payload, 'audience': 'participant'}
                member_subject = Command._render(delivery.template.subject, member_delivery, part='subject')
                member_body = Command._render(delivery.template.body, member_delivery)
                member_body = body_with_group_qr(member_body, member_delivery)
            elif participant and payload.get('audience') != 'participant' and not payload.get('waiver_only'):
                # A shared contact email can represent several bound accounts; each gets their own greeting.
                member_delivery = copy(delivery)
                member_delivery.payload = {**(delivery.payload or {}), 'audience': 'participant'}
                member_subject = Command._render(delivery.template.subject, member_delivery, part='subject')
                member_body = Command._render(delivery.template.body, member_delivery)
                member_body = body_with_group_qr(member_body, member_delivery)
            NotificationDelivery.objects.create(template=delivery.template, group=delivery.group,
                recipient=recipient, scheduled_at=now, sent_at=now, status='sent', payload={
                    'in_app_mirror_of': delivery.pk,
                    'in_app_subject': member_subject or 'SnowLand 通知', 'in_app_body': member_body,
                    'in_app_group_url': delivery.group.line_group_url or '',
                    'in_app_group_qr_name': (delivery.payload or {}).get('in_app_group_qr_name', ''),
                    **({GROUP_DETAILS_DISCLOSED: True} if delivery.template.event in PRIVATE_ORDER_EMAIL_EVENTS and (
                        delivery.group.line_group_url or notification_qr_name(delivery) or payload.get(GROUP_DETAILS_DISCLOSED)
                    ) else {}),
                    **({'audience': 'participant'} if participant else {}),
                })

    @staticmethod
    def _event_is_applicable(group, event):
        if event == 'shared_class_ready':
            return group.payments.live().filter(status='unpaid').exists() and group.reservations.live().filter(
                shared_course_class__status='ready',
            ).exclude(status__in=['cancelled', 'deleted']).exists()
        if event in COURSE_RECIPIENT_EVENTS:
            if recovered_courses_await_assignment(group):
                return False
            if not Booking.objects.live().filter(
                reservation__group=group, date__gte=timezone.localdate(),
            ).exclude(reservation__status__in=['cancelled', 'deleted']).exists():
                return False
        if event == 'line_group':
            return bool(group.line_group_url or group.line_group_qr)
        if event == 'evaluation_due':
            return CourseEvaluation.objects.filter(
                booking__reservation__group=group,
                booking__reservation__status='completed',
                completed_at__isnull=True,
            ).exists()
        if event == 'missing_documents':
            return group_documents_missing(group)
        return True

    @staticmethod
    def _render(text, delivery, part='body'):
        from booking import payment_confirmation_fields as managed
        from booking.payment_access import payment_url_for_group
        from booking.schedule_publication import GROUP_DETAILS_DISCLOSED, PRIVATE_ORDER_EMAIL_EVENTS

        payment_url = ''
        if delivery.template.event == 'shared_class_ready':
            public_url = settings.SNOWLAND_PUBLIC_PAYMENT_URL
            if not public_url:
                raise PaymentURLConfigurationError(MISSING_PAYMENT_URL_ERROR)
            from booking.payment_access import school_payment_base_url
            try:
                public_url = school_payment_base_url(delivery.group.client)
            except ValueError as exc:
                raise PaymentURLConfigurationError(INVALID_PAYMENT_URL_ERROR) from exc
            payment_url = payment_url_for_group(public_url, delivery.group)
        values = {
            'order_number': delivery.group.order_number,
            'customer_name': '學員／家長' if (delivery.payload or {}).get('audience') == 'participant' else delivery.group.name or '',
            'campus_name': delivery.group.campus.name if delivery.group.campus else '',
            'line_group_url': delivery.group.line_group_url or '',
            'payment_url': payment_url,
        }
        rendered = str(text or '')
        if managed.applies(delivery.template):
            # Only school-managed payment_confirmed Email: these two fields follow the template's own flags.
            rendered = managed.render_fields(rendered, delivery, part=part)
            if part == 'body':
                rows = managed.managed_rows(delivery, delivery.template.subject, delivery.template.body)
                if rows:
                    rendered = '\n'.join(rows) + '\n\n' + rendered
            values.pop('order_number'), values.pop('customer_name')
        elif delivery.template.event == managed.EVENT and delivery.template.channel == 'in_app':
            rendered = managed.remove_customer_name(rendered)
            values.pop('customer_name')
        for key, value in values.items():
            token = '{' + key + '}'
            if (key == 'line_group_url' and value and token in rendered and delivery.template.channel == 'email'
                    and delivery.template.event in PRIVATE_ORDER_EMAIL_EVENTS):
                delivery.payload = {**(delivery.payload or {}), GROUP_DETAILS_DISCLOSED: True}
            rendered = rendered.replace(token, str(value))
        return rendered
