from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from Client.email_policy import (
    PolicyError, bcc_for, clean_addresses, clean_management_emails, parse_management_emails, reset_texts_for,
    validate_reset_text,
)
from Client.models import Client, ClientEmailPolicy
from Control.models import TenantStaffMembership
from booking.email_dispatch import NOT_BEFORE_ENV
from booking.management.commands.process_snowland_jobs import Command
from booking.models import NotificationDelivery, NotificationTemplate, Payment
from booking.operations import payment_confirmation_timestamp
from booking.order_management_notices import prepare_management_notice
from booking.password_reset_email import build_password_reset_message, default_texts, preview_password_reset

LOCMEM = 'django.core.mail.backends.locmem.EmailBackend'


class ValidationTests(SimpleTestCase):
    def reject(self, key, value):
        with self.assertRaises(PolicyError, msg=value):
            validate_reset_text(key, value)

    def test_length_limits(self):
        self.assertEqual(validate_reset_text('subject', '字' * 80), '字' * 80)
        self.reject('subject', '字' * 81)
        self.assertEqual(validate_reset_text('button', '字' * 20), '字' * 20)
        self.reject('button', '字' * 21)
        self.reject('intro', '字' * 301)

    def test_control_characters_urls_and_angle_brackets_are_rejected(self):
        for value in ('第一行\n第二行', 'a\rb', 'a\tb', 'a\x00b', 'a b'):
            self.reject('intro', value)
        for value in ('請看 http://evil.test', 'https://evil.test', 'www.evil.test', 'evil.com 點我', '//evil.test'):
            self.reject('footer', value)
        self.reject('intro', '<b>粗體</b>')
        self.reject('footer', 'a > b')

    def test_validity_is_required_and_blank_means_default(self):
        self.reject('validity_line', '連結很快失效')
        self.assertEqual(validate_reset_text('validity_line', ' 有效 {validity} '), '有效 {validity}')
        self.assertEqual(validate_reset_text('intro', '   '), '')
        self.assertEqual(validate_reset_text('intro', None), '')

    def test_copy_addresses_rules(self):
        self.assertEqual(clean_addresses([' A@Example.com ', 'a@example.com', 'b@example.com'], 'copy_emails'),
                         ['a@example.com', 'b@example.com'])
        for bad in ('not-an-email', 'a@example.com,b@example.com', 'a@example.com\nb@example.com', 'a b@example.com'):
            with self.assertRaises(PolicyError, msg=bad):
                clean_addresses([bad], 'copy_emails')
        with self.assertRaises(PolicyError):
            clean_addresses([f'u{i}@example.com' for i in range(4)], 'copy_emails')

    def test_management_emails_single_old_value_and_up_to_three(self):
        self.assertEqual(clean_management_emails('Old@Example.com'), 'old@example.com')
        self.assertEqual(clean_management_emails('a@example.com, b@example.com\nc@example.com'),
                         'a@example.com,b@example.com,c@example.com')
        self.assertEqual(clean_management_emails(''), '')
        with self.assertRaises(PolicyError):
            clean_management_emails('a@example.com,b@example.com,c@example.com,d@example.com')
        with self.assertRaises(PolicyError):
            clean_management_emails('a@example.com,nope')
        self.assertEqual(parse_management_emails('old@example.com'), ['old@example.com'])
        self.assertEqual(parse_management_emails('a@example.com,bad,b@example.com'), ['a@example.com', 'b@example.com'])


@override_settings(EMAIL_BACKEND=LOCMEM)
class PolicyAPITests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(internal_code='snowland', name='雪地學校')
        self.staff = self.operator('policy-admin')
        self.api = APIClient()
        self.api.force_authenticate(self.staff.user)
        self.url = '/api/admin/snowland/email-policy/'

    def operator(self, username, **fields):
        user = User.objects.create_user(username)
        return TenantStaffMembership.objects.create(user=user, client=self.tenant, **{
            'is_manager': True, 'role': 'hq_admin', 'all_campuses': True,
            'admin_permissions': ['email_settings'], **fields,
        })

    def test_permission_denied_without_email_settings(self):
        other = self.operator('no-grant', admin_permissions=[])
        api = APIClient()
        api.force_authenticate(other.user)
        for method, url in (('get', self.url), ('put', self.url), ('post', self.url + 'preview/'),
                            ('post', self.url + 'restore/')):
            self.assertEqual(getattr(api, method)(url, {}, format='json').status_code, 403, url)
        self.assertFalse(ClientEmailPolicy.objects.exists())

    def test_get_defaults_without_row_then_save_and_restore(self):
        data = self.api.get(self.url).data['data']
        self.assertEqual(data['texts']['subject'], '')
        self.assertEqual(data['defaults']['subject'], '{brand} 會員密碼重設')
        self.assertEqual(data['copy_emails'], [])
        self.assertEqual(data['copy_events'], {'order_created': True, 'payment_confirmed': True, 'amendment_notice': True})
        response = self.api.put(self.url, {
            'texts': {'subject': ' 歡迎 {brand} ', 'button': ''},
            'copy_emails': ['Lily@Example.com'], 'copy_events': {'payment_confirmed': False},
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        saved = response.data['data']
        self.assertEqual(saved['texts']['subject'], '歡迎 {brand}')
        self.assertEqual(saved['copy_emails'], ['lily@example.com'])
        self.assertFalse(saved['copy_events']['payment_confirmed'])
        self.assertTrue(saved['copy_events']['order_created'])
        self.assertEqual(ClientEmailPolicy.objects.get().updated_by, self.staff.user)
        self.api.put(self.url, {'texts': {'subject': '甲', 'intro': '乙'}}, format='json')
        restored = self.api.post(self.url + 'restore/', {'key': 'subject'}, format='json').data['data']
        self.assertEqual(restored['texts']['subject'], '')
        self.assertEqual(restored['texts']['intro'], '乙')
        self.assertEqual(self.api.post(self.url + 'restore/', {}, format='json').data['data']['texts']['intro'], '')
        self.assertEqual(self.api.post(self.url + 'restore/', {'key': 'bogus'}, format='json').status_code, 400)

    def test_invalid_input_is_rejected_and_nothing_saved(self):
        for payload in ({'texts': {'intro': 'see https://evil.test'}}, {'texts': {'validity_line': '沒有變數'}},
                        {'texts': {'subject': 'x' * 81}}, {'texts': {'bogus': 'x'}},
                        {'copy_emails': ['a@example.com', 'b@example.com', 'c@example.com', 'd@example.com']},
                        {'copy_emails': ['bad']}, {'copy_events': {'order_created': 'yes'}}, {'other': 1}):
            response = self.api.put(self.url, payload, format='json')
            self.assertEqual(response.status_code, 400, payload)
        self.assertFalse(ClientEmailPolicy.objects.exists())

    def test_invalid_restore_leaves_no_row(self):
        for payload in ({'key': 'bogus'}, {'key': 'subject; drop'}):
            self.assertEqual(self.api.post(self.url + 'restore/', payload, format='json').status_code, 400)
        self.assertFalse(ClientEmailPolicy.objects.exists())

    def test_other_tenant_is_isolated(self):
        other = Client.objects.create(internal_code='other', name='別校')
        self.assertEqual(self.api.put(self.url, {
            'texts': {'subject': '甲校專用'}, 'copy_emails': ['a-copy@example.com']}, format='json').status_code, 200)
        for method, url in (('get', '/api/admin/other/email-policy/'), ('put', '/api/admin/other/email-policy/'),
                            ('post', '/api/admin/other/email-policy/preview/'),
                            ('post', '/api/admin/other/email-policy/restore/')):
            self.assertEqual(getattr(self.api, method)(url, {}, format='json').status_code, 403, url)
        self.assertFalse(ClientEmailPolicy.objects.filter(client=other).exists())
        self.assertEqual(reset_texts_for(other.pk)['subject'], default_texts()['subject'])
        self.assertEqual(bcc_for(other.pk, 'order_created', 'x@example.com'), [])
        message = build_password_reset_message('別校', 'other', 'uid', 'tok', 'm@example.test', client_id=other.pk)
        self.assertEqual(message.subject, '別校 會員密碼重設')

    def test_session_writes_require_csrf(self):
        api = APIClient(enforce_csrf_checks=True)
        api.force_login(self.staff.user)
        self.assertEqual(api.get(self.url).status_code, 200)
        self.assertEqual(api.put(self.url, {'texts': {'subject': 'x'}}, format='json').status_code, 403)
        self.assertEqual(api.post(self.url + 'restore/', {}, format='json').status_code, 403)
        self.assertEqual(api.post(self.url + 'preview/', {}, format='json').status_code, 403)
        self.assertFalse(ClientEmailPolicy.objects.exists())
        token = api.cookies['csrftoken'].value
        self.assertEqual(api.put(self.url, {'texts': {'subject': 'x'}}, format='json',
                                 HTTP_X_CSRFTOKEN=token).status_code, 200)

    def test_preview_sends_nothing_and_escapes(self):
        mail.outbox.clear()
        response = self.api.post(self.url + 'preview/', {'texts': {'button': '前往', 'footer': '請小心&謹慎'}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        html = response.data['data']['html']
        self.assertIn('>前往</a>', html)
        self.assertIn('請小心&amp;謹慎', html)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(ClientEmailPolicy.objects.exists())
        self.assertEqual(self.api.post(self.url + 'preview/', {'texts': {'intro': '<script>'}}, format='json').status_code, 400)


@override_settings(EMAIL_BACKEND=LOCMEM)
class PasswordResetTextTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(internal_code='snowland', name='雪地學校')

    def build(self, client_id=None):
        return build_password_reset_message('雪地學校', 'snowland', 'uid', 'tok', 'member@example.test', client_id=client_id)

    def html(self, message):
        return message.alternatives[0][0]

    def test_defaults_match_current_strings(self):
        message = self.build(self.tenant.pk)
        self.assertEqual(message.subject, '雪地學校 會員密碼重設')
        html = self.html(message)
        for text in ('我們收到有人為此電子郵件申請重設「雪地學校」會員密碼。請按下方按鈕設定新的密碼。', '>重設密碼</a>',
                     '若按鈕無法開啟，請複製以下完整連結到瀏覽器：', '內有效，逾期請重新申請。',
                     '如果不是您本人申請，請忽略這封信，您的密碼不會被更改。'):
            self.assertIn(text, html)
        self.assertEqual(self.build().subject, message.subject)
        self.assertIn('請開啟以下連結，設定新的密碼：', message.body)
        self.assertEqual(message.bcc, [])

    def test_override_applies_and_is_escaped_with_variables(self):
        ClientEmailPolicy.objects.create(client=self.tenant, texts={
            'subject': '{brand} 重設', 'button': '馬上重設', 'validity_line': '{validity}內有效 & 請把握',
            'intro': '嗨 {brand} 會員 {unknown}'})
        message = self.build(self.tenant.pk)
        self.assertEqual(message.subject, '雪地學校 重設')
        html = self.html(message)
        self.assertIn('>馬上重設</a>', html)
        self.assertIn('內有效 &amp; 請把握', html)
        self.assertIn('嗨 雪地學校 會員 {unknown}', html)
        self.assertIn('嗨 雪地學校 會員 {unknown}', message.body)
        self.assertIn('http', html)  # 連結仍由程式產生

    def test_variables_apply_to_all_six_texts_in_text_and_html(self):
        ClientEmailPolicy.objects.create(client=self.tenant, texts={
            'subject': 'S{brand}', 'intro': 'I{brand}', 'button': 'B{brand}',
            'fallback_hint': 'H{brand}{validity}', 'validity_line': 'V{brand}[{validity}]&',
            'footer': 'F{brand}{validity}'})
        message = self.build(self.tenant.pk)
        html = self.html(message)
        self.assertNotIn('{brand}', html + message.body)
        self.assertNotIn('{validity}', html + message.body)
        for text in ('>B雪地學校</a>', 'H雪地學校', 'F雪地學校', 'V雪地學校[<strong>', '</strong>]&amp;'):
            self.assertIn(text, html)
        for text in ('H雪地學校', 'F雪地學校', 'V雪地學校['):
            self.assertIn(text, message.body)
        self.assertEqual(message.subject, 'S雪地學校')

    def test_brand_with_markup_is_escaped_in_html(self):
        message = build_password_reset_message('A&B', 'snowland', 'uid', 'tok', 'm@example.test',
                                               texts={**default_texts(), 'footer': '{brand}'})
        self.assertIn('A&amp;B', self.html(message))

    def test_corrupt_stored_values_fall_back_to_default(self):
        ClientEmailPolicy.objects.create(client=self.tenant, texts={
            'subject': 'x\ny', 'intro': '<script>alert(1)</script>', 'button': 5, 'footer': 'see http://evil.test',
            'validity_line': '沒有變數', 'fallback_hint': '合法的備用說明'})
        texts = reset_texts_for(self.tenant.pk)
        self.assertEqual(texts['subject'], default_texts()['subject'])
        self.assertEqual(texts['intro'], default_texts()['intro'])
        self.assertEqual(texts['button'], '重設密碼')
        self.assertEqual(texts['footer'], default_texts()['footer'])
        self.assertEqual(texts['validity_line'], default_texts()['validity_line'])
        self.assertEqual(texts['fallback_hint'], '合法的備用說明')
        ClientEmailPolicy.objects.filter(client=self.tenant).update(texts=['not', 'a', 'dict'])
        self.assertEqual(reset_texts_for(self.tenant.pk), default_texts())
        self.assertNotIn('<script>', self.html(self.build(self.tenant.pk)))

    def test_password_reset_request_never_gets_bcc(self):
        ClientEmailPolicy.objects.create(client=self.tenant, copy_emails=['lily@example.com'])
        User.objects.create_user('reset-member', email='member@example.test')
        with patch('booking.api_views.send_tenant_email') as send:
            response = APIClient().post('/booking/snowland/api/member-auth/', {
                'action': 'request_reset', 'email': 'member@example.test'}, format='json')
        self.assertEqual(response.status_code, 200)
        sent = send.call_args.args[0]
        self.assertEqual(sent.to, ['member@example.test'])
        self.assertEqual(sent.bcc, [])
        self.assertEqual(preview_password_reset({}, '品牌')['subject'], '品牌 會員密碼重設')


@override_settings(EMAIL_BACKEND=LOCMEM)
class CopyRecipientTests(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.tenant = self.client_tenant
        self.policy = ClientEmailPolicy.objects.create(
            client=self.tenant, copy_emails=['Lily@Example.com', 'helper@example.com', 'student@example.com'])

    def delivery(self, event, **payload):
        template = NotificationTemplate.objects.create(
            client=self.tenant, campus=self.campus, event=event, channel='email', name=event,
            subject='主旨', body='內容', is_active=True)
        return NotificationDelivery.objects.create(
            template=template, group=self.group, recipient='student@example.com',
            scheduled_at=timezone.now() - timedelta(minutes=1), status='scheduled', payload=payload)

    def send_job(self, delivery):
        now = timezone.now()
        window_start = (now - timedelta(hours=1)).isoformat()
        with (
            patch.dict('os.environ', {NOT_BEFORE_ENV: window_start}),
            patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=1) as send,
            patch.object(Command, '_event_is_applicable', return_value=True),
            patch.object(Command, '_sync_email_in_app'),
        ):
            result = Command()._deliver_due(delivery.pk, now, dry_run=False)
        return result, send

    def test_bcc_for_only_three_events_and_excludes_recipient(self):
        self.assertEqual(bcc_for(self.tenant.pk, 'order_created', 'Student@example.com'),
                         ['lily@example.com', 'helper@example.com'])
        for event in ('pre_course', 'missing_documents', 'password_reset', 'manual', 'shared_class_ready'):
            self.assertEqual(bcc_for(self.tenant.pk, event, 'x@example.com'), [])
        self.assertEqual(bcc_for(None, 'order_created'), [])
        self.assertEqual(bcc_for(self.tenant.pk + 99, 'order_created'), [])

    def test_checkboxes_toggle_each_event(self):
        self.policy.copy_events = {'order_created': False, 'payment_confirmed': True}
        self.policy.save()
        self.assertEqual(bcc_for(self.tenant.pk, 'order_created', 'x@example.com'), [])
        self.assertEqual(len(bcc_for(self.tenant.pk, 'payment_confirmed', 'x@example.com')), 3)
        self.assertEqual(len(bcc_for(self.tenant.pk, 'amendment_notice', 'x@example.com')), 3)

    def test_bad_stored_copy_address_is_skipped_not_fatal(self):
        self.policy.copy_emails = ['bad address', 'good@example.com', 5]
        self.policy.save()
        self.assertEqual(bcc_for(self.tenant.pk, 'order_created', 'x@example.com'), ['good@example.com'])

    def test_order_created_and_payment_confirmed_jobs_use_bcc_and_record_it(self):
        event_at = timezone.now() - timedelta(minutes=1)
        self.group.arrangement_tracked = True
        self.group.first_arranged_at = event_at
        self.group.save(update_fields=['arrangement_tracked', 'first_arranged_at'])
        Payment.objects.create(
            reservation_group=self.group, user=self.user, payment_method='credit_card', status='paid',
        )
        event_us = payment_confirmation_timestamp(event_at)
        for event, timestamp_field in (
            ('order_created', 'first_arranged_at_us'),
            ('payment_confirmed', 'payment_confirmed_at_us'),
        ):
            delivery = self.delivery(event, **{timestamp_field: event_us})
            result, send = self.send_job(delivery)
            self.assertEqual(result, (1, 0), event)
            message = send.call_args.args[0]
            self.assertEqual(message.to, ['student@example.com'])
            self.assertEqual(message.bcc, ['lily@example.com', 'helper@example.com'])
            delivery.refresh_from_db()
            self.assertEqual(delivery.payload['bcc'], ['lily@example.com', 'helper@example.com'])

    def test_other_job_events_have_no_bcc(self):
        delivery = self.delivery('manual')
        result, send = self.send_job(delivery)
        self.assertEqual(result, (1, 0))
        self.assertEqual(send.call_args.args[0].bcc, [])
        delivery.refresh_from_db()
        self.assertNotIn('bcc', delivery.payload)

    def make_order_mail(self, **payload):
        template = NotificationTemplate.objects.create(
            client=self.tenant, campus=self.campus, event='manual', channel='email', name='m',
            subject='主旨', body='內容', is_active=False)
        return NotificationDelivery.objects.create(
            template=template, group=self.group, recipient='student@example.com', scheduled_at=timezone.now(),
            status='sending', payload=payload)

    def test_amendment_receipt_gets_bcc_but_manual_order_mail_does_not(self):
        from API.order_email_notifications import deliver_order_email
        amendment = self.make_order_mail(amendment_notice=True, amendment_id=1)
        manual = self.make_order_mail()
        with patch('booking.amendment_notifications.amendment_delivery_is_current', return_value=True), \
                patch('Client.outbound_email.send_tenant_email', return_value=1) as send, \
                patch('API.order_email_notifications.sync_accounts', return_value=[]):
            self.assertEqual(deliver_order_email(amendment.pk)[0], 200)
            self.assertEqual(deliver_order_email(manual.pk)[0], 200)
        self.assertEqual(send.call_args_list[0].args[0].bcc, ['lily@example.com', 'helper@example.com'])
        self.assertEqual(send.call_args_list[0].args[0].to, ['student@example.com'])
        self.assertEqual(send.call_args_list[1].args[0].bcc, [])
        amendment.refresh_from_db(); manual.refresh_from_db()
        self.assertEqual(amendment.payload['bcc'], ['lily@example.com', 'helper@example.com'])
        self.assertNotIn('bcc', manual.payload)

    def test_group_qr_helper_accepts_bcc_and_returns_none_without_qr(self):
        from booking import group_qr_notifications
        delivery = self.delivery('order_created')
        with patch.object(group_qr_notifications, 'notification_qr_name', return_value=''):
            self.assertIsNone(group_qr_notifications.send_inline_group_qr('s', 'b', delivery, bcc=['x@example.com']))

    def test_management_notice_goes_to_every_address(self):
        self.tenant.order_management_email = 'Old@Example.com,second@example.com'
        self.tenant.save(update_fields=['order_management_email'])
        with patch('Client.outbound_email.send_tenant_email', return_value=1) as send, \
                patch('API.order_email_notifications.sync_accounts', return_value=[]), \
                self.captureOnCommitCallbacks(execute=True):
            prepare_management_notice(self.group, event='report', event_id=1, subject='待對帳', instruction='請核對')
        self.assertEqual(sorted(call.args[0].to[0] for call in send.call_args_list),
                         ['old@example.com', 'second@example.com'])
        self.assertTrue(all(call.args[0].bcc == [] for call in send.call_args_list))

    def test_management_notice_single_legacy_value_still_works(self):
        self.tenant.order_management_email = 'legacy@example.com'
        self.tenant.save(update_fields=['order_management_email'])
        with patch('Client.outbound_email.send_tenant_email', return_value=1) as send, \
                patch('API.order_email_notifications.sync_accounts', return_value=[]), \
                self.captureOnCommitCallbacks(execute=True):
            prepare_management_notice(self.group, event='report', event_id=2, subject='待對帳', instruction='請核對')
        self.assertEqual([call.args[0].to for call in send.call_args_list], [['legacy@example.com']])


@override_settings(EMAIL_BACKEND=LOCMEM)
class PaymentSettingsManagementEmailTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(internal_code='snowland', name='雪地學校')
        user = User.objects.create_superuser('hq', 'hq@example.test', 'pw')
        self.api = APIClient()
        self.api.force_authenticate(user)
        self.url = '/api/admin/snowland/payment-settings/?section=accounts'

    def put(self, value):
        return self.api.put(self.url, {'order_management_email': value}, format='json')

    def test_accepts_old_single_value_and_up_to_three(self):
        self.assertEqual(self.put('One@Example.com').status_code, 200)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.order_management_email, 'one@example.com')
        self.assertEqual(self.put('a@example.com, b@example.com, c@example.com').status_code, 200)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.order_management_email, 'a@example.com,b@example.com,c@example.com')
        self.assertEqual(self.put('').status_code, 200)

    def test_rejects_four_and_invalid(self):
        self.put('keep@example.com')
        for bad in ('a@example.com,b@example.com,c@example.com,d@example.com', 'a@example.com,nope'):
            self.assertEqual(self.put(bad).status_code, 400, bad)
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.order_management_email, 'keep@example.com')
