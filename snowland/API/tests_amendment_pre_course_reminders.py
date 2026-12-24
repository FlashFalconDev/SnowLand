from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from API import tests_order_amendment_confirm as fixtures
from API import tests_order_financial_adjustments as financial_fixtures
from booking.email_dispatch import EmailOnlySender
from booking.models import NotificationDelivery, NotificationTemplate, ReservationGroup
from booking.operations import schedule_group_notifications


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class AmendmentPreCourseReminderTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentConfirmTests.setUp(self)
        financial_fixtures.OrderFinancialAdjustmentsTests.freeze_receipt(self)
        self.manager.email = 'qa-owner@example.test'
        self.manager.save(update_fields=['email'])
        participant = User.objects.create_user('qa-participant', email='qa-participant@example.test')
        self.member.user = participant
        self.member.save(update_fields=['user'])

    def template_for(self, event='pre_course', channel='email', days_before=1):
        return NotificationTemplate.objects.create(
            client=self.tenant, event=event, channel=channel, days_before=days_before,
            name=f'QA {event}', subject=f'QA {event}', body=f'QA {event}',
        )

    def seed_reminders(self, template):
        schedule_group_notifications(self.group, template.event)
        return list(NotificationDelivery.objects.filter(template=template, group=self.group).order_by('pk'))

    def amend(self, date, notify=False):
        body = fixtures.OrderAmendmentConfirmTests.body(self, number_of_people=1, courses=[{
            'booking_id': self.booking.pk, 'template_id': self.template.pk,
            'date': str(date), 'start_time': '09:00', 'end_time': '12:00',
        }])
        body.update(notify_customer=notify, reschedule=False)
        response = self.api.post(self.url_confirm, body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.date, date)
        return body, response.data['data']['notification']

    def snapshot(self, ids):
        return {row['id']: row for row in NotificationDelivery.objects.filter(pk__in=ids).values()}

    def dispatch(self, rows, when):
        sender = EmailOnlySender()
        sender.only_ids = {row.pk for row in rows}
        sender.window_start = timezone.now() - timedelta(days=2)
        with patch('django.utils.timezone.now', return_value=when):
            return sender.run(when)

    def test_unchecked_amend_earlier(self):
        template = self.template_for()
        reminders = self.seed_reminders(template)
        self.assertEqual(len(reminders), 2)
        old_due = reminders[0].scheduled_at
        new_due = old_due - timedelta(days=2)
        ordinary = []
        for event in ('order_created', 'payment_confirmed'):
            ordinary.extend(self.seed_reminders(self.template_for(event=event, days_before=0)))
        self.seed_reminders(self.template_for(event='missing_documents'))
        self.seed_reminders(self.template_for(channel='in_app'))
        self.template_for(days_before=3)  # no existing delivery for this template
        cancelled = NotificationDelivery.objects.create(template=self.template_for(), group=self.group,
            recipient=reminders[0].recipient, scheduled_at=old_due, status='cancelled')
        sent = NotificationDelivery.objects.create(template=self.template_for(), group=self.group,
            recipient=reminders[1].recipient, scheduled_at=old_due, status='sent', sent_at=timezone.now())
        stale = NotificationDelivery.objects.create(template=template, group=self.group,
            recipient='qa-stale@example.test', scheduled_at=old_due)
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus_a, user=self.manager)
        other_order = NotificationDelivery.objects.create(template=template, group=other_group,
            recipient=reminders[0].recipient, scheduled_at=old_due)
        reminder_ids = {row.pk for row in reminders}
        untouched_ids = set(NotificationDelivery.objects.exclude(pk__in=reminder_ids).values_list('pk', flat=True))
        untouched = self.snapshot(untouched_ids)

        body, notice = self.amend(self.day - timedelta(days=2))
        self.assertEqual(notice['email'], 'not_requested')
        self.assertEqual(notice['in_app'], 'sent')
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.snapshot(untouched_ids), untouched)
        self.assertEqual(set(NotificationDelivery.objects.filter(template__manual_key__isnull=True)
                             .values_list('pk', flat=True)), reminder_ids | untouched_ids)
        for row in reminders:
            row.refresh_from_db()
            self.assertEqual((row.status, row.scheduled_at), ('scheduled', new_due))

        replay = self.api.post(self.url_confirm, {**body, 'notify_customer': True}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertTrue(replay.data['data']['duplicate'])
        self.assertEqual(len(mail.outbox), 0)

        self.assertEqual(self.dispatch(ordinary, max(row.scheduled_at for row in ordinary) + timedelta(minutes=1)), (2, 0, 0))
        self.assertCountEqual([message.subject for message in mail.outbox], ['QA order_created', 'QA payment_confirmed'])
        mail.outbox.clear()
        candidates = [*reminders, cancelled, sent, stale]
        self.assertEqual(self.dispatch(candidates, new_due + timedelta(minutes=1)), (2, 0, 0))
        self.assertCountEqual([message.to[0] for message in mail.outbox], [row.recipient for row in reminders])
        self.assertTrue(all(message.subject == 'QA pre_course' for message in mail.outbox))
        self.assertEqual(self.dispatch(candidates, old_due + timedelta(minutes=1)), (0, 0, 0))
        self.assertEqual(len(mail.outbox), 2)
        for row in reminders:
            row.refresh_from_db()
            self.assertEqual(row.status, 'sent')
        self.assertEqual(self.snapshot({cancelled.pk, sent.pk, other_order.pk}),
                         {key: untouched[key] for key in (cancelled.pk, sent.pk, other_order.pk)})
        stale.refresh_from_db()
        self.assertEqual(stale.status, 'cancelled')

    def test_checked_earlier_and_new_unchecked_operation(self):
        reminders = self.seed_reminders(self.template_for())
        old_due = reminders[0].scheduled_at
        body, notice = self.amend(self.day - timedelta(days=2), notify=True)
        self.assertEqual(notice['email'], 'sent')
        self.assertEqual(len(mail.outbox), 1)
        replay = self.api.post(self.url_confirm, {**body, 'notify_customer': False}, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(len(mail.outbox), 1)
        for row in reminders:
            row.refresh_from_db()
            self.assertEqual(row.scheduled_at, old_due - timedelta(days=2))

        _, notice = self.amend(self.day - timedelta(days=4))
        self.assertEqual(notice['email'], 'not_requested')
        self.assertEqual(len(mail.outbox), 1)
        for row in reminders:
            row.refresh_from_db()
            self.assertEqual(row.scheduled_at, old_due - timedelta(days=4))

    def test_earlier_does_not_make_past_or_immediate_reminders_due(self):
        reminders = []
        for days in (0, 19, 21):
            reminders.extend(self.seed_reminders(self.template_for(days_before=days)))
        ids = {row.pk for row in reminders}
        before = self.snapshot(ids)
        self.amend(self.day - timedelta(days=2))
        self.assertEqual(self.snapshot(ids), before)
        self.assertEqual(len(mail.outbox), 0)

    def test_later_amend_leaves_existing_reminders_unchanged(self):
        reminders = self.seed_reminders(self.template_for())
        ids = {row.pk for row in reminders}
        before = self.snapshot(ids)
        self.amend(self.day + timedelta(days=2))
        self.assertEqual(self.snapshot(ids), before)
        self.assertEqual(len(mail.outbox), 0)
