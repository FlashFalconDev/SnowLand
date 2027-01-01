import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from booking import tests_participant_notifications as fixtures
from booking.email_dispatch import (
    NOT_BEFORE_ENV, EmailOnlySender, automatic_order_created_filter, automatic_payment_confirmation_filter,
)
from booking.models import NotificationDelivery, Payment, Reservation, ReservationGroup
from booking.operations import (
    payment_confirmation_timestamp, record_order_revision, schedule_group_notifications, sync_group_payment_window,
)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class CutoverFixtures(TestCase):
    setUp = fixtures.ParticipantNotificationTests.setUp

    def waiting_checkout(self, *, tracked=False, record=True):
        ReservationGroup.objects.filter(pk=self.group.pk).update(arrangement_tracked=tracked)
        Reservation.objects.filter(pk=self.reservation.pk).update(
            status='manual_assignment_needed', requires_support_confirmation=True,
        )
        Payment.objects.filter(pk=self.payment.pk).update(status='unpaid', expires_at=None)
        if record:
            record_order_revision(self.group, self.owner, change_type='create', reason='客戶建立訂單')
        self.group.refresh_from_db()

    def arrange(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        return sync_group_payment_window(self.group)

    def seed_legacy_mail(self, template, *, status='scheduled'):
        return NotificationDelivery.objects.create(
            group=self.group, template=template, recipient=self.owner.email,
            status=status, scheduled_at=timezone.now(), sent_at=timezone.now() if status == 'sent' else None,
        )

    def dispatch(self):
        with patch.dict(os.environ, {NOT_BEFORE_ENV: (timezone.now() - timedelta(hours=2)).isoformat()}):
            call_command('send_due_notification_emails', stdout=StringIO())
            call_command('process_snowland_jobs', stdout=StringIO())

    def review(self, *args):
        output = StringIO()
        call_command('review_cutover_emails', *args, stdout=output)
        return output.getvalue()


class ArrangementCutoverTests(CutoverFixtures):
    def test_legacy_waiting_order_starts_deadline_and_sends_once(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout()
        first = self.arrange().expires_at
        self.assertIsNotNone(first)
        self.assertEqual(self.arrange().expires_at, first)
        self.dispatch()
        self.assertEqual(NotificationDelivery.objects.get(template=template, recipient=self.owner.email).status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_first_assignment_can_open_initial_payment_and_send_for_legacy_checkout(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout(record=False)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='pending_coach_confirmation')
        record_order_revision(self.group, self.owner, change_type='create', reason='客戶建立訂單')
        Payment.all_objects.filter(pk=self.payment.pk).delete()
        self.assertIsNotNone(self.arrange().expires_at)
        self.dispatch()
        self.assertEqual(NotificationDelivery.objects.get(template=template, recipient=self.owner.email).status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_legacy_node_order_created_during_cutover_surfaces_in_readonly_report(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        pending = self.seed_legacy_mail(template)
        self.dispatch()
        before = NotificationDelivery.objects.filter(pk=pending.pk).values().get()
        result = self.review('--since', (timezone.now() - timedelta(minutes=10)).isoformat())
        self.assertIn(self.group.order_number, result)
        self.assertIn('order_created', result)
        self.assertIn('missing_event_marker', result)
        self.assertNotIn(self.owner.email, result)
        self.assertEqual(NotificationDelivery.objects.filter(pk=pending.pk).values().get(), before)
        self.assertEqual(len(mail.outbox), 0)

    def test_new_node_checkout_old_node_assignment_is_reported(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout(tracked=True)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        Payment.objects.filter(pk=self.payment.pk).update(expires_at=timezone.now() + timedelta(days=3))
        self.seed_legacy_mail(template)
        self.dispatch()
        self.assertIn(self.group.order_number, self.review())
        self.assertEqual(len(mail.outbox), 0)

    def test_old_node_strips_new_arrangement_marker_and_is_reported(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout(tracked=True)
        self.arrange()
        NotificationDelivery.objects.filter(template=template, group=self.group).update(payload={})
        self.dispatch()
        self.assertIn(self.group.order_number, self.review())
        self.assertEqual(len(mail.outbox), 0)

    def test_previously_arranged_order_does_not_resend_on_reopening_deadline(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout()
        prior = self.seed_legacy_mail(template, status='sent')
        self.arrange()
        schedule_group_notifications(self.group, 'order_created')
        self.dispatch()
        self.assertEqual(list(NotificationDelivery.objects.filter(template=template).values_list('pk', flat=True)), [prior.pk])
        self.assertEqual(len(mail.outbox), 0)

    def test_previous_arrangement_audit_still_blocks_when_original_email_was_removed(self):
        fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout()
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        record_order_revision(self.group, self.owner, reason='synthetic previous arrangement')
        self.arrange()
        self.dispatch()
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn('first_arrangement_unproven', self.review())

    def test_missing_initial_history_stays_unmarked_and_visible(self):
        fixtures.ParticipantNotificationTests.template(self, 'order_created')
        self.waiting_checkout(record=False)
        self.assertIsNotNone(self.arrange().expires_at)
        self.dispatch()
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn('first_arrangement_unproven', self.review())


class DeliveryCutoverTests(CutoverFixtures):
    def test_shared_filters_require_current_due_time_active_templates_and_tracked_arrangement(self):
        now = timezone.now()
        cutoff = now - timedelta(hours=1)
        ReservationGroup.objects.filter(pk=self.group.pk).update(first_arranged_at=now, arrangement_tracked=True)
        order_template = fixtures.ParticipantNotificationTests.template(self, 'order_created')
        payment_template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        order = self.seed_legacy_mail(order_template)
        payment = self.seed_legacy_mail(payment_template)
        timestamp = payment_confirmation_timestamp(now)
        NotificationDelivery.objects.filter(pk=order.pk).update(payload={'first_arranged_at_us': timestamp})
        NotificationDelivery.objects.filter(pk=payment.pk).update(payload={'payment_confirmed_at_us': timestamp})
        deliveries = NotificationDelivery.objects.filter(pk__in=(order.pk, payment.pk))

        def eligible_ids():
            return set(deliveries.filter(
                automatic_order_created_filter(cutoff) & automatic_payment_confirmation_filter(cutoff),
            ).values_list('pk', flat=True))

        self.assertEqual(eligible_ids(), {order.pk, payment.pk})
        deliveries.update(scheduled_at=cutoff - timedelta(seconds=1))
        self.assertEqual(eligible_ids(), set())
        deliveries.update(scheduled_at=now)
        templates = type(order_template).objects.filter(pk__in=(order_template.pk, payment_template.pk))
        templates.update(is_active=False)
        self.assertEqual(eligible_ids(), set())
        templates.update(is_active=True)
        ReservationGroup.objects.filter(pk=self.group.pk).update(arrangement_tracked=False)
        self.assertEqual(eligible_ids(), {payment.pk})

    def test_old_node_payment_before_switch_is_reported_by_delivery_time(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        ReservationGroup.objects.filter(pk=self.group.pk).update(created_at=timezone.now() - timedelta(days=90))
        pending = self.seed_legacy_mail(template)
        self.dispatch()
        self.assertIn(self.group.order_number, self.review('--since', pending.scheduled_at.isoformat()))
        self.assertEqual(len(mail.outbox), 0)

    def test_rollback_lists_and_closes_unmarked_payment_with_cutoff_configured(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        start = timezone.now() - timedelta(minutes=10)
        pending = self.seed_legacy_mail(template)
        normal = self.seed_legacy_mail(template)
        normal.payload = {'payment_confirmed_at_us': payment_confirmation_timestamp(timezone.now())}
        normal.scheduled_at = pending.scheduled_at + timedelta(minutes=1)
        normal.save(update_fields=['payload', 'scheduled_at'])
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start.isoformat()}):
            result = self.review('--rollback')
            self.assertIn(f'{self.group.order_number},payment_confirmed,{pending.scheduled_at.isoformat()}', result)
            self.assertNotIn(normal.scheduled_at.isoformat(), result)
            self.review('--rollback', '--close-order', self.group.order_number, '--event', 'payment_confirmed',
                        '--scheduled-at', pending.scheduled_at.isoformat(), '--reason', 'not_eligible')
        pending.refresh_from_db()
        normal.refresh_from_db()
        self.assertEqual(pending.status, 'cancelled')
        self.assertEqual(pending.error_message, 'cutover:not_eligible')
        self.assertEqual(normal.status, 'scheduled')
        self.assertEqual(len(mail.outbox), 0)

    def test_rollback_without_valid_cutoff_refuses_to_list_or_close_normal_payment(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        normal = self.seed_legacy_mail(template)
        normal.payload = {'payment_confirmed_at_us': payment_confirmation_timestamp(timezone.now())}
        normal.save(update_fields=['payload'])
        close = ('--close-order', self.group.order_number, '--event', 'payment_confirmed',
                 '--scheduled-at', normal.scheduled_at.isoformat(), '--reason', 'not_eligible')
        for cutoff in ('', '2027-01-01T10:00:00'):
            with patch.dict(os.environ, {NOT_BEFORE_ENV: cutoff}):
                for args in ((), close):
                    with self.subTest(cutoff=cutoff, closing=bool(args)):
                        with self.assertRaisesRegex(CommandError, NOT_BEFORE_ENV):
                            self.review('--rollback', *args)
        normal.refresh_from_db()
        self.assertEqual(normal.status, 'scheduled')
        self.assertEqual(len(mail.outbox), 0)

    def test_reviewed_manual_replacement_stays_closed_for_legacy_sender(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        pending = self.seed_legacy_mail(template)
        manual = fixtures.ParticipantNotificationTests.template(self, 'manual')
        self.seed_legacy_mail(manual, status='sent')
        start = timezone.now() - timedelta(minutes=10)
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start.isoformat()}):
            result = self.review('--rollback')
            self.assertIn(self.group.order_number, result)
            self.review('--rollback', '--close-order', self.group.order_number, '--event', 'payment_confirmed',
                        '--scheduled-at', pending.scheduled_at.isoformat(), '--reason', 'manual_replacement')
        pending.refresh_from_db()
        self.assertEqual(pending.status, 'cancelled')
        self.assertIn('manual_replacement', pending.error_message)
        legacy = EmailOnlySender()
        legacy.window_start = pending.scheduled_at - timedelta(hours=1)
        self.assertEqual(legacy.run(timezone.now()), (0, 0, 0))
        self.assertEqual(len(mail.outbox), 0)

    def test_pre_cutover_sent_payment_is_not_resent_on_admin_status_toggle(self):
        template = fixtures.ParticipantNotificationTests.template(self, 'payment_confirmed')
        sent = self.seed_legacy_mail(template, status='sent')
        admin = APIClient()
        admin.force_authenticate(User.objects.create_superuser('cutover-payment-admin', 'admin@example.test'))
        for status in ('unpaid', 'paid'):
            response = admin.put(f'/api/admin/snowland/orders/{self.group.pk}/',
                                 {'action': 'save', 'payment_status': status}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
        self.dispatch()
        self.assertEqual(list(NotificationDelivery.objects.filter(template=template, recipient=self.owner.email)
                              .values_list('pk', flat=True)), [sent.pk])
        self.assertEqual(len(mail.outbox), 0)
