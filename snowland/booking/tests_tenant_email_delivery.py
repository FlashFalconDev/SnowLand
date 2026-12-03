import os
from datetime import timedelta
from email.utils import formataddr
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_amendment_confirm as amendment_fixtures, tests_operations as order_fixtures
from Client.email_settings import prepare_test, record_test_success, save_configuration
from Client.contact_inbox import send_contact_notification
from Client.models import Client, ClientOutboundEmailSettings, ContactInboxSettings, ContactMessage
from booking import tests_group_qr_notifications as qr_fixtures
from booking.models import NotificationDelivery, NotificationTemplate, Payment
from booking.operations import request_cancellation, schedule_group_notifications

SMTP_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
SMTP_SEND = 'Client.outbound_email.TenantSMTPBackend.send_messages'


class SenderAssertions:
    def configure_sender(self, tenant, actor_id):
        key_env = patch.dict(os.environ, {'EMAIL_SETTINGS_FERNET_KEY': Fernet.generate_key().decode()})
        key_env.start()
        self.addCleanup(key_env.stop)
        self.sender = 'alias@example.test'
        self.username = 'smtp@example.test'
        self.display_name = '測試雪校'
        draft = {
            'updated_at': None, 'from_email': self.sender, 'smtp_user': self.username,
            'from_display_name': self.display_name, 'smtp_password': 'local-synthetic-secret',
        }
        candidate = prepare_test(tenant, actor_id, draft)
        record_test_success(tenant, None, candidate)
        version = ClientOutboundEmailSettings.objects.get(client=tenant).updated_at
        save_configuration(tenant, {**draft, 'updated_at': version, 'enabled': True})

    def assert_transport(self, mocked_send, timeout=15):
        backend, messages = mocked_send.call_args.args
        self.assertEqual(backend.host, 'smtp.gmail.com')
        self.assertEqual((backend.port, backend.use_tls, backend.use_ssl, backend.username, backend.timeout),
                         (587, True, False, self.username, timeout))
        self.assertEqual(messages[0].from_email, formataddr((self.display_name, self.sender)))
        return messages[0]


@override_settings(EMAIL_BACKEND=SMTP_BACKEND, EMAIL_HOST='localhost', EMAIL_PORT=25,
                   SNOWLAND_PUBLIC_PAYMENT_URL='https://example.test/snowland/payment')
class TenantEmailDeliveryTests(SenderAssertions, TestCase):
    def setUp(self):
        order_fixtures.OperationsTests.setUp(self)
        self.configure_sender(self.client_tenant, self.user.pk)

    @patch(SMTP_SEND, autospec=True, return_value=1)
    def test_password_reset_uses_request_tenant_and_keeps_generic_failure_response(self, send):
        api = APIClient()
        other = Client.objects.create(internal_code='other', name='Other school')
        payload = {'action': 'request_reset', 'email': self.user.email}
        result = api.post('/booking/snowland/api/member-auth/', payload, format='json')
        self.assertEqual(result.status_code, 200)
        message = self.assert_transport(send)
        self.assertEqual(message.to, [self.user.email])
        self.assertIn('/snowland/membership?reset_uid=', message.body)
        with self.assertLogs('Client.outbound_email', 'WARNING') as logs:
            missing = api.post('/booking/other/api/member-auth/', payload, format='json')
        self.assertEqual(result.data, missing.data)
        self.assertIn(f'client_id={other.pk} type=password_reset reason=settings_missing', logs.output[0])
        send.assert_called_once()
        send.side_effect = TimeoutError('SMTP response with sensitive content')
        with self.assertLogs('Client.outbound_email', 'WARNING') as logs:
            timeout = api.post('/booking/snowland/api/member-auth/', payload, format='json')
        self.assertEqual(result.data, timeout.data)
        self.assertIn('reason=smtp_timeout', logs.output[0])
        self.assertNotIn(self.user.email, logs.output[0])
        self.assertNotIn('sensitive content', logs.output[0])

    @patch(SMTP_SEND, autospec=True, return_value=1)
    def test_legacy_account_reset_sends_only_when_the_tenant_is_unambiguous(self, send):
        # The real MySQL migration graph seeds an active platform support Client.
        Client.objects.exclude(pk=self.client_tenant.pk).update(is_active=False)
        url = '/accounts/password/reset/'
        payload = {'email': self.user.email}
        single = self.client.post(url, payload)
        self.assertEqual(single.status_code, 302)
        send.assert_called_once()
        self.assertEqual(self.assert_transport(send).to, [self.user.email])

        Client.objects.create(internal_code='other', name='Other school')
        with self.assertLogs('Client.outbound_email', 'WARNING') as logs:
            ambiguous = self.client.post(url, payload)
        self.assertEqual(ambiguous.status_code, single.status_code)
        self.assertEqual(ambiguous.url, single.url)
        self.assertIn('type=legacy_account_email reason=tenant_missing', logs.output[0])
        send.assert_called_once()

    @patch(SMTP_SEND, autospec=True, return_value=1)
    def test_manual_mail_and_payment_link_share_tenant_transport_and_dedupe(self, send):
        api = APIClient()
        api.force_authenticate(User.objects.create_superuser('test-email-admin'))
        url = f'/api/admin/snowland/orders/{self.group.pk}/send-email/'
        data = {'recipient_email': self.user.email, 'subject': 'QA', 'message': 'QA manual',
                'request_key': str(uuid4())}
        self.assertEqual(api.post(url, data, format='json').status_code, 200)
        self.assertEqual(api.post(url, data, format='json').status_code, 200)
        self.assertEqual(self.assert_transport(send).to, [self.user.email])
        send.assert_called_once()
        send.reset_mock()

        api.force_authenticate(self.user)
        Payment.objects.create(reservation_group=self.group, user=self.user, status='unpaid')
        self.assertEqual(api.post('/booking/api/payment_gmail/', {
            'group_id': self.group.pk, 'gmail': self.user.email, 'request_key': str(uuid4()),
        }, format='json').status_code, 200)
        self.assertIn('/snowland/payment?', self.assert_transport(send).body)
        self.assertEqual(NotificationDelivery.objects.filter(payload__has_key='in_app_mirror_of').count(), 2)

    @patch(SMTP_SEND, autospec=True, return_value=1)
    def test_contact_uses_message_tenant_and_10_second_timeout(self, send):
        ContactInboxSettings.objects.create(client=self.client_tenant, notify_enabled=True, notify_emails=['staff@example.test'])
        contact = ContactMessage.objects.create(client=self.client_tenant, submission_id=uuid4(),
            name='QA', email='visitor@example.test', subject='QA', message='QA private message', notification_status='pending')
        send_contact_notification(contact.pk)
        contact.refresh_from_db()
        self.assertEqual(contact.notification_status, 'sent')
        message = self.assert_transport(send, timeout=10)
        self.assertEqual(message.to, ['staff@example.test'])
        self.assertNotIn(contact.message, message.body)

    @patch(SMTP_SEND, autospec=True)
    def test_job_keeps_expiry_and_order_state_when_mail_fails(self, send):
        # This is the same expiry function used by the #134 scheduled command.
        now = timezone.now()
        self.reservation.status = 'auto_assigned'
        self.reservation.save(update_fields=['status'])
        payment = Payment.objects.create(reservation_group=self.group, user=self.user,
                                         status='unpaid', expires_at=now - timedelta(seconds=5))
        for event in ('order_created', 'payment_confirmed'):
            NotificationTemplate.objects.create(client=self.client_tenant, name=event, event=event,
                                               channel='email', subject='QA', body='QA')
            self.assertTrue(schedule_group_notifications(self.group, event))
        send.side_effect = [RuntimeError('SMTP sensitive diagnostic'), 0]
        with self.assertLogs('Client.outbound_email', 'WARNING') as logs:
            call_command('process_snowland_jobs', stdout=StringIO())
        payment.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertEqual(payment.status, 'expired')
        self.assertEqual(self.reservation.status, 'cancelled')
        self.assertEqual(set(NotificationDelivery.objects.values_list('status', 'error_message')), {
            ('failed', 'smtp_unavailable'), ('failed', 'smtp_not_accepted'),
        })
        self.assert_transport(send)
        self.assertNotIn('SMTP sensitive diagnostic', ' '.join(logs.output))

    @patch(SMTP_SEND, autospec=True, side_effect=TimeoutError('private SMTP diagnostic'))
    def test_cancellation_request_stays_saved_with_failed_admin_notice(self, send):
        self.client_tenant.order_management_email = 'admin@example.test'
        self.client_tenant.save(update_fields=['order_management_email'])
        Payment.objects.create(reservation_group=self.group, user=self.user, status='paid')
        with self.captureOnCommitCallbacks(execute=True):
            cancellation = request_cancellation(self.group, reason='schedule', require_paid=True, user=self.user,
                bank={'bank_name': 'QA', 'account_number': 'QA', 'account_holder': 'QA'})
        cancellation.refresh_from_db()
        self.assertEqual(cancellation.status, 'requested')
        self.assertEqual(NotificationDelivery.objects.get(group=self.group).status, 'failed')
        self.assertEqual(self.assert_transport(send).to, ['admin@example.test'])

    @patch(SMTP_SEND)
    def test_legacy_job_without_order_tenant_records_failure_before_network(self, send):
        template = NotificationTemplate.objects.create(client=self.client_tenant, name='QA', event='order_created',
                                                        channel='email', subject='QA', body='QA')
        self.group.client = None
        self.group.save(update_fields=['client'])
        delivery = NotificationDelivery.objects.create(template=template, group=self.group,
            scheduled_at=timezone.now(), recipient=self.user.email, status='scheduled')
        with self.assertLogs('Client.outbound_email', 'WARNING') as logs:
            call_command('process_snowland_jobs', stdout=StringIO())
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.error_message), ('failed', 'tenant_missing'))
        self.assertIn('type=order_created reason=tenant_missing', logs.output[0])
        send.assert_not_called()


@override_settings(EMAIL_BACKEND=SMTP_BACKEND)
class TenantQRDeliveryTests(SenderAssertions, TestCase):
    template = qr_fixtures.GroupQRNotificationTests.template
    jobs = qr_fixtures.GroupQRNotificationTests.jobs

    def setUp(self):
        qr_fixtures.GroupQRNotificationTests.setUp(self)
        self.configure_sender(self.tenant, self.owner.pk)

    @patch(SMTP_SEND, autospec=True, return_value=1)
    def test_background_inline_qr_uses_tenant_from_and_syncs_inbox_once(self, send):
        template = self.template()
        self.jobs()
        self.jobs()
        self.assertEqual(send.call_count, 3)
        message = self.assert_transport(send)
        self.assertEqual(message.attachments[0].get_payload(decode=True), self.png)
        self.assertIn('cid:', message.alternatives[0][0])
        self.assertEqual(template.deliveries.filter(payload__has_key='in_app_mirror_of').count(), 3)


@override_settings(EMAIL_BACKEND=SMTP_BACKEND)
class TenantAmendmentDeliveryTests(SenderAssertions, TestCase):
    def setUp(self):
        amendment_fixtures.OrderAmendmentConfirmTests.setUp(self)
        self.manager.email = 'owner@example.test'
        self.manager.save(update_fields=['email'])
        self.configure_sender(self.tenant, self.manager.pk)

    @patch(SMTP_SEND, autospec=True, side_effect=TimeoutError('private SMTP diagnostic'))
    def test_amendment_commit_survives_failed_tenant_email(self, send):
        draft = amendment_fixtures.OrderAmendmentConfirmTests.body(self)
        response = self.api.post(self.url_confirm, draft, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['data']['notification']['email'], 'failed')
        self.assertEqual(self.assert_transport(send).to, [self.manager.email])
        self.assertEqual(NotificationDelivery.objects.get(template__channel='in_app').status, 'sent')
        failure = NotificationDelivery.objects.get(template__channel='email')
        self.assertEqual(failure.status, 'failed')
        self.assertNotIn('private SMTP diagnostic', failure.error_message)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.number_of_people, 2)