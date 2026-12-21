from smtplib import SMTPRecipientsRefused
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMessage
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from Client.models import Client
from Client.outbound_email import _use_sender_message_id_domain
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


@override_settings(EMAIL_BACKEND=SMTP_BACKEND, FRONTEND_URL='https://snowland.tw', PASSWORD_RESET_TIMEOUT=2 * 86400)
class PasswordResetEmailContentTests(SenderAssertions, TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='雪域創遊', internal_code='snowland')
        self.member = User.objects.create_user('reset-content', email='reset-content@example.test')
        self.configure_sender(self.tenant, self.member.pk)

    def send_reset(self, **extra):
        with patch(SMTP_SEND, autospec=True, return_value=1) as send:
            response = APIClient().post('/booking/snowland/api/member-auth/', {
                'action': 'request_reset', 'email': self.member.email,
            }, format='json', **extra)
            self.assertEqual(response.status_code, 200)
            return self.assert_transport(send)

    def test_link_is_https_from_configured_base_even_for_plain_http_request(self):
        message = self.send_reset()  # 測試請求本身是 http，連結仍須用 FRONTEND_URL。
        self.assertRegex(message.body, r'https://snowland\.tw/snowland/membership\?reset_uid=\S+&reset_token=\S+')
        self.assertNotIn('http://', message.body)
        self.assertNotIn('http://', message.alternatives[0][0])

    @override_settings(FRONTEND_URL='http://localhost:3000/')
    def test_local_development_base_url_stays_http(self):
        message = self.send_reset()
        self.assertIn('http://localhost:3000/snowland/membership?reset_uid=', message.body)

    def test_multipart_content_uses_real_token_timeout(self):
        message = self.send_reset()
        html, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, 'text/html')
        for body in (message.body, html):
            self.assertIn('雪域創遊', body)
            self.assertIn('2 天', body)
            self.assertIn('如果不是您本人申請，請忽略這封信', body)
        self.assertIn('重設密碼</a>', html)
        self.assertIn('reset_token=', html)

    @override_settings(PASSWORD_RESET_TIMEOUT=90 * 60)
    def test_validity_follows_setting(self):
        self.assertIn('1 小時 30 分鐘', self.send_reset().body)

    def test_message_id_uses_sender_domain(self):
        message = self.send_reset()
        self.assertRegex(message.extra_headers['Message-ID'], r'^<.+@example\.test>$')

    def test_message_id_not_set_when_sender_has_no_domain(self):
        for sender in ('dev', 'Dev <dev>'):
            with self.subTest(sender=sender):
                message = EmailMessage('s', 'b', sender, ['a@example.test'])
                _use_sender_message_id_domain(message)
                self.assertNotIn('Message-ID', message.extra_headers)

    def test_caller_message_id_is_kept_and_only_one_header_is_sent(self):
        message = EmailMessage('s', 'b', 'a@example.test', ['b@example.test'],
                               headers={'message-id': '<own@example.test>'})
        _use_sender_message_id_domain(message)
        self.assertEqual(message.message().get_all('Message-ID'), ['<own@example.test>'])

    def test_tenant_name_is_escaped_in_html(self):
        self.tenant.name = '<script>alert(1)</script> & "Snow"'
        self.tenant.save()
        html = self.send_reset().alternatives[0][0]
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;Snow&quot;', html)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', DEFAULT_FROM_EMAIL='qa-sender@example.test', FRONTEND_URL='http://localhost:3000')
    def test_default_reset_has_no_signature_slot_and_preserves_brand_and_headers(self):
        response = APIClient().post('/booking/snowland/api/member-auth/',{
            'action':'request_reset','email':self.member.email},format='json')
        self.assertEqual(response.status_code,200)
        message, = mail.outbox
        footer = '如果不是您本人申請，請忽略這封信，您的密碼不會被更改。'
        self.assertEqual(message.subject,'雪域創遊 會員密碼重設')
        self.assertTrue(message.body.startswith('雪域創遊\n\n'))
        self.assertTrue(message.body.endswith(footer+'\n'))
        html, mime = message.alternatives[0]
        self.assertEqual(mime,'text/html')
        self.assertIn('雪域創遊</td>',html)
        self.assertIn(footer+'\n</td>',html)
        self.assertNotIn('SnowLand ski school',message.body+html)
        self.assertEqual(message.message()['From'],'qa-sender@example.test')
        self.assertIsNone(message.message()['Reply-To'])
        self.assertEqual(message.bcc,[])
