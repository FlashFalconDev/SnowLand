import json
import os
import tempfile
from datetime import time, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from booking import tests_participant_notifications as fixtures
from booking.models import Booking, NotificationDelivery, Payment, Reservation, ReservationGroup
from booking.email_dispatch import NOT_BEFORE_ENV


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class DispatchBase(TestCase):
    setUp = fixtures.ParticipantNotificationTests.setUp

    def make(self, event='order_created', age_days=0, status='scheduled', channel='email', active=True):
        template = fixtures.ParticipantNotificationTests.template(self, event, channel)
        template.days_before = 0
        template.is_active = active
        template.save()
        return NotificationDelivery.objects.create(
            template=template, group=self.group, recipient=self.owner.email,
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
        call_command('resolve_email_backlog', *args, stdout=out)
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
        self.assertIn('order_created: resend=2 cancel=3 unpaid=2 total=7', text)
        self.assertIn('payment_confirmed: resend=1 cancel=0 unpaid=0 total=1', text)
        self.assertIn('in_scope=8', text)
        self.assertIn('other_events_untouched=1', text)
        self.assertIn(unpaid.order_number, text); self.assertIn(expired.order_number, text)
        self.assertNotIn('@', text)
        self.assertEqual(NotificationDelivery.objects.filter(status='scheduled').count(), 10)  # dry-run: nothing changed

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

    def test_before_required(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.backlog('--action=cancel')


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
        base = (root / '.platform' / 'run_payment_expiry.sh').read_text(encoding='utf-8')
        self.assertIn('ALLOWED_COMMANDS = {"expire_unpaid_payments", "send_due_notification_emails"}', base)
