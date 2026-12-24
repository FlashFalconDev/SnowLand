"""Only the notice bound to an order's first arrangement is mailed, by either automatic entry point."""
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from booking import tests_email_dispatch as dispatch
from booking import tests_participant_notifications as fixtures
from booking.email_dispatch import NOT_BEFORE_ENV
from booking.models import NotificationDelivery, NotificationTemplate, ReservationGroup
from booking.operations import payment_confirmation_timestamp, schedule_group_notifications

ENTRIES = ('send_due_notification_emails', 'process_snowland_jobs')


class FirstArrangementTests(dispatch.DispatchBase):
    def arrange(self, tracked=True):
        ReservationGroup.objects.filter(pk=self.group.pk).update(arrangement_tracked=tracked)
        fixtures.ParticipantNotificationTests.template(self, 'order_created')
        return self.schedule()

    def schedule(self):
        self.group.refresh_from_db()
        return schedule_group_notifications(self.group, 'order_created')

    def run_entries(self, order=ENTRIES):
        start = (timezone.now() - timedelta(hours=1)).isoformat()
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start}):
            for command in order:
                call_command(command, stdout=StringIO())

    def rows(self):
        return NotificationDelivery.all_objects.filter(group=self.group, template__channel='email').exclude(
            payload__has_key='in_app_mirror_of')

    def test_first_arrangement_is_stamped_and_bound_to_the_notice(self):
        self.arrange()
        self.group.refresh_from_db()
        self.assertIsNotNone(self.group.first_arranged_at)
        row = self.rows().get()
        self.assertEqual(row.payload['first_arranged_at_us'],
                         payment_confirmation_timestamp(self.group.first_arranged_at))

    def test_each_entry_order_sends_exactly_once(self):
        for order in (ENTRIES, ENTRIES[::-1]):
            with self.subTest(order=order):
                NotificationDelivery.all_objects.all().delete()
                NotificationTemplate.objects.all().delete()
                ReservationGroup.objects.filter(pk=self.group.pk).update(first_arranged_at=None)
                mail.outbox.clear()
                self.arrange()
                self.run_entries(order)
                self.run_entries(order)
                self.assertEqual(len(mail.outbox), 1)

    def test_saving_again_neither_adds_nor_resends(self):
        self.arrange()
        self.run_entries()
        stamped = ReservationGroup.objects.get(pk=self.group.pk).first_arranged_at
        self.schedule()
        self.run_entries()
        self.assertEqual((self.rows().count(), len(mail.outbox)), (1, 1))
        self.assertEqual(ReservationGroup.objects.get(pk=self.group.pk).first_arranged_at, stamped)

    def test_rebuild_after_history_is_gone_is_not_mailed(self):
        self.arrange()
        NotificationDelivery.all_objects.filter(group=self.group).delete()
        self.schedule()
        self.run_entries()
        self.assertEqual(len(mail.outbox), 0)

    def test_new_recipient_after_first_arrangement_gets_no_new_mail(self):
        self.arrange()
        self.run_entries()
        self.group.booking_contact = {'email': 'new-address@example.test'}
        self.group.save(update_fields=['booking_contact'])
        self.schedule()
        self.run_entries()
        self.assertEqual(len(mail.outbox), 1)

    def test_interrupted_send_is_not_repeated_by_the_other_entry(self):
        for first, second in (ENTRIES, ENTRIES[::-1]):
            with self.subTest(first=first):
                NotificationDelivery.all_objects.all().delete()
                NotificationTemplate.objects.all().delete()
                ReservationGroup.objects.filter(pk=self.group.pk).update(first_arranged_at=None)
                self.arrange()
                with patch('django.core.mail.EmailMessage.send', side_effect=KeyboardInterrupt) as smtp:
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_entries((first,))
                    self.run_entries((second,))
                    self.assertEqual(smtp.call_count, 1)
                self.assertEqual(self.rows().get().status, 'sending')

    def test_neither_entry_mails_the_notice_of_an_expired_payment(self):
        self.arrange()
        self.group.payments.update(status='expired')
        row = self.rows().get()
        for command in ENTRIES:
            with self.subTest(command=command):
                # Each entry meets a still-scheduled row, so neither can pass on the other's cancellation.
                NotificationDelivery.all_objects.filter(pk=row.pk).update(status='scheduled', error_message='')
                self.run_entries((command,))
                row.refresh_from_db()
                self.assertEqual((row.status, row.error_message), ('cancelled', 'order_not_eligible:payment_closed'))
        self.assertEqual(len(mail.outbox), 0)

    def test_template_switched_to_email_after_routing_is_left_for_the_next_run(self):
        from booking.management.commands.process_snowland_jobs import Command as JobCommand

        self.arrange()
        row = self.rows().get()
        NotificationTemplate.objects.filter(pk=row.template_id).update(channel='in_app')
        real = JobCommand._deliver_locked

        def switch_then_deliver(job, *args):
            NotificationTemplate.objects.filter(pk=row.template_id).update(channel='email')
            return real(job, *args)

        with patch.object(JobCommand, '_deliver_locked', switch_then_deliver):
            self.run_entries(('process_snowland_jobs',))
        row.refresh_from_db()
        self.assertEqual((row.status, len(mail.outbox)), ('scheduled', 0))

    def test_older_untracked_order_is_never_mailed_automatically(self):
        self.arrange(tracked=False)
        self.group.refresh_from_db()
        self.assertIsNone(self.group.first_arranged_at)
        self.run_entries()
        self.assertEqual(len(mail.outbox), 0)
