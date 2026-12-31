import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from io import StringIO
from threading import Barrier
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core import mail
from django.core.management import call_command
from django.db import OperationalError, connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from booking import tests_participant_notifications as fixtures
from booking.models import Booking, NotificationDelivery, NotificationTemplate, Payment, Reservation, ReservationGroup
from booking.email_dispatch import NOT_BEFORE_ENV, AutomaticEmailSender, EmailOnlySender
from booking.operations import payment_confirmation_timestamp


def first_arrangement(group):
    """Mark the order as first arranged now, and return the payload that binds a notice to it."""
    arranged = timezone.now()
    ReservationGroup.objects.filter(pk=group.pk).update(arrangement_tracked=True, first_arranged_at=arranged)
    return {'first_arranged_at_us': payment_confirmation_timestamp(arranged)}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class DispatchBase(TestCase):
    setUp = fixtures.ParticipantNotificationTests.setUp

    def make(self, event='order_created', age_days=0, status='scheduled', channel='email', active=True):
        template = fixtures.ParticipantNotificationTests.template(self, event, channel)
        template.days_before = 0
        template.is_active = active
        template.save()
        payload = first_arrangement(self.group) if event == 'order_created' else {}
        return NotificationDelivery.objects.create(
            template=template, group=self.group, recipient=self.owner.email, payload=payload,
            scheduled_at=timezone.now() - timedelta(days=age_days, minutes=1), status=status,
        )

    def send(self, start='auto', **kwargs):
        if start == 'auto':
            start = (timezone.now() - timedelta(days=1)).isoformat()
        env = {NOT_BEFORE_ENV: start} if start is not None else {}
        out = StringIO()
        with patch.dict(os.environ, env, clear=False):
            if start is None:
                os.environ.pop(NOT_BEFORE_ENV, None)
            call_command('send_due_notification_emails', stdout=out, **kwargs)
        return out.getvalue()


class EmailDispatchTests(DispatchBase):
    def test_sends_recent_due_email_once_and_rerun_does_not_resend(self):
        delivery = self.make()
        self.send(); self.send()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(len([m for m in mail.outbox if m.to == [self.owner.email]]), 1)

    def test_sent_order_email_stays_sent_when_in_app_mirror_deadlocks(self):
        delivery = self.make('order_created')
        with (
            patch.object(AutomaticEmailSender, '_sync_email_in_app', side_effect=OperationalError(1213, 'fixture')) as mirror,
            self.assertLogs('Client.outbound_email', level='WARNING') as logs,
        ):
            self.send()
        mirror.assert_called_once()
        self.assertTrue(any('type=order_created_in_app' in entry for entry in logs.output))
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.error_message), ('sent', ''))
        self.assertIsNotNone(delivery.sent_at)
        sent_at = delivery.sent_at
        self.send()
        self.send()
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.sent_at), ('sent', sent_at))
        self.assertEqual(len(mail.outbox), 1)
        self.assertFalse(NotificationDelivery.objects.filter(payload__in_app_mirror_of=delivery.pk).exists())

    def test_unset_or_invalid_start_sends_nothing(self):
        delivery = self.make()
        for value in [None, '', 'garbage', '2026-12-01T00:00:00']:  # last one has no UTC offset
            self.send(start=value)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, len(mail.outbox)), ('scheduled', 0))

    def test_rows_before_start_are_never_sent(self):
        old = self.make(age_days=30)
        self.send()
        old.refresh_from_db()
        self.assertEqual((old.status, len(mail.outbox)), ('scheduled', 0))

    def test_rescheduled_old_order_emails_stay_queued(self):
        from booking.operations import schedule_group_notifications

        start = timezone.now() - timedelta(hours=1)
        cases = (
            ('order_created', 3, {}),
            ('payment_confirmed', 0, {'old_context': True}),
        )
        for event, days_before, payload in cases:
            with self.subTest(event=event):
                row = self.make(event, age_days=2)
                before = start - timedelta(seconds=1)
                NotificationDelivery.objects.filter(pk=row.pk).update(created_at=before, payload=payload)
                row.template.days_before = days_before
                row.template.save(update_fields=['days_before'])

                schedule_group_notifications(self.group, event)
                row.refresh_from_db()
                self.assertGreater(row.scheduled_at, start)
                self.send(start=start.isoformat())
                row.refresh_from_db()
                self.assertEqual(row.status, 'scheduled')
                self.assertIsNone(row.sent_at)
        self.assertEqual(len(mail.outbox), 0)

    def test_recreated_email_matches_old_event_across_recipient_and_template(self):
        from booking.operations import schedule_group_notifications

        start = timezone.now() - timedelta(hours=1)
        old = self.make('order_created', age_days=2)
        NotificationDelivery.all_objects.filter(pk=old.pk).update(
            created_at=start - timedelta(seconds=1), is_deleted=True,
        )
        old.template.is_active = False
        old.template.save(update_fields=['is_active'])
        self.group.booking_contact = {'email': 'updated@example.test'}
        self.group.save(update_fields=['booking_contact'])
        fixtures.ParticipantNotificationTests.template(self, 'order_created')
        recreated, = schedule_group_notifications(self.group, 'order_created')
        self.assertEqual(recreated.recipient, 'updated@example.test')
        self.assertGreater(recreated.created_at, start)
        payment_notice = self.make('payment_confirmed')
        NotificationDelivery.objects.filter(pk=payment_notice.pk).update(payload={
            'payment_confirmed_at_us': payment_confirmation_timestamp(start),
        })

        self.send(start=start.isoformat())

        recreated.refresh_from_db()
        payment_notice.refresh_from_db()
        self.assertEqual(recreated.status, 'scheduled')
        self.assertEqual(payment_notice.status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_new_row_can_be_sent_at_exact_cutoff_in_another_zone(self):
        start = timezone.now() - timedelta(hours=1)
        row = self.make()
        NotificationDelivery.objects.filter(pk=row.pk).update(created_at=start, scheduled_at=start)

        self.send(start=start.astimezone(ZoneInfo('Asia/Taipei')).isoformat())

        row.refresh_from_db()
        self.assertEqual(row.status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_recent_payment_event_timestamp_cannot_be_replaced_by_a_new_schedule(self):
        from booking.operations import payment_confirmation_timestamp

        start = timezone.now() - timedelta(hours=1)
        overdue = self.make('payment_confirmed')
        exact = self.make('payment_confirmed')
        NotificationDelivery.objects.filter(pk=overdue.pk).update(payload={
            'payment_confirmed_at_us': payment_confirmation_timestamp(start - timedelta(microseconds=1)),
        })
        NotificationDelivery.objects.filter(pk=exact.pk).update(payload={
            'payment_confirmed_at_us': payment_confirmation_timestamp(start),
        })

        self.send(start=start.astimezone(ZoneInfo('Asia/Taipei')).isoformat())

        overdue.refresh_from_db()
        exact.refresh_from_db()
        self.assertEqual((overdue.status, exact.status), ('scheduled', 'sent'))
        self.assertEqual(len(mail.outbox), 1)

    def test_old_paid_order_without_confirmation_event_is_blocked_by_both_senders(self):
        from booking.management.commands.process_snowland_jobs import Command as JobCommand
        from booking.operations import schedule_group_notifications

        now = timezone.now()
        start = now - timedelta(hours=1)
        old = start - timedelta(days=1)
        ReservationGroup.objects.filter(pk=self.group.pk).update(created_at=old, original_ordered_at=old)
        Payment.objects.filter(pk=self.payment.pk).update(created_at=old, updated_at=now)
        fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        self.group.booking_contact = {'email': 'new-address@example.test'}
        self.group.save(update_fields=['booking_contact'])
        rebuilt, = schedule_group_notifications(self.group, 'payment_confirmed')
        self.assertEqual(rebuilt.recipient, 'new-address@example.test')
        self.assertNotIn('payment_confirmed_at_us', rebuilt.payload)
        self.assertGreaterEqual(rebuilt.created_at, start)
        check_time = timezone.now()
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start.isoformat()}):
            job = JobCommand()
            self.assertFalse(NotificationDelivery.objects.filter(job._due_status(), pk=rebuilt.pk).exists())
            self.assertEqual(job._deliver_due(rebuilt.pk, check_time, False), (0, 0))
        self.send(start=start.isoformat())
        rebuilt.refresh_from_db()
        self.assertEqual((rebuilt.status, len(mail.outbox)), ('scheduled', 0))

    def test_first_order_notice_can_be_created_after_support_on_an_older_order(self):
        start = timezone.now() - timedelta(hours=1)
        ReservationGroup.objects.filter(pk=self.group.pk).update(created_at=start - timedelta(days=1))
        notice = self.make('order_created')
        self.send(start=start.isoformat())
        notice.refresh_from_db()
        self.assertEqual((notice.status, len(mail.outbox)), ('sent', 1))

    def test_new_confirmation_is_sent_once_across_jobs_and_address_changes(self):
        from booking.management.commands.process_snowland_jobs import Command as JobCommand
        from booking.operations import schedule_group_notifications

        start = timezone.now() - timedelta(hours=1)
        event_at = timezone.now()
        template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        email, = schedule_group_notifications(self.group, 'payment_confirmed', payment_confirmed_at=event_at)
        self.group.booking_contact = {'email': 'changed@example.test'}
        self.group.save(update_fields=['booking_contact'])
        self.assertEqual(schedule_group_notifications(
            self.group, 'payment_confirmed', payment_confirmed_at=event_at,
        ), [])
        self.assertEqual(NotificationDelivery.objects.filter(group=self.group, template=template).count(), 1)
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start.isoformat()}):
            job = JobCommand()
            self.assertTrue(NotificationDelivery.objects.filter(job._due_status(), pk=email.pk).exists())
            self.send(start=start.isoformat())
            self.assertEqual(job._deliver_due(email.pk, timezone.now(), False), (0, 0))
        email.refresh_from_db()
        self.assertEqual((email.status, email.recipient, len(mail.outbox)), ('sent', self.owner.email, 1))

    def test_ordinary_reminder_keeps_the_existing_schedule_cutoff(self):
        start = timezone.now() - timedelta(hours=1)
        row = self.make('pre_course')
        NotificationDelivery.objects.filter(pk=row.pk).update(
            created_at=start - timedelta(days=1), recipient=self.adult.email,
        )

        self.send(start=start.isoformat())

        row.refresh_from_db()
        self.assertEqual(row.status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_locked_claim_rechecks_for_old_event_after_candidate_scan(self):
        start = timezone.now() - timedelta(hours=1)
        row = self.make()
        original_deliver = EmailOnlySender._deliver_due

        def add_old_history(sender, delivery_id, now, dry_run):
            old = NotificationDelivery.all_objects.create(
                group=self.group, template=row.template, recipient='historical@example.test',
                scheduled_at=start - timedelta(days=1), status='cancelled',
            )
            NotificationDelivery.all_objects.filter(pk=old.pk).update(created_at=old.scheduled_at)
            return original_deliver(sender, delivery_id, now, dry_run)

        with patch.object(EmailOnlySender, '_deliver_due', add_old_history):
            self.send(start=start.isoformat())

        row.refresh_from_db()
        self.assertEqual(row.status, 'scheduled')
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_not_retried_and_non_email_or_inactive_template_ignored(self):
        failed = self.make(status='failed')
        line = self.make(channel='line')
        inactive = self.make(active=False)
        self.send()
        for row, expected in [(failed, 'failed'), (line, 'scheduled'), (inactive, 'scheduled')]:
            row.refresh_from_db()
            self.assertEqual(row.status, expected)
        self.assertEqual(len(mail.outbox), 0)

    def test_test_order_is_not_sent(self):
        delivery = self.make()
        self.group.is_test = True
        self.group.save(update_fields=['is_test'])
        self.send()
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, len(mail.outbox)), ('scheduled', 0))

    def test_cancelled_order_is_blocked_and_never_changes_order_or_payment(self):
        delivery = self.make()
        Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
        self.send()
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, len(mail.outbox)), ('cancelled', 0))
        self.assertEqual(delivery.error_message, 'order_not_eligible:order_cancelled')

    def test_unpaid_payment_order_is_never_cancelled_by_sender(self):
        self.payment.status = 'unpaid'
        self.payment.expires_at = timezone.now() - timedelta(hours=1)  # already overdue
        self.payment.save()
        self.make('order_created')
        paid_notice = self.make('payment_confirmed')
        NotificationDelivery.objects.filter(pk=paid_notice.pk).update(payload={
            'payment_confirmed_at_us': payment_confirmation_timestamp(timezone.now()),
        })
        self.send()
        self.payment.refresh_from_db(); self.reservation.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.reservation.status, 'auto_assigned')
        paid_notice.refresh_from_db()
        self.assertEqual(paid_notice.status, 'cancelled')  # not paid: notice withheld

    def test_refunded_payment_blocks_order_created(self):
        self.payment.status = 'refunded'; self.payment.save()
        delivery = self.make()
        self.send()
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, len(mail.outbox)), ('cancelled', 0))

    def test_row_is_marked_sending_and_committed_before_smtp_and_no_lock(self):
        from django.db import connection
        delivery = self.make()
        seen = {}
        original = EmailOnlySender._transmit

        def spy(sender, row, now):
            seen['status'] = NotificationDelivery.objects.get(pk=row.pk).status
            return original(sender, row, now)
        with patch.object(EmailOnlySender, '_transmit', spy):
            self.send()
        self.assertEqual(seen['status'], 'sending')
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')

    def test_bookkeeping_pass_can_never_reach_smtp_while_still_scheduled(self):
        # Repro: the second (real) pass after a "would not send" dry pass must not transmit a row still `scheduled`.
        from booking.management.commands.process_snowland_jobs import Command as JobCommand
        delivery = self.make()
        calls = []

        def fake(sender, row, now, dry_run):
            if dry_run:
                return 0, 0
            calls.append(NotificationDelivery.objects.get(pk=row.pk).status)
            return sender._transmit(row, now)  # what the full job's group-class payment branch would do
        with patch.object(JobCommand, '_send_delivery', fake),                 patch('booking.management.commands.process_snowland_jobs.send_tenant_email') as smtp:
            self.send()
        delivery.refresh_from_db()
        self.assertEqual((calls, smtp.call_count, delivery.status), (['scheduled'], 0, 'scheduled'))

    def test_transmit_refuses_a_row_that_is_not_committed_as_sending(self):
        delivery = self.make()
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email') as smtp:
            result = EmailOnlySender()._transmit(delivery, timezone.now())
        self.assertEqual((result, smtp.call_count), ((0, 0), 0))

    def test_smtp_crash_leaves_sending_and_is_never_resent_only_counted(self):
        delivery = self.make()
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.send()
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sending')
        text = self.send(); self.send()
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn('stuck_sending=1', text)

    def test_smtp_failure_is_failed_and_not_retried(self):
        delivery = self.make()
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', side_effect=RuntimeError('x')) as send:
            self.send(); self.send()
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, send.call_count), ('failed', 1))

    def test_dry_run_changes_and_sends_nothing(self):
        delivery = self.make()
        self.assertIn('DRY RUN: sent=1', self.send(dry_run=True))
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, len(mail.outbox)), ('scheduled', 0))

    def test_limit_batches_rows(self):
        self.make(); self.make('payment_confirmed')
        self.send(limit=1)
        self.assertEqual(NotificationDelivery.objects.filter(status='scheduled', template__channel='email').count(), 1)

    def test_deploy_scheduling_does_not_touch_other_jobs(self):
        from booking.models import Payment
        self.make()
        before = Payment.objects.filter(status='paid').count()
        self.send()
        self.assertEqual(Payment.objects.filter(status='paid').count(), before)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class BacklogCommandTests(DispatchBase):
    def backlog(self, *args):
        out = StringIO()
        extra = [] if any(a.startswith('--client-code') for a in args) else ['--client-code=snowland']
        call_command('resolve_email_backlog', *args, *extra, stdout=out)
        return out.getvalue()

    def cutoff(self):
        return (timezone.now() - timedelta(days=1)).isoformat()

    def finish_course(self):
        Booking.objects.filter(pk=self.booking.pk).update(date=timezone.localdate() - timedelta(days=10))

    def new_order(self, offset_days=1, pay='paid', n=0):
        group = ReservationGroup.objects.create(client=self.tenant, user=self.owner, name=f'G{n}')
        reservation = Reservation.objects.create(group=group, status='auto_assigned', number_of_people=1)
        Booking.objects.create(reservation=reservation, date=timezone.now().astimezone(ZoneInfo('Asia/Taipei')).date() + timedelta(days=offset_days),
                               start_time=time(9), end_time=time(12))
        if pay:
            Payment.objects.create(reservation_group=group, user=self.owner, status=pay,
                                   expires_at=timezone.now() + timedelta(days=3))
        return group

    def delivery_for(self, group, event='order_created'):
        d = self.make(event, age_days=30)
        NotificationDelivery.objects.filter(pk=d.pk).update(group=group)
        if event == 'order_created':
            first_arrangement(group)
        return d

    def test_default_dry_run_prints_counts_only_and_changes_nothing(self):
        self.finish_course()
        old = self.make(age_days=30)
        text = self.backlog('--action=cancel', f'--before={self.cutoff()}')
        self.assertIn('in_scope=1', text)
        self.assertNotIn('@', text)
        old.refresh_from_db()
        self.assertEqual(old.status, 'scheduled')

    def test_cancel_then_restore_returns_original_state(self):
        self.finish_course()
        old = self.make(age_days=30)
        recent = self.make(age_days=0)
        with tempfile.TemporaryDirectory() as folder:
            record = os.path.join(folder, 'record.json')
            self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply', f'--record={record}')
            old.refresh_from_db(); recent.refresh_from_db()
            self.assertEqual((old.status, recent.status), ('cancelled', 'scheduled'))
            self.assertNotIn('@', open(record).read())
            self.backlog('--action=restore', f'--record={record}')  # dry-run
            old.refresh_from_db()
            self.assertEqual(old.status, 'cancelled')
            self.backlog('--action=restore', f'--record={record}', '--apply')
            old.refresh_from_db()
            self.assertEqual((old.status, old.error_message), ('scheduled', ''))

    def test_restore_skips_rows_changed_by_someone_else(self):
        self.finish_course()
        old = self.make(age_days=30)
        with tempfile.TemporaryDirectory() as folder:
            record = os.path.join(folder, 'record.json')
            self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply', f'--record={record}')
            NotificationDelivery.objects.filter(pk=old.pk).update(error_message='manual')
            self.backlog('--action=restore', f'--record={record}', '--apply')
            old.refresh_from_db()
            self.assertEqual(old.status, 'cancelled')

    def test_cancel_apply_requires_record(self):
        from django.core.management.base import CommandError
        self.make(age_days=30)
        with self.assertRaises(CommandError):
            self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply')

    def test_resend_batches_without_retry_or_order_changes(self):
        old = [self.make(age_days=30), self.make('payment_confirmed', age_days=30)]
        text = self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply', '--limit=1')
        self.assertIn('sent=1', text)
        self.assertEqual(NotificationDelivery.objects.filter(pk__in=[d.pk for d in old], status='sent').count(), 1)
        self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply', '--limit=1')
        self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply', '--limit=1')
        self.assertEqual(len([m for m in mail.outbox if m.to == [self.owner.email]]), 2)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'paid')

    def test_classification_counts_sum_and_untouched_groups(self):
        upcoming = self.new_order(1, n=1); done = self.new_order(-5, n=2)
        unpaid = self.new_order(1, pay='unpaid', n=3); expired = self.new_order(1, pay='expired', n=4)
        none = self.new_order(1, n=5); Booking.objects.filter(reservation__group=none).update(is_deleted=True)
        cancelled = self.new_order(1, n=6); Reservation.objects.filter(group=cancelled).update(status='cancelled')
        mixed = self.new_order(-5, n=7)  # one past, one future lesson -> still not finished
        Booking.objects.create(reservation=mixed.reservations.first(), date=timezone.localdate() + timedelta(days=2),
                               start_time=time(9), end_time=time(12))
        rows = [self.delivery_for(g) for g in (upcoming, done, unpaid, expired, none, cancelled, mixed)]
        rows.append(self.delivery_for(upcoming, 'payment_confirmed'))
        pre = self.delivery_for(upcoming, 'pre_course')
        text = self.backlog('--action=cancel', f'--before={self.cutoff()}')
        self.assertIn('order_created: resend=2 done=1 cancel=2 unpaid=2 total=7', text)
        self.assertIn('payment_confirmed: resend=1 done=0 cancel=0 unpaid=0 total=1', text)
        self.assertIn('in_scope=8', text)
        self.assertIn('other_events_untouched=1', text)
        self.assertIn(unpaid.order_number, text); self.assertIn(expired.order_number, text)
        self.assertNotIn('@', text)
        self.assertEqual(NotificationDelivery.objects.filter(status='scheduled').count(), 9)  # dry-run: nothing changed

    def test_cancel_apply_only_touches_cancel_class_and_restores(self):
        upcoming = self.delivery_for(self.new_order(1, n=1))
        done = self.delivery_for(self.new_order(-5, n=2))
        unpaid = self.delivery_for(self.new_order(-5, pay='unpaid', n=3))
        pre = self.delivery_for(self.new_order(-5, n=4), 'pre_course')
        with tempfile.TemporaryDirectory() as folder:
            record = os.path.join(folder, 'r.json')
            self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply', f'--record={record}')
            for d in (upcoming, done, unpaid, pre):
                d.refresh_from_db()
            self.assertEqual([d.status for d in (upcoming, done, unpaid, pre)],
                             ['scheduled', 'cancelled', 'scheduled', 'scheduled'])
            self.backlog('--action=restore', f'--record={record}', '--apply')
            done.refresh_from_db()
            self.assertEqual(done.status, 'scheduled')

    def test_resend_only_sends_course_not_finished_paid_orders(self):
        upcoming = self.delivery_for(self.new_order(1, n=1))
        done = self.delivery_for(self.new_order(-5, n=2))
        unpaid = self.delivery_for(self.new_order(1, pay='unpaid', n=3))
        pre = self.delivery_for(self.new_order(1, n=4), 'pre_course')
        self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply')
        self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply')
        for d in (upcoming, done, unpaid, pre):
            d.refresh_from_db()
        self.assertEqual([d.status for d in (upcoming, done, unpaid, pre)],
                         ['sent', 'scheduled', 'scheduled', 'scheduled'])

    def test_today_course_counts_as_not_finished_in_taipei_time(self):
        group = self.new_order(0, n=1)
        d = self.delivery_for(group)
        text = self.backlog('--action=cancel', f'--before={self.cutoff()}')
        self.assertIn('order_created: resend=1', text)

    def test_client_code_required_and_unknown_rejected(self):
        from django.core.management.base import CommandError
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command('resolve_email_backlog', '--action=cancel', f'--before={self.cutoff()}', stdout=out)
        with self.assertRaises(CommandError):
            self.backlog('--action=cancel', f'--before={self.cutoff()}', '--client-code=nope')

    def test_other_tenant_rows_are_not_touched(self):
        from Client.models import Client
        self.finish_course()
        old = self.make(age_days=30)
        Client.objects.create(name='Other', internal_code='other')
        text = self.backlog('--action=cancel', f'--before={self.cutoff()}', '--client-code=other')
        self.assertIn('in_scope=0', text)
        self.backlog('--action=resend', f'--before={self.cutoff()}', '--client-code=other', '--apply')
        old.refresh_from_db()
        self.assertEqual((old.status, len(mail.outbox)), ('scheduled', 0))

    def test_before_cannot_be_later_than_send_start(self):
        from django.core.management.base import CommandError
        start = timezone.now() - timedelta(days=2)
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start.isoformat()}):
            with self.assertRaises(CommandError):
                self.backlog('--action=cancel', f'--before={(start + timedelta(hours=1)).isoformat()}')
            self.backlog('--action=cancel', f'--before={start.isoformat()}')  # equal is fine

    def test_only_soft_deleted_lessons_means_no_valid_course(self):
        group = self.new_order(1, n=1)
        Booking.objects.filter(reservation__group=group).update(is_deleted=True)
        self.delivery_for(group)
        self.assertIn('order_created: resend=0 done=0 cancel=1 unpaid=0 total=1',
                      self.backlog('--action=cancel', f'--before={self.cutoff()}'))

    def test_four_classes_add_up_to_total_and_inactive_listed(self):
        rows = [self.delivery_for(self.new_order(1, n=1)), self.delivery_for(self.new_order(-5, n=2)),
                self.delivery_for(self.new_order(1, pay='unpaid', n=3))]
        none = self.new_order(1, n=4); Booking.objects.filter(reservation__group=none).update(is_deleted=True)
        rows.append(self.delivery_for(none))
        NotificationTemplate.objects.filter(pk=rows[0].template_id).update(is_active=False)
        text = self.backlog('--action=cancel', f'--before={self.cutoff()}')
        self.assertIn('order_created: resend=1 done=1 cancel=1 unpaid=1 total=4', text)
        self.assertIn('in_scope=4', text)
        self.assertIn('inactive_template: resend=1', text)

    def test_inactive_template_is_cancelled_but_never_resent(self):
        group = self.new_order(1, n=1)
        resend_row = self.delivery_for(group)
        NotificationTemplate.objects.filter(pk=resend_row.template_id).update(is_active=False)
        self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply')
        resend_row.refresh_from_db()
        self.assertEqual((resend_row.status, len(mail.outbox)), ('scheduled', 0))
        done = self.delivery_for(self.new_order(-5, n=2))
        NotificationTemplate.objects.filter(pk=done.template_id).update(is_active=False)
        with tempfile.TemporaryDirectory() as folder:
            self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply', f'--record={os.path.join(folder, "r.json")}')
        done.refresh_from_db()
        self.assertEqual(done.status, 'cancelled')

    def test_existing_record_file_is_refused_and_untouched(self):
        from django.core.management.base import CommandError
        self.finish_course()
        old = self.make(age_days=30)
        with tempfile.TemporaryDirectory() as folder:
            record = os.path.join(folder, 'r.json')
            with open(record, 'w') as handle:
                handle.write('KEEP')
            with self.assertRaises(CommandError):
                self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply', f'--record={record}')
            self.assertEqual(open(record).read(), 'KEEP')
        old.refresh_from_db()
        self.assertEqual(old.status, 'scheduled')

    def test_cancel_rechecks_class_under_lock_and_skips_changed_orders(self):
        from booking.management.commands import resolve_email_backlog as module
        done = self.delivery_for(self.new_order(-5, n=1))
        original = module.classify_group
        calls = []

        def flip(group, today):  # first call = scan; later calls = locked re-check, after the order got a new lesson
            calls.append(1)
            return original(group, today) if len(calls) == 1 else 'resend'
        with tempfile.TemporaryDirectory() as folder, patch.object(module, 'classify_group', flip):
            text = self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply', f'--record={os.path.join(folder, "r.json")}')
        done.refresh_from_db()
        self.assertEqual(done.status, 'scheduled')
        self.assertIn('cancelled=0, reclassified_skipped=1', text)

    def cancel_with_lock_change(self, before_lock=lambda d: None, after_lock=lambda original, group, today: original(group, today)):
        """Dry-run scan sees a 'done' order; ``mutate`` changes things before the locked re-check."""
        from booking.management.commands import resolve_email_backlog as module
        original = module.classify_group
        delivery = self.delivery_for(self.new_order(-5, n=1))
        calls = []

        def flip(group, today):
            calls.append(1)
            if len(calls) == 1:  # the scan; whatever changes now lands after it and before the locked re-check
                kind = original(group, today)
                before_lock(delivery)
                return kind
            return after_lock(original, group, today)
        with tempfile.TemporaryDirectory() as folder, patch.object(module, 'classify_group', flip):
            text = self.backlog('--action=cancel', f'--before={self.cutoff()}', '--apply',
                                f'--record={os.path.join(folder, "r.json")}')
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'scheduled')
        self.assertIn('cancelled=0, reclassified_skipped=1', text)

    def test_cancel_skips_when_class_differs_from_dry_run_even_if_still_a_cancel_class(self):
        self.cancel_with_lock_change(after_lock=lambda original, group, today: 'cancel')  # scan said 'done'

    def test_cancel_skips_when_template_event_left_scope_under_lock(self):
        self.cancel_with_lock_change(
            before_lock=lambda d: NotificationTemplate.objects.filter(pk=d.template_id).update(event='pre_course'))

    def test_cancel_skips_when_template_is_no_longer_email_under_lock(self):
        self.cancel_with_lock_change(
            before_lock=lambda d: NotificationTemplate.objects.filter(pk=d.template_id).update(channel='line'))

    def test_cancel_skips_when_rescheduled_to_after_before_under_lock(self):
        self.cancel_with_lock_change(
            before_lock=lambda d: NotificationDelivery.objects.filter(pk=d.pk).update(
                scheduled_at=timezone.now() - timedelta(hours=1)))

    def test_resend_skips_and_counts_when_rescheduled_to_after_before_under_lock(self):
        from booking.email_dispatch import EmailOnlySender
        upcoming = self.delivery_for(self.new_order(1, n=1))
        original = EmailOnlySender._claim

        def move_then_claim(sender, delivery_id, now, dry_run):  # candidates were listed; re-scheduled before the locked claim
            NotificationDelivery.objects.filter(pk=upcoming.pk).update(scheduled_at=timezone.now() - timedelta(hours=1))
            return original(sender, delivery_id, now, dry_run)
        with patch.object(EmailOnlySender, '_claim', move_then_claim):
            text = self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply')
        upcoming.refresh_from_db()
        self.assertEqual((upcoming.status, len(mail.outbox)), ('scheduled', 0))
        self.assertIn('reclassified_skipped=1', text)

    def test_resend_rechecks_class_under_lock(self):
        from booking.management.commands import resolve_email_backlog as module
        upcoming = self.delivery_for(self.new_order(1, n=1))
        original = module.classify_group
        calls = []

        def flip(group, today):
            calls.append(1)
            return original(group, today) if len(calls) == 1 else 'done'
        with patch.object(module, 'classify_group', flip):
            text = self.backlog('--action=resend', f'--before={self.cutoff()}', '--apply')
        upcoming.refresh_from_db()
        self.assertEqual((upcoming.status, len(mail.outbox)), ('scheduled', 0))
        self.assertIn('reclassified_skipped=1', text)

    def test_before_required(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.backlog('--action=cancel')


@skipUnlessDBFeature('has_select_for_update')
class PaymentEmailClaimConcurrencyTests(TransactionTestCase):
    setUp = fixtures.ParticipantNotificationTests.setUp
    make = DispatchBase.make

    def test_workers_that_scan_together_only_transmit_new_payment_once(self):
        from booking.management.commands.process_snowland_jobs import Command as JobCommand

        start = timezone.now() - timedelta(hours=1)
        event_at = timezone.now() - timedelta(minutes=2)
        old = self.make('payment_confirmed', age_days=2)
        NotificationDelivery.objects.filter(pk=old.pk).update(created_at=old.scheduled_at)
        row = NotificationDelivery.objects.create(
            group=self.group, template=old.template, recipient=self.owner.email,
            scheduled_at=event_at, payload={'payment_confirmed_at_us': payment_confirmation_timestamp(event_at)},
        )
        scanned = Barrier(2, timeout=10)

        def scan_and_claim(full_job):
            try:
                now = timezone.now()
                if full_job:
                    sender = JobCommand()
                    candidates = NotificationDelivery.objects.filter(sender._due_status(), scheduled_at__lte=now)
                else:
                    sender = AutomaticEmailSender()
                    sender.window_start = start
                    candidates = sender.candidate_queryset(now)
                ids = list(candidates.values_list('pk', flat=True))
                scanned.wait()
                return ids, sender._deliver_due(row.pk, now, dry_run=False)
            finally:
                connections.close_all()

        with (
            patch.dict(os.environ, {NOT_BEFORE_ENV: start.isoformat()}),
            patch('django.core.mail.backends.locmem.EmailBackend.send_messages', return_value=1) as transmit,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(scan_and_claim, (True, False)))

        self.assertEqual([ids for ids, _ in results], [[row.pk], [row.pk]])
        self.assertCountEqual([result for _, result in results], [(1, 0), (0, 0)])
        transmit.assert_called_once()
        row.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual((row.status, old.status), ('sent', 'scheduled'))


class EmailCronFilesTests(TestCase):
    def test_cron_runs_only_email_sender_with_flock_and_timeout(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        cron = (root / '.ebextensions' / '05_send_due_emails.config').read_text(encoding='utf-8')
        self.assertIn('/usr/bin/flock -n /run/snowland-send-due-emails.lock', cron)
        self.assertIn('/usr/bin/timeout --verbose --kill-after=10s 240s', cron)
        self.assertIn('run_send_due_emails.sh', cron)
        self.assertNotIn('process_snowland_jobs', cron)
        runner = (root / '.platform' / 'run_send_due_emails.sh').read_text(encoding='utf-8')
        self.assertIn('send_due_notification_emails', runner)
        self.assertNotIn('process_snowland_jobs', runner)
        code = '\n'.join(line for line in runner.splitlines() if not line.lstrip().startswith('#'))
        self.assertNotIn('expire_unpaid_payments', code)
        self.assertNotIn('run_payment_expiry', code)  # never routed through the shared script (old copies ignore args)
        self.assertIn('"manage.py", "send_due_notification_emails"', runner)

    def test_payment_expiry_script_is_unchanged_from_main(self):
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        diff = subprocess.run(['git', 'diff', '--quiet', 'origin/bot', '--', 'snowland/.platform/run_payment_expiry.sh'],
                              cwd=root, capture_output=True)
        if diff.returncode not in (0, 1):
            self.skipTest('origin/bot not available')
        self.assertEqual(diff.returncode, 0)
