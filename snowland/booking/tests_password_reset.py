from smtplib import SMTPRecipientsRefused
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Client.models import Client
from booking.tests_tenant_email_delivery import SMTP_BACKEND, SMTP_SEND, SenderAssertions


@override_settings(EMAIL_BACKEND=SMTP_BACKEND)
class PasswordResetDeliveryTests(SenderAssertions, TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.member = User.objects.create_user('reset-student', email='reset-student@example.test')
        self.api = APIClient()

    def request_reset(self, email):
        response = self.api.post('/booking/snowland/api/member-auth/', {
            'action': 'request_reset', 'email': email,
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {
            'message': '已收到申請。若此信箱已註冊，請查看信箱中的密碼重設信。',
        })

    @patch('django.core.mail.backends.smtp.EmailBackend.open', autospec=True)
    def test_unconfigured_tenant_accepts_request_without_opening_smtp(self, open_smtp):
        with self.assertLogs('Client.outbound_email', level='WARNING') as logs:
            self.request_reset(self.member.email)
        self.assertIn('type=password_reset reason=settings_missing', logs.output[0])
        open_smtp.assert_not_called()

    @patch(SMTP_SEND, autospec=True, return_value=1)
    def test_configured_tenant_sends_only_for_active_member(self, send):
        self.configure_sender(self.tenant, self.member.pk)
        User.objects.create_user('inactive-student', email='inactive@example.test', is_active=False)

        with self.assertNoLogs('Client.outbound_email', level='WARNING'):
            self.request_reset('unknown@example.test')
            self.request_reset('inactive@example.test')
            send.assert_not_called()
            self.request_reset(self.member.email.upper())

        send.assert_called_once()
        message = self.assert_transport(send)
        self.assertEqual(message.to, [self.member.email])
        self.assertIn('/snowland/membership?reset_uid=', message.body)

    @patch(SMTP_SEND, autospec=True)
    def test_smtp_failure_keeps_response_uniform_and_omits_sensitive_details(self, send):
        self.configure_sender(self.tenant, self.member.pk)
        refused = SMTPRecipientsRefused({self.member.email: (550, b'private reply')})

        for result, reason in ((0, 'smtp_not_accepted'), (refused, 'smtp_unavailable')):
            with self.subTest(reason=reason):
                send.side_effect = [result]
                with self.assertLogs('Client.outbound_email', level='WARNING') as logs:
                    self.request_reset(self.member.email)
                self.assertIn(f'type=password_reset reason={reason}', logs.output[0])
                self.assertNotIn(self.member.email, logs.output[0])
                self.assertNotIn('private reply', logs.output[0])
