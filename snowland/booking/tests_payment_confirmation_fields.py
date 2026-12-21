import importlib
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_campus_scope as scope
from Client.models import ClientEmailPolicy
from Control.models import UserProfile
from booking import tests_participant_notifications as fixtures
from booking.email_dispatch import NOT_BEFORE_ENV
from booking.models import NotificationDelivery, NotificationTemplate, Payment
from booking.operations import schedule_group_notifications


class _Rollback(Exception):
    pass


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentConfirmationRenderTests(TestCase):
    setUp = fixtures.ParticipantNotificationTests.setUp

    def make(self, body='感謝您的付款。', subject='付款完成', order=False, name=False, event='payment_confirmed', channel='email'):
        return NotificationTemplate.objects.create(
            client=self.tenant, name=f'{event}-{channel}-{body[:8]}', event=event, channel=channel,
            subject=subject, body=body, show_order_number=order, show_customer_name=name)

    def reset(self):
        NotificationDelivery.objects.all().delete(); NotificationTemplate.objects.all().delete(); mail.outbox.clear()

    def run_jobs(self):
        call_command('process_snowland_jobs', stdout=StringIO())

    def send_one(self, **kwargs):
        mail.outbox.clear()
        self.make(**kwargs)
        schedule_group_notifications(self.group, 'payment_confirmed')
        self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def name_owner(self, name='王小明'):
        self.owner.first_name = name
        self.owner.save(update_fields=['first_name'])

    def test_four_combinations_on_a_new_template(self):
        self.name_owner()
        number = self.group.order_number
        for order, name in [(False, False), (True, False), (False, True), (True, True)]:
            self.reset()
            message = self.send_one(order=order, name=name)
            self.assertEqual(('訂單編號：' + number) in message.body, order)
            self.assertEqual('姓名：王小明' in message.body, name)
            self.assertNotIn('ORGANIZER-NAME-ONLY', message.body)
            self.assertIn('感謝您的付款。', message.body)
            self.assertNotIn('{', message.body + message.subject)
            if not order and not name:
                self.assertEqual(message.body, '感謝您的付款。')

    def test_unselected_hand_typed_fields_are_removed_everywhere(self):
        self.name_owner()
        message = self.send_one(
            subject='付款完成 {order_number} {customer_name}',
            body='{customer_name} 您好\n訂單編號：{order_number}\n姓名：{customer_name}\n課程資訊另行通知。')
        self.assertNotIn(self.group.order_number, message.subject + message.body)
        self.assertNotIn('王小明', message.subject + message.body)
        for leaked in ('訂單編號', '姓名', '{', '您好'):
            self.assertNotIn(leaked, message.subject + message.body)
        self.assertEqual(message.body, '課程資訊另行通知。')
        self.assertEqual(message.subject, '付款完成')

    def test_hand_typed_tokens_are_used_in_place_without_duplicate_rows(self):
        self.name_owner()
        message = self.send_one(order=True, name=True, subject='付款 {order_number}',
                                body='{customer_name} 您好\n訂單編號：{order_number}\n謝謝')
        self.assertEqual(message.body, '王小明 您好\n訂單編號：' + self.group.order_number + '\n謝謝')
        self.assertEqual(message.body.count(self.group.order_number), 1)
        self.assertEqual(message.subject, '付款 ' + self.group.order_number)

    def test_shared_line_keeps_selected_field_and_other_text(self):
        self.name_owner()
        body = '訂單編號：{order_number}　姓名：{customer_name}　備註請保留'
        message = self.send_one(order=True, name=False, body=body)
        self.assertEqual(message.body, f'訂單編號：{self.group.order_number} 備註請保留')
        self.reset()
        message = self.send_one(order=False, name=True, body=body)
        self.assertEqual(message.body.replace('\u3000', ' '), '姓名：王小明 備註請保留')

    def test_selected_name_without_trusted_identity_drops_whole_row(self):
        self.name_owner()
        cases = {
            'no full name': lambda: (setattr(self.owner, 'first_name', ''), self.owner.save()),
            'recipient is a different contact': lambda: Payment.objects.filter(pk=self.payment.pk).update(
                DataJSON={'contact': {'email': 'someone-else@example.test'}}),
            'shared mailbox with another account': lambda: User.objects.create_user('same-mail', self.owner.email),
            'payer is another account': lambda: Payment.objects.filter(pk=self.payment.pk).update(user=self.adult),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                try:
                    with transaction.atomic():
                        mutate()
                        message = self.send_one(order=True, name=True, body='{customer_name} 您好\n付款已確認')
                        self.assertNotIn('王小明', message.body)
                        self.assertNotIn('ORGANIZER-NAME-ONLY', message.body)
                        self.assertNotIn('姓名', message.body)
                        self.assertEqual(message.body, f'訂單編號：{self.group.order_number}\n\n付款已確認')
                        raise _Rollback
                except _Rollback:
                    pass

    def test_verified_case_shows_name_only_for_the_account_itself(self):
        self.name_owner()
        self.assertIn('姓名：王小明', self.send_one(name=True).body)

    def test_group_name_and_learner_names_are_never_used(self):
        self.owner.first_name = ''; self.owner.save()
        self.adult.first_name = '學員名'; self.adult.save()
        message = self.send_one(name=True)
        self.assertNotIn('ORGANIZER-NAME-ONLY', message.body)
        self.assertNotIn('學員名', message.body)
        self.assertNotIn('姓名', message.body)

    def test_bcc_copy_shares_the_message_so_no_name_but_order_number_stays(self):
        self.name_owner()
        ClientEmailPolicy.objects.create(client=self.tenant, copy_emails=['admin-copy@example.test'])
        message = self.send_one(order=True, name=True)
        self.assertEqual(message.bcc, ['admin-copy@example.test'])
        self.assertNotIn('王小明', message.body)
        self.assertIn(self.group.order_number, message.body)
        mirror = NotificationDelivery.objects.get(payload__has_key='in_app_mirror_of')
        self.assertEqual(mirror.payload['in_app_body'], message.body)

    def test_in_app_mirror_matches_email_when_name_is_safe(self):
        self.name_owner()
        message = self.send_one(order=True, name=True)
        mirror = NotificationDelivery.objects.get(payload__has_key='in_app_mirror_of')
        self.assertEqual(mirror.recipient, str(self.owner.pk))
        self.assertEqual(mirror.payload['in_app_body'], message.body)
        self.assertIn('姓名：王小明', mirror.payload['in_app_body'])

    def test_participant_audience_never_gets_name(self):
        from booking.management.commands.process_snowland_jobs import Command
        self.name_owner()
        template = self.make(order=True, name=True)
        delivery = NotificationDelivery.objects.create(
            template=template, group=self.group, recipient=self.owner.email,
            scheduled_at=timezone.now(), payload={'audience': 'participant'})
        body = Command._render(template.body, delivery)
        self.assertNotIn('王小明', body)
        self.assertIn(self.group.order_number, body)

    def test_other_events_and_channels_keep_the_shared_renderer(self):
        for event, channel in [('pre_course', 'email'), ('order_created', 'email'), ('payment_confirmed', 'line'), ('payment_confirmed', 'in_app')]:
            self.reset(); mail.outbox.clear()
            template = self.make(event=event, channel=channel, body='{customer_name}|{order_number}', subject='{order_number}')
            delivery = NotificationDelivery.objects.create(template=template, group=self.group, recipient=self.owner.email, scheduled_at=timezone.now())
            from booking.management.commands.process_snowland_jobs import Command
            self.assertEqual(Command._render(template.body, delivery), f'ORGANIZER-NAME-ONLY|{self.group.order_number}', (event, channel))
            self.assertEqual(Command._render(template.subject, delivery, part='subject'), self.group.order_number)

    def test_both_senders_render_the_same_and_rescheduling_never_resends(self):
        self.name_owner()
        template = self.make(order=True, name=True)
        schedule_group_notifications(self.group, 'payment_confirmed')
        self.assertEqual(schedule_group_notifications(self.group, 'payment_confirmed'), [])
        start = (timezone.now() - timedelta(days=1)).isoformat()
        with patch.dict(os.environ, {NOT_BEFORE_ENV: start}):
            call_command('send_due_notification_emails', stdout=StringIO())
            call_command('send_due_notification_emails', stdout=StringIO())
        self.run_jobs()
        schedule_group_notifications(self.group, 'payment_confirmed'); self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertIn('姓名：王小明', body)
        self.assertEqual(NotificationDelivery.objects.filter(template=template, recipient=self.owner.email).count(), 1)

    def test_migration_infers_flags_for_existing_hand_typed_templates(self):
        both = self.make(body='{customer_name} {order_number}')
        subject_only = self.make(subject='{order_number}', body='內文')
        plain = self.make(body='內文二')
        other = self.make(event='pre_course', body='{order_number} {customer_name}')
        line = self.make(channel='line', body='{order_number}')
        NotificationTemplate.objects.update(show_order_number=False, show_customer_name=False)
        importlib.import_module('booking.migrations.0064_notificationtemplate_payment_fields').infer_flags(apps, None)
        flags = lambda t: (NotificationTemplate.objects.get(pk=t.pk).show_order_number, NotificationTemplate.objects.get(pk=t.pk).show_customer_name)
        self.assertEqual(flags(both), (True, True))
        self.assertEqual(flags(subject_only), (True, False))
        self.assertEqual(flags(plain), (False, False))
        self.assertEqual(flags(other), (False, False))
        self.assertEqual(flags(line), (False, False))


class PaymentConfirmationApiTests(TestCase):
    setUp = scope.CampusScopeApiTests.setUp
    authenticated = scope.CampusScopeApiTests.authenticated
    url = '/api/admin/snowland/notification-templates/'

    def payload(self, **extra):
        return {'name': '付款確認', 'event': 'payment_confirmed', 'channel': 'email', 'subject': '付款完成',
                'body': '謝謝', 'campus': self.campus_a.id, **extra}

    def test_requires_notifications_permission_and_tenant_campus(self):
        self.assertEqual(self.authenticated(self.manager).post(self.url, self.payload(show_order_number=True), format='json').status_code, 403)
        self.profile.admin_permissions = ['notifications']; self.profile.save(); self.manager.refresh_from_db()
        api = self.authenticated(self.manager)
        created = api.post(self.url, self.payload(show_order_number=True), format='json')
        self.assertEqual(created.status_code, 201, created.data)
        outsider = User.objects.create_user('outsider', 'outsider@example.test', 'x')
        self.assertIn(self.authenticated(outsider).post(self.url, self.payload(), format='json').status_code, (401, 403))
        foreign = scope.Campus.objects.create(client=self.other_tenant, name='外校', code='x')
        bad = self.authenticated(self.superuser).post(self.url, self.payload(campus=foreign.id, show_order_number=True), format='json')
        self.assertEqual(bad.status_code, 400)

    def test_four_combinations_persist_reload_and_cancel(self):
        api = self.authenticated(self.superuser)
        for order, name in [(False, False), (True, False), (False, True), (True, True)]:
            created = api.post(self.url, self.payload(name=f'T{order}{name}', show_order_number=order, show_customer_name=name), format='json')
            self.assertEqual(created.status_code, 201, created.data)
            row = api.get(f"{self.url}{created.data['id'] if 'id' in created.data else created.data['data']['id']}/").data
            row = row.get('data', row)
            self.assertEqual((row['show_order_number'], row['show_customer_name']), (order, name))
        both = NotificationTemplate.objects.get(name='TTrueTrue')
        only_order = NotificationTemplate.objects.get(name='TTrueFalse')
        response = api.patch(f'{self.url}{both.pk}/', {'show_order_number': False, 'show_customer_name': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        both.refresh_from_db(); only_order.refresh_from_db()
        self.assertEqual((both.show_order_number, both.show_customer_name), (False, False))
        self.assertEqual((only_order.show_order_number, only_order.show_customer_name), (True, False))

    def test_old_client_partial_and_full_updates_keep_saved_flags_and_never_turn_on(self):
        api = self.authenticated(self.superuser)
        template = NotificationTemplate.objects.create(
            client=self.tenant, campus=self.campus_a, name='舊', event='payment_confirmed', channel='email',
            subject='s', body='b', show_order_number=True, show_customer_name=False)
        self.assertEqual(api.patch(f'{self.url}{template.pk}/', {'body': '新'}, format='json').status_code, 200)
        old_put = {'name': '舊', 'event': 'payment_confirmed', 'channel': 'email', 'subject': 's', 'body': '再', 'campus': self.campus_a.id}
        self.assertEqual(api.put(f'{self.url}{template.pk}/', old_put, format='json').status_code, 200)
        template.refresh_from_db()
        self.assertEqual((template.show_order_number, template.show_customer_name, template.body), (True, False, '再'))
        created = api.post(self.url, self.payload(body='{order_number} {customer_name}'), format='json')
        self.assertEqual(created.status_code, 201)
        fresh = NotificationTemplate.objects.get(name='付款確認')
        self.assertEqual((fresh.show_order_number, fresh.show_customer_name), (False, False))

    def test_flags_rejected_or_cleared_outside_payment_confirmed_email(self):
        api = self.authenticated(self.superuser)
        for event, channel in [('pre_course', 'email'), ('payment_confirmed', 'line'), ('payment_confirmed', 'in_app')]:
            response = api.post(self.url, self.payload(event=event, channel=channel, show_customer_name=True), format='json')
            self.assertEqual(response.status_code, 400, (event, channel))
            self.assertIn('show_customer_name', response.data)
        self.assertEqual(api.post(self.url, self.payload(show_order_number='maybe'), format='json').status_code, 400)
        self.assertEqual(api.post(self.url, self.payload(show_order_number=None), format='json').status_code, 400)
        template = NotificationTemplate.objects.create(
            client=self.tenant, campus=self.campus_a, name='切', event='payment_confirmed', channel='email',
            subject='s', body='b', show_order_number=True, show_customer_name=True)
        self.assertEqual(api.patch(f'{self.url}{template.pk}/', {'channel': 'line'}, format='json').status_code, 200)
        template.refresh_from_db()
        self.assertEqual((template.show_order_number, template.show_customer_name), (False, False))
