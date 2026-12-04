import os
import smtplib
import socket
from datetime import timedelta
from email.utils import formataddr
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from API.staff_positions import position_permissions, usable_permissions
from Client.email_settings import EmailSettingsError, save_configuration
from Client.models import Client, ClientOutboundEmailSettings
from Client.outbound_email import LOCAL_BACKENDS, PublicSMTP, send_tenant_email, uses_local_email_backend
from Control.models import TenantStaffMembership, TenantStaffPosition
from Resorts.models import Campus

SMTP_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
TEST_PASSWORD = 'synthetic-application-password'
CANDIDATE = {
    'from_email': 'alias@example.test',
    'from_display_name': '雪地測試',
    'smtp_user': 'smtp@example.test',
    'smtp_password': TEST_PASSWORD,
}


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailSettingsAPITests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(internal_code='snowland', name='Test school')
        self.other = Client.objects.create(internal_code='other', name='Other school')
        self.staff = self.operator('settings-admin')
        self.api = APIClient()
        self.api.force_authenticate(self.staff.user)
        self.url = '/api/admin/snowland/email-settings/'

    def operator(self, username, **fields):
        user = User.objects.create_user(username)
        return TenantStaffMembership.objects.create(user=user, client=self.tenant, **{
            'is_manager': True, 'role': 'hq_admin', 'all_campuses': True,
            'admin_permissions': ['email_settings'], **fields,
        })

    def row(self):
        return ClientOutboundEmailSettings.objects.get(client=self.tenant)

    def current(self):
        response = self.api.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.data['data']

    def patch_settings(self, **payload):
        return self.api.patch(self.url, {'updated_at': self.current()['updated_at'], **payload}, format='json')

    def test_send(self, values=None):
        return self.api.post(self.url + 'test/', {
            'updated_at': self.current()['updated_at'], **(CANDIDATE if values is None else values),
        }, format='json')

    def assert_safe(self, response):
        text = response.content.decode()
        self.assertNotIn(TEST_PASSWORD, text)
        self.assertNotIn('"smtp_password":', text)
        self.assertNotIn('fingerprint', text)

    def test_permission_applies_to_every_method_and_position_defaults(self):
        self.assertNotIn('email_settings', position_permissions(TenantStaffPosition(role='hq_admin', all_campuses=True)))
        self.assertNotIn('email_settings', usable_permissions(['email_settings'], 'assistant', True))
        self.assertNotIn('email_settings', usable_permissions(['email_settings'], 'hq_admin', False))
        campus = Campus.objects.create(client=self.tenant, name='Test campus', code='test')
        limited = self.operator('limited', all_campuses=False)
        limited.campuses.add(campus)
        for user, code in (
            (None, 'snowland'), (self.staff.user, 'other'),
            (self.operator('defaults', admin_permissions=None).user, 'snowland'),
            (self.operator('without-grant', admin_permissions=[]).user, 'snowland'),
            (self.operator('assistant', role='assistant').user, 'snowland'),
            (self.operator('campus-manager', role='campus_manager').user, 'snowland'),
            (self.operator('coach', role='coach', is_manager=False, is_coach=True).user, 'snowland'),
            (limited.user, 'snowland'),
        ):
            with self.subTest(user_id=getattr(user, 'pk', None), tenant=code):
                self.api.force_authenticate(user)
                path = f'/api/admin/{code}/email-settings/'
                self.assertEqual(self.api.get(path).status_code, 403)
                self.assertEqual(self.api.patch(path, {}, format='json').status_code, 403)
                self.assertEqual(self.api.post(path + 'test/', {}, format='json').status_code, 403)
        self.assertFalse(ClientOutboundEmailSettings.objects.exists())

    @patch('API.email_settings.send_tenant_email')
    def test_superuser_coach_without_position_grant_can_manage_tenant_email_settings(self, send):
        user = User.objects.create_superuser('superuser-coach')
        TenantStaffMembership.objects.create(
            user=user, client=self.tenant, role='coach', is_coach=True, is_manager=False,
            all_campuses=False, admin_permissions=[],
        )
        save_configuration(self.other, {'updated_at': None, 'from_display_name': 'Other sender'})
        self.api.force_authenticate(user)

        self.assertEqual(self.current()['from_display_name'], '')
        self.assertEqual(self.test_send().status_code, 200)
        self.assertEqual(send.call_args.kwargs['client_id'], self.tenant.pk)
        self.assertEqual(self.patch_settings(from_display_name='School sender').status_code, 200)
        self.assertEqual(self.current()['from_display_name'], 'School sender')
        self.assertEqual(ClientOutboundEmailSettings.objects.get(client=self.other).from_display_name, 'Other sender')
        self.assertEqual(self.api.get('/api/admin/missing/email-settings/').status_code, 403)

    def test_session_writes_require_csrf_and_authorized_get_sets_cookie(self):
        api = APIClient(enforce_csrf_checks=True)
        api.force_login(self.staff.user)
        response = api.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(api.patch(self.url, {'updated_at': None}, format='json').status_code, 403)
        self.assertEqual(api.post(self.url + 'test/', {}, format='json').status_code, 403)
        self.assertEqual(api.patch(self.url, {'updated_at': None}, format='json',
                                   HTTP_X_CSRFTOKEN=api.cookies['csrftoken'].value).status_code, 200)

    @patch.dict(os.environ, clear=True)
    @override_settings(EMAIL_BACKEND=SMTP_BACKEND)
    @patch('Client.outbound_email.TenantSMTPBackend.send_messages', autospec=True, return_value=1)
    def test_settings_work_without_email_secrets_and_test_unlocks_saved_sender(self, send):
        initial = self.current()
        self.assertFalse(initial['configured'])
        self.assertEqual((initial['smtp_host'], initial['smtp_port'], initial['smtp_mode']),
                         ('smtp.gmail.com', 587, 'starttls'))
        failure = self.patch_settings(enabled=True, **CANDIDATE)
        self.assertEqual(failure.data['data']['reason'], 'test_required')
        self.assert_safe(failure)

        result = self.test_send()
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['msg'], 'SMTP 已接受，請查收')
        backend, messages = send.call_args.args
        self.assertEqual((backend.host, backend.port, backend.use_tls, backend.use_ssl, backend.timeout),
                         ('smtp.gmail.com', 587, True, False, 15))
        self.assertEqual(backend.username, CANDIDATE['smtp_user'])
        self.assertTrue(backend.password == TEST_PASSWORD)
        self.assertEqual(messages[0].to, [CANDIDATE['from_email']])
        self.assertEqual(messages[0].from_email, formataddr((CANDIDATE['from_display_name'], CANDIDATE['from_email'])))
        row = self.row()
        self.assertFalse(row.enabled or row.from_email or row.smtp_password)
        self.assertTrue(row.pending_test_fingerprint)
        self.assert_safe(result)
        untested = self.patch_settings(**{**CANDIDATE, 'enabled': True, 'smtp_password': 'synthetic-replacement'})
        self.assertEqual(untested.data['data']['reason'], 'test_required')

        stale = self.api.patch(self.url, {'updated_at': initial['updated_at'], **CANDIDATE}, format='json')
        self.assertEqual(stale.status_code, 409)
        saved = self.patch_settings(enabled=True, **CANDIDATE)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertTrue(saved.data['data']['password_set'] and saved.data['data']['tested'])
        row = self.row()
        self.assertTrue(row.enabled)
        self.assertTrue(row.smtp_password == TEST_PASSWORD)
        self.assertFalse(row.pending_test_fingerprint)
        self.assert_safe(saved)
        current = self.api.get(self.url)
        self.assertTrue(current.data['data']['password_set'])
        self.assert_safe(current)

        message = EmailMessage('Test', 'Body', to=['member@example.test'])
        self.assertEqual(send_tenant_email(message, client_id=self.tenant.pk), 1)
        backend, messages = send.call_args.args
        self.assertTrue(backend.password == TEST_PASSWORD)
        self.assertEqual(messages, [message])
        self.assertEqual(message.from_email, formataddr((CANDIDATE['from_display_name'], CANDIDATE['from_email'])))

        send.reset_mock()
        # Testing replacement credentials never switches off the current sender.
        self.assertEqual(self.test_send({**CANDIDATE, 'smtp_user': 'new@example.test'}).status_code, 200)
        self.assertTrue(self.row().enabled)
        self.assertEqual(self.row().smtp_user, CANDIDATE['smtp_user'])

    @patch('Client.outbound_email.TenantSMTPBackend.send_messages', return_value=1)
    def test_blank_reuses_password_but_identity_changes_require_new_password(self, send):
        self.assertEqual(self.patch_settings(**CANDIDATE).status_code, 200)
        self.assertTrue(self.row().smtp_password == TEST_PASSWORD)
        self.assertEqual(self.patch_settings(smtp_password='  ').status_code, 200)
        self.assertTrue(self.row().smtp_password == TEST_PASSWORD)
        for change in ({'smtp_user': 'new@example.test'}, {'smtp_mode': 'ssl', 'smtp_port': 465}):
            for response in (self.patch_settings(**change), self.test_send(change)):
                self.assertEqual(response.data['data']['reason'], 'password_required')
        send.assert_not_called()

        self.assertEqual(self.test_send({}).status_code, 200)
        self.assertTrue(self.patch_settings(enabled=True).data['data']['enabled'])
        refused = self.patch_settings(from_display_name='已變更', enabled=True)
        self.assertEqual(refused.data['data']['reason'], 'test_required')
        changed = self.patch_settings(from_display_name='已變更').data['data']
        self.assertFalse(changed['enabled'] or changed['tested'])
        self.assertTrue(changed['password_set'])
        self.assertEqual(self.test_send({}).status_code, 200)
        self.assertTrue(self.patch_settings(enabled=True).data['data']['enabled'])
        cleared = self.patch_settings(clear_password=True).data['data']
        self.assertFalse(cleared['enabled'] or cleared['password_set'] or cleared['tested'])
        self.assertFalse(self.row().smtp_password)

    @patch('Client.outbound_email.TenantSMTPBackend.send_messages', autospec=True)
    def test_non_ascii_password_is_rejected_without_echo_or_connection(self, send):
        for kind, password in (
            ('trailing non-breaking space', TEST_PASSWORD + '\u00a0'),
            ('non-breaking space only', '\u00a0'),
            ('full-width letters', 'ＱＡ測試'),
        ):
            with self.subTest(kind=kind):
                candidate = {**CANDIDATE, 'smtp_password': password}
                for response in (self.patch_settings(**candidate), self.test_send(candidate)):
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.data['data'], {
                        'reason': 'invalid_smtp_password', 'field': 'smtp_password',
                    })
                    self.assertIn('不換行空白', response.data['msg'])
                    self.assertFalse(password in response.content.decode())
        self.assertFalse(ClientOutboundEmailSettings.objects.exists())
        send.assert_not_called()

    @patch('Client.outbound_email.TenantSMTPBackend.send_messages', autospec=True)
    def test_safe_test_results_and_shared_rate_limit(self, send):
        incomplete = self.test_send({})
        self.assertEqual(incomplete.data['data']['reason'], 'settings_incomplete')
        send.assert_not_called()
        sensitive_reply = b'QA server diagnostic with synthetic-application-password'
        send.side_effect = [smtplib.SMTPAuthenticationError(535, sensitive_reply), TimeoutError(TEST_PASSWORD), 0, 0, 0, 1]
        for expected_status, reason in ((502, 'smtp_auth_failed'), (504, 'smtp_timeout')):
            with self.assertLogs('Client.outbound_email', level='WARNING') as logs:
                response = self.test_send()
            self.assertEqual(response.status_code, expected_status)
            self.assertEqual(response.data['data']['reason'], reason)
            self.assertNotIn(TEST_PASSWORD, ' '.join(logs.output))
            self.assertNotIn('QA server diagnostic', ' '.join(logs.output))
            self.assert_safe(response)
        self.assertEqual(self.test_send().status_code, 429)
        second = self.operator('second').user
        self.api.force_authenticate(second)
        self.assertEqual(self.test_send().data['data']['reason'], 'smtp_not_accepted')
        self.assertEqual(self.test_send().status_code, 502)
        self.api.force_authenticate(self.operator('third').user)
        self.assertEqual(self.test_send().status_code, 502)
        self.assertEqual(self.test_send().status_code, 429)
        self.assertEqual(send.call_count, 5)
        self.assertIsNone(self.row().updated_at)
        with patch('Client.email_settings.timezone.now', return_value=timezone.now() + timedelta(minutes=1, seconds=1)):
            self.assertEqual(self.test_send().status_code, 200)

    @patch('Client.outbound_email.TenantSMTPBackend.send_messages', return_value=1)
    def test_stale_success_during_send_cannot_overwrite_a_newer_version(self, send):
        def concurrent_write(messages):
            save_configuration(self.tenant, {'updated_at': None, 'from_display_name': 'new version'})
            return 1
        send.side_effect = concurrent_write
        response = self.test_send()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.row().from_display_name, 'new version')
        self.assertFalse(self.row().pending_test_fingerprint or self.row().enabled)

    @patch('Client.outbound_email.TenantSMTPBackend.send_messages')
    def test_invalid_payloads_are_rejected_without_network(self, send):
        for payload in (
            {'smtp_host': 'localhost'}, {'smtp_host': 'blocked.example.test'},
            {'smtp_host': 'smtp.gmail.com\r\n'}, {'smtp_port': 0}, {'smtp_port': 65536},
            {'smtp_port': '587'}, {'smtp_port': 587.0}, {'smtp_port': True}, {'smtp_port': 465},
            {'smtp_mode': 'plain'}, {'smtp_mode': 'ssl', 'smtp_use_tls': True},
            {'smtp_use_tls': True, 'smtp_use_ssl': True}, {'smtp_user': 'invalid'},
            {'from_email': 'invalid'}, {'from_display_name': 'bad\nBcc:'},
            {'from_display_name': 'x' * 121}, {'from_display_name': '\r\n'},
            {'smtp_password': '\r\n'}, {'smtp_password': TEST_PASSWORD + '\r\n'},
            {'smtp_password': TEST_PASSWORD * 40}, {'pending_test_fingerprint': TEST_PASSWORD},
        ):
            with self.subTest(fields=tuple(payload)):
                for response in (self.patch_settings(**{**CANDIDATE, **payload}), self.test_send({**CANDIDATE, **payload})):
                    self.assertEqual(response.status_code, 400)
                    self.assert_safe(response)
        self.assertFalse(ClientOutboundEmailSettings.objects.exists())
        send.assert_not_called()

    @patch('Client.outbound_email.TenantSMTPBackend.send_messages', autospec=True, return_value=1)
    def test_ssl_mode_uses_465_without_starttls(self, send):
        self.assertEqual(self.test_send({**CANDIDATE, 'smtp_mode': 'ssl', 'smtp_port': 465}).status_code, 200)
        backend = send.call_args.args[0]
        self.assertTrue(backend.use_ssl)
        self.assertFalse(backend.use_tls)
        self.assertEqual(backend.port, 465)

    @override_settings(DEBUG=True)
    @patch('API.email_settings.save_configuration', side_effect=RuntimeError(TEST_PASSWORD))
    def test_unexpected_save_error_does_not_report_credentials_in_debug(self, save):
        with self.assertLogs('Client.outbound_email', level='WARNING') as logs:
            result = self.patch_settings(**CANDIDATE)
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.data['data']['reason'], 'settings_unavailable')
        self.assert_safe(result)
        self.assertNotIn(TEST_PASSWORD, ' '.join(logs.output))


class SMTPDestinationTests(SimpleTestCase):
    def test_only_named_local_backends_bypass_smtp(self):
        for backend in LOCAL_BACKENDS | {SMTP_BACKEND, 'custom.EmailBackend'}:
            with override_settings(EMAIL_BACKEND=backend):
                self.assertEqual(uses_local_email_backend(), backend in LOCAL_BACKENDS)

    @patch('Client.outbound_email.socket.socket')
    @patch('Client.outbound_email.socket.getaddrinfo')
    def test_resolved_private_loopback_link_local_and_metadata_addresses_are_rejected(self, resolve, open_socket):
        smtp = PublicSMTP()
        for host in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '100.100.100.200', '::1', 'fe80::1', '::ffff:192.168.0.1'):
            resolve.return_value = [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('8.8.8.8', 587)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (host, 587)),
            ]
            with self.assertRaisesMessage(EmailSettingsError, 'unsafe_smtp_destination'):
                smtp._get_socket('smtp.gmail.com', 587, 15)
        open_socket.assert_not_called()

    @patch('Client.outbound_email.socket.socket')
    @patch('Client.outbound_email.socket.getaddrinfo')
    def test_connection_pins_checked_address_without_second_resolution(self, resolve, open_socket):
        addr = ('8.8.8.8', 587)
        resolve.return_value = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', addr)]
        smtp = PublicSMTP()
        smtp._get_socket('smtp.gmail.com', 587, 15)
        resolve.assert_called_once_with('smtp.gmail.com', 587, type=socket.SOCK_STREAM)
        open_socket.return_value.connect.assert_called_once_with(addr)


@override_settings(EMAIL_BACKEND=SMTP_BACKEND, EMAIL_HOST='localhost', EMAIL_PORT=25)
class NoPlatformFallbackTests(TestCase):
    @patch('Client.outbound_email.get_connection')
    @patch('Client.outbound_email.TenantSMTPBackend')
    def test_missing_tenant_settings_disabled_and_incomplete_fail_before_connection(self, tenant_backend, default_backend):
        tenant = Client.objects.create(internal_code='snowland', name='Test school')
        message = EmailMessage('Test', 'Body', to=['member@example.test'])

        for client_id, code in ((None, 'tenant_missing'), (tenant.pk, 'settings_missing')):
            with self.assertRaisesMessage(EmailSettingsError, code):
                send_tenant_email(message, client_id=client_id)
        row = ClientOutboundEmailSettings.objects.create(client=tenant, smtp_user='smtp@example.test', from_email='smtp@example.test')
        with self.assertRaisesMessage(EmailSettingsError, 'settings_disabled'):
            send_tenant_email(message, client_id=tenant.pk)
        row.enabled = True
        row.save()
        with self.assertRaisesMessage(EmailSettingsError, 'settings_incomplete'):
            send_tenant_email(message, client_id=tenant.pk)
        tenant_backend.assert_not_called()
        default_backend.assert_not_called()
