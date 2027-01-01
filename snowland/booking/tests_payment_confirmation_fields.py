import importlib
import smtplib
import unittest
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from threading import Event
from io import StringIO
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_campus_scope as scope
from Client.models import ClientEmailPolicy
from Control.models import UserProfile
from booking import tests_participant_notifications as fixtures
from booking.email_dispatch import NOT_BEFORE_ENV
from booking.models import NotificationDelivery, NotificationTemplate, Payment, PaymentRecipientNameConfirmation
from booking.operations import schedule_group_notifications


def schedule_payment_confirmation(group, confirmed_at=None):
    return schedule_group_notifications(
        group, 'payment_confirmed', payment_confirmed_at=confirmed_at or timezone.now(),
    )


def run_sender(command):
    start = (timezone.now() - timedelta(days=1)).isoformat()
    with patch.dict(os.environ, {NOT_BEFORE_ENV: start}):
        call_command(command, stdout=StringIO())


class _Rollback(Exception):
    pass


def ReservationGroupUpdate(group, contact):
    from booking.models import ReservationGroup
    ReservationGroup.objects.filter(pk=group.pk).update(booking_contact=contact)
    group.booking_contact = contact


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
        run_sender('process_snowland_jobs')

    def send_one(self, **kwargs):
        mail.outbox.clear()
        self.make(**kwargs)
        schedule_payment_confirmation(self.group)
        self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def name_owner(self, name='王小明', confirm=True):
        """Give the order account a name; staff confirmation is explicit and never implied by the name."""
        self.owner.first_name = name
        self.owner.save(update_fields=['first_name'])
        if confirm:
            self.confirm()

    def confirm(self):
        from booking import payment_confirmation_fields as managed
        from booking.models import PaymentRecipientNameConfirmation
        state = managed.confirmation_state(self.group)
        PaymentRecipientNameConfirmation.objects.update_or_create(group=self.group, defaults={
            'confirmed_name': state['name'], 'confirmed_address': state['address'],
            'confirmed_address_source': state['address_source'],
            'confirmed_user': self.group.user, 'invalidated_at': None})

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

    def assert_name_omitted(self, **kwargs):
        message = self.send_one(order=True, name=True, body='{customer_name} 您好\n付款已確認', **kwargs)
        self.assertNotIn('王小明', message.body)
        self.assertNotIn('ORGANIZER-NAME-ONLY', message.body)
        self.assertNotIn('姓名', message.body)
        self.assertEqual(message.body, f'訂單編號：{self.group.order_number}\n\n付款已確認')

    def test_name_needs_explicit_staff_confirmation_never_inferred(self):
        # Own email, own account, payer, no other account, no BCC: every old auto signal holds, still omitted.
        self.name_owner(confirm=False)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)
        self.assert_name_omitted()
        def shared_mailbox():
            user = User.objects.create_user('same-mail', self.owner.email)
            return user.delete

        def payment_change(**fields):
            Payment.objects.filter(pk=self.payment.pk).update(**fields)
            return lambda: Payment.objects.filter(pk=self.payment.pk).update(
                user=self.owner, DataJSON=self.payment.DataJSON,
            )

        def booking_contact():
            ReservationGroupUpdate(self.group, {'name': '王小明', 'email': self.owner.email})
            return lambda: ReservationGroupUpdate(self.group, {})

        cases = {
            'shared mailbox with another account': shared_mailbox,
            'payer is another account': lambda: payment_change(user=self.adult),
            'self-entered contact equal to account': lambda: payment_change(
                DataJSON={'contact': {'email': self.owner.email, 'name': '王小明'}}),
            'imported booking contact': booking_contact,
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                restore = mutate()
                try:
                    self.reset()
                    self.assert_name_omitted()
                finally:
                    restore()

    def test_other_payer_does_not_block_a_confirmed_name(self):
        self.name_owner()
        Payment.objects.filter(pk=self.payment.pk).update(user=self.adult)
        self.assertIn('姓名：王小明', self.send_one(name=True).body)

    def test_shared_mailbox_omits_confirmed_name_and_keeps_order_number(self):
        self.name_owner()
        User.objects.create_user('same-mail', self.owner.email.upper())
        message = self.send_one(order=True, name=True, subject='付款完成 {customer_name}')
        self.assertNotIn('王小明', message.subject + message.body)
        self.assertIn(self.group.order_number, message.body)

    def test_confirmation_stops_applying_when_anything_it_covers_changes_and_returns_when_restored(self):
        self.name_owner()
        self.assertIn('姓名：王小明', self.send_one(order=True, name=True).body)

        def contact(email):
            Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'contact': {'email': email}} if email else {})

        changes = {
            'name changed': (lambda: (setattr(self.owner, 'first_name', '王大明'), self.owner.save()),
                             lambda: (setattr(self.owner, 'first_name', '王小明'), self.owner.save())),
            'name blank': (lambda: (setattr(self.owner, 'first_name', ''), self.owner.save()),
                           lambda: (setattr(self.owner, 'first_name', '王小明'), self.owner.save())),
            'account email changed (fallback address)': (
                lambda: (setattr(self.owner, 'email', 'new-owner@example.test'), self.owner.save()),
                lambda: (setattr(self.owner, 'email', 'owner@example.test'), self.owner.save())),
            'payment contact overrides': (lambda: contact('billing@example.test'), lambda: contact('')),
            'booking contact overrides': (
                lambda: ReservationGroupUpdate(self.group, {'email': 'booker@example.test'}),
                lambda: ReservationGroupUpdate(self.group, {})),
            'confirmation withdrawn': (
                lambda: PaymentRecipientNameConfirmation.objects.all().delete(), self.confirm),
        }
        for label, (change, restore) in changes.items():
            with self.subTest(label):
                change()
                self.reset()
                self.assert_name_omitted()
                restore()
                self.reset()
                if label == 'confirmation withdrawn':
                    self.assertIn('姓名：王小明', self.send_one(name=True).body)
                else:
                    # Restoring the data alone never revives it: staff must confirm again.
                    self.assert_name_omitted()
                    self.confirm()
                    self.reset()
                    self.assertIn('姓名：王小明', self.send_one(name=True).body)

    def test_scheduled_delivery_rechecks_address_and_name_at_send_time(self):
        self.name_owner()
        self.make(order=True, name=True)
        schedule_payment_confirmation(self.group)
        scheduled = NotificationDelivery.objects.get(status='scheduled')
        # Contact changes after scheduling: the queued recipient is no longer the confirmed, computed address.
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'contact': {'email': 'later@example.test'}})
        self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn('王小明', mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, [scheduled.recipient])
        # Re-running the job sends nothing again.
        self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)

    def test_failed_send_retry_uses_state_at_retry_time(self):
        self.name_owner()
        self.make(name=True)
        schedule_payment_confirmation(self.group)
        with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=0):
            self.run_jobs()
        delivery = NotificationDelivery.objects.get(status='failed')
        self.assertEqual(len(mail.outbox), 0)
        PaymentRecipientNameConfirmation.objects.all().delete()
        delivery.status = 'scheduled'; delivery.save(update_fields=['status'])
        self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn('王小明', mail.outbox[0].body)

    def test_name_omitted_when_effective_address_is_missing_or_invalid(self):
        self.name_owner()
        self.owner.email = ''; self.owner.save()
        self.assertEqual(self.group.user.email, '')
        # No address anywhere: nothing to send; rendering directly must still omit the name.
        from booking.management.commands.process_snowland_jobs import Command
        template = self.make(order=True, name=True)
        delivery = NotificationDelivery.objects.create(template=template, group=self.group, recipient='', scheduled_at=timezone.now())
        self.assertNotIn('王小明', Command._render(template.body, delivery))
        self.owner.email = 'not an address'; self.owner.save()
        delivery.recipient = 'not an address'
        self.assertNotIn('王小明', Command._render(template.body, delivery))

    def test_group_name_and_learner_names_are_never_used(self):
        self.owner.first_name = ''; self.owner.save()
        self.adult.first_name = '學員名'; self.adult.save()
        self.confirm()  # nothing confirmable: the account has no name, group and learner names are never candidates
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

    def test_template_campus_and_course_scope_still_decide_who_is_notified(self):
        from Resorts.models import Campus
        from Coursekit.models import CourseCategory, CourseTemplate, CourseType
        self.name_owner()
        other_campus = Campus.objects.create(client=self.tenant, name='別校區', code='zz')
        wrong_campus = self.make(order=True, name=True, body='別校區範本')
        wrong_campus.campus = other_campus; wrong_campus.save()
        course_type = CourseType.objects.create(category=CourseCategory.objects.create(client=self.tenant, name='雪'), name='課')
        other_course = CourseTemplate.objects.create(course_type=course_type, name='別課', duration_hours=3)
        wrong_course = self.make(order=True, name=True, body='別課程範本')
        wrong_course.course_templates.add(other_course)
        mail.outbox.clear()
        schedule_payment_confirmation(self.group); self.run_jobs()
        self.assertEqual(mail.outbox, [])

    def test_in_app_mirror_never_carries_the_confirmed_name(self):
        self.name_owner()
        message = self.send_one(order=True, name=True, subject='付款 {customer_name}', body='{customer_name} 您好\n感謝')
        self.assertIn('王小明 您好', message.body)
        self.assertEqual(message.subject, '付款 王小明')
        mirror = NotificationDelivery.objects.get(payload__has_key='in_app_mirror_of')
        self.assertEqual(mirror.recipient, str(self.owner.pk))
        self.assertNotIn('王小明', mirror.payload['in_app_body'] + mirror.payload['in_app_subject'])
        self.assertIn(self.group.order_number, mirror.payload['in_app_body'])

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
        for event, channel in [('pre_course', 'email'), ('order_created', 'email'), ('payment_confirmed', 'line')]:
            self.reset(); mail.outbox.clear()
            template = self.make(event=event, channel=channel, body='{customer_name}|{order_number}', subject='{order_number}')
            delivery = NotificationDelivery.objects.create(template=template, group=self.group, recipient=self.owner.email, scheduled_at=timezone.now())
            from booking.management.commands.process_snowland_jobs import Command
            self.assertEqual(Command._render(template.body, delivery), f'ORGANIZER-NAME-ONLY|{self.group.order_number}', (event, channel))
            self.assertEqual(Command._render(template.subject, delivery, part='subject'), self.group.order_number)

    def test_both_senders_render_the_same_and_rescheduling_never_resends(self):
        self.name_owner()
        template = self.make(order=True, name=True)
        event_at = timezone.now()
        schedule_payment_confirmation(self.group, event_at)
        self.assertEqual(schedule_payment_confirmation(self.group, event_at), [])
        run_sender('send_due_notification_emails')
        run_sender('send_due_notification_emails')
        self.run_jobs()
        self.assertEqual(schedule_group_notifications(self.group, 'payment_confirmed'), [])
        self.run_jobs()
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
        importlib.import_module('booking.migrations.0070_payment_confirmation_template_flags').infer_flags(apps, None)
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
        for event, channel in [('pre_course', 'email'), ('payment_confirmed', 'line')]:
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


class PaymentRecipientConfirmationApiTests(TestCase):
    def setUp(self):
        scope.CampusScopeApiTests.setUp(self)
        self.profile.role = 'photographer'  # a campus-limited role with order edit rights; campus managers/principals are summary-only
        self.profile.admin_permissions = ['order_view', 'order_edit']; self.profile.save(); self.manager.refresh_from_db()

    authenticated = scope.CampusScopeApiTests.authenticated

    def template(self, resort, name='課程'):
        from Coursekit.models import CourseCategory, CourseTemplate, CourseType
        category = CourseCategory.objects.filter(client=resort.client).first() or CourseCategory.objects.create(client=resort.client, name='滑雪')
        course_type = CourseType.objects.filter(category=category).first() or CourseType.objects.create(category=category, name='私人課')
        template = CourseTemplate.objects.create(course_type=course_type, name=name, duration_hours=6)
        template.resorts.add(resort)
        return template

    def order(self, campus, tenant=None, name='王小明', email='buyer@example.test', username=None, resorts=None):
        from booking.models import Reservation, ReservationGroup
        tenant = tenant or self.tenant
        user = User.objects.create_user(username or f'buyer-{ReservationGroup.objects.count()}', email)
        user.first_name = name; user.save()
        group = ReservationGroup.objects.create(client=tenant, campus=campus, user=user, name='GROUP-NAME-ONLY')
        for resort in (resorts if resorts is not None else [self.resort_a if campus == self.campus_a else self.resort_b]):
            Reservation.objects.create(group=group, resort=resort, course_template=self.template(resort))
        return group

    def test_every_course_of_the_order_must_be_in_scope(self):
        api = self.authenticated(self.manager)
        full = self.order(self.campus_a)
        mixed = self.order(self.campus_a, resorts=[self.resort_a, self.resort_b])  # one course outside this campus
        empty = self.order(self.campus_a, resorts=[])
        self.assertEqual(api.get(self.url(full)).status_code, 200)
        for group in (mixed, empty):
            self.assertEqual(api.get(self.url(group)).status_code, 403)
            self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 403)
            self.assertEqual(api.delete(self.url(group)).status_code, 403)
        # A confirmation made by someone with wider scope is not removable by the partial-scope staff.
        PaymentRecipientNameConfirmation.objects.create(
            group=mixed, confirmed_name='王小明', confirmed_address='buyer@example.test', confirmed_user=mixed.user,
            confirmed_by=self.superuser)
        self.assertEqual(api.delete(self.url(mixed)).status_code, 403)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.filter(group=mixed).count(), 1)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.filter(group=full).count(), 0)
        # Headquarters (all campuses) covers every course.
        self.assertEqual(self.authenticated(self.superuser).get(self.url(mixed)).status_code, 200)

    def test_scope_denial_has_no_side_effect_and_forged_identity_fields_are_rejected(self):
        api = self.authenticated(self.manager)
        mixed = self.order(self.campus_a, resorts=[self.resort_a, self.resort_b])
        body = {**self.body(mixed), 'confirmed_by': self.superuser.pk, 'group': mixed.pk, 'campus': self.campus_b.id}
        self.assertEqual(api.put(self.url(mixed), body, format='json').status_code, 403)
        full = self.order(self.campus_a)
        forged = self.body(full, confirmed_by=self.superuser.pk)
        self.assertEqual(api.put(self.url(full), forged, format='json').status_code, 400)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)
        self.assertEqual(NotificationDelivery.objects.count(), 0)
        self.assertEqual(api.put(self.url(full), self.body(full), format='json').status_code, 200)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.get(group=full).confirmed_by_id, self.manager.pk)

    def test_contact_naming_another_person_invalidates_confirmation_until_reconfirmed_is_impossible(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 200)
        self.assertTrue(api.get(self.url(group)).data['data']['confirmed'])
        group.booking_contact = {'name': '李四', 'email': 'buyer@example.test'}; group.save()  # someone else booked
        data = api.get(self.url(group)).data['data']
        self.assertEqual((data['confirmed'], data['needs_reconfirm']), (False, True))
        # Restoring the contact data does not revive it: staff must confirm again, and then same-name data (spacing aside) is fine.
        group.booking_contact = {'name': '王 小明'}; group.save()
        self.assertFalse(api.get(self.url(group)).data['data']['confirmed'])
        self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 200)
        self.assertTrue(api.get(self.url(group)).data['data']['confirmed'])

    def test_template_management_permission_alone_does_not_allow_order_operation(self):
        group = self.order(self.campus_a)
        self.profile.admin_permissions = ['notifications', 'order_view']; self.profile.save(); self.manager.refresh_from_db()
        api = self.authenticated(self.manager)
        self.assertEqual(api.get(self.url(group)).status_code, 403)
        self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 403)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def url(self, group):
        return f'/api/admin/snowland/orders/{group.pk}/payment-recipient-name/'

    def body(self, group, **extra):
        from booking.models import ReservationGroup
        from booking.payment_confirmation_fields import identity_epoch
        current = ReservationGroup.objects.get(pk=group.pk)  # what a screen loaded just now would carry
        return {'name': group.user.get_full_name(), 'address': group.user.email,
                'version': f'{identity_epoch(current)}:{current.user_id or 0}', 'confirm': True, **extra}

    def test_get_shows_name_and_computed_address_unconfirmed_and_unselected(self):
        group = self.order(self.campus_a)
        data = self.authenticated(self.manager).get(self.url(group)).data['data']
        self.assertEqual((data['name'], data['address'], data['address_source']), ('王小明', 'buyer@example.test', '訂單帳號 Email'))
        self.assertEqual((data['confirmed'], data['needs_reconfirm'], data['can_confirm']), (False, False, True))
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_fallback_address_sources_are_shown(self):
        group = self.order(self.campus_a)
        group.booking_contact = {'email': 'Booker@Example.test'}; group.save()
        data = self.authenticated(self.manager).get(self.url(group)).data['data']
        self.assertEqual((data['address'], data['address_source']), ('booker@example.test', '訂課聯絡 Email'))
        Payment.objects.create(reservation_group=group, user=group.user, status='paid',
                               expires_at=timezone.now() + timedelta(days=1), DataJSON={'contact': {'email': 'pay@example.test'}})
        data = self.authenticated(self.manager).get(self.url(group)).data['data']
        self.assertEqual((data['address'], data['address_source']), ('pay@example.test', '付款聯絡 Email'))

    def test_confirm_withdraw_and_reconfirm_flow(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        # Server insists on an explicit confirm flag and exactly the displayed values.
        for bad in ({}, {'name': '王小明', 'address': 'buyer@example.test'}, self.body(group, confirm=False), self.body(group, extra=1)):
            self.assertEqual(api.put(self.url(group), bad, format='json').status_code, 400, bad)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)
        ok = api.put(self.url(group), self.body(group), format='json')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertTrue(ok.data['data']['confirmed'])
        row = PaymentRecipientNameConfirmation.objects.get(group=group)
        self.assertEqual((row.confirmed_name, row.confirmed_address, row.confirmed_by_id), ('王小明', 'buyer@example.test', self.manager.pk))
        # A changed name or address makes it need reconfirmation; the old box is not reused.
        group.user.first_name = '王大明'; group.user.save()
        data = api.get(self.url(group)).data['data']
        self.assertEqual((data['confirmed'], data['needs_reconfirm']), (False, True))
        self.assertEqual(api.put(self.url(group), self.body(group, name='王小明'), format='json').status_code, 409)
        self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 200)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.get(group=group).confirmed_name, '王大明')
        self.assertEqual(api.delete(self.url(group)).status_code, 200)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_stale_form_after_address_change_is_rejected(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        stale = self.body(group)
        group.booking_contact = {'email': 'other@example.test'}; group.save()
        response = api.put(self.url(group), stale, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_nothing_to_confirm_when_name_or_address_missing(self):
        api = self.authenticated(self.manager)
        nameless = self.order(self.campus_a, name='')
        self.assertFalse(api.get(self.url(nameless)).data['data']['can_confirm'])
        self.assertEqual(api.put(self.url(nameless), self.body(nameless, name=''), format='json').status_code, 409)
        invalid = self.order(self.campus_a, email='not-an-address')
        self.assertEqual(api.put(self.url(invalid), self.body(invalid, address='not-an-address'), format='json').status_code, 409)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_campus_manager_and_principal_roles_stay_summary_only(self):
        group = self.order(self.campus_a)
        for role in ('campus_manager', 'campus_principal'):
            self.profile.role = role; self.profile.save(); self.manager.refresh_from_db()
            api = self.authenticated(self.manager)
            self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 403, role)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_permission_campus_and_tenant_scope(self):
        mine, other_campus = self.order(self.campus_a), self.order(self.campus_b)
        foreign = self.order(scope.Campus.objects.create(client=self.other_tenant, name='外校', code='x'), tenant=self.other_tenant)
        manager = self.authenticated(self.manager)
        for group in (other_campus, foreign):
            self.assertEqual(manager.get(self.url(group)).status_code, 404)
            self.assertEqual(manager.put(self.url(group), self.body(group), format='json').status_code, 404)
            self.assertEqual(manager.delete(self.url(group)).status_code, 404)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)
        self.assertEqual(self.authenticated(self.superuser).get(self.url(foreign)).status_code, 404)
        # Without the orders permission, or without a login, nothing is readable or writable.
        self.profile.admin_permissions = ['order_view']; self.profile.save(); self.manager.refresh_from_db()
        self.assertEqual(self.authenticated(self.manager).get(self.url(mine)).status_code, 403)
        self.assertEqual(self.authenticated(self.manager).put(self.url(mine), self.body(mine), format='json').status_code, 403)
        from rest_framework.test import APIClient
        self.assertIn(APIClient().put(self.url(mine), self.body(mine), format='json').status_code, (401, 403))
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_confirming_one_order_never_confirms_another_with_same_mailbox_or_account(self):
        first = self.order(self.campus_a, email='same@example.test', username='a1')
        second = self.order(self.campus_a, email='same@example.test', username='a2')
        self.assertEqual(self.authenticated(self.manager).put(self.url(first), self.body(first), format='json').status_code, 200)
        self.assertFalse(self.authenticated(self.manager).get(self.url(second)).data['data']['confirmed'])

    def test_change_and_change_back_between_confirm_and_next_read_needs_new_confirmation(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 200)
        user = User.objects.get(pk=group.user_id)
        for field, bad, good in (('first_name', '王大明', '王小明'), ('email', 'x@example.test', 'buyer@example.test')):
            with self.subTest(field):
                self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 200)
                setattr(user, field, bad); user.save()
                setattr(user, field, good); user.save()
                data = api.get(self.url(group)).data['data']
                self.assertEqual((data['confirmed'], data['needs_reconfirm']), (False, True))
                # Re-confirmation by authorized staff works; a denied-scope user still cannot.
                self.assertEqual(api.put(self.url(group), self.body(group), format='json').status_code, 200)
                self.assertTrue(api.get(self.url(group)).data['data']['confirmed'])

    def test_proxy_booking_shared_mailbox_and_lookalike_accounts_never_share_a_confirmation(self):
        api = self.authenticated(self.manager)
        proxy = self.order(self.campus_a, username='p1')
        proxy.booking_contact = {'name': '代訂人', 'email': 'buyer@example.test'}; proxy.save()
        self.assertEqual(api.put(self.url(proxy), self.body(proxy), format='json').status_code, 409)  # booked on someone's behalf: owner unproven
        self.assertFalse(api.get(self.url(proxy)).data['data']['confirmed'])
        shared_a = self.order(self.campus_a, email='shared@example.test', username='s1')
        shared_b = self.order(self.campus_a, email='shared@example.test', username='s2')
        self.assertEqual(api.put(self.url(shared_a), self.body(shared_a), format='json').status_code, 200)
        self.assertTrue(api.get(self.url(shared_a)).data['data']['confirmed'])
        self.assertFalse(api.get(self.url(shared_b)).data['data']['confirmed'])
        # Order b can be chosen on its own afterwards, and a stays as it was.
        self.assertEqual(api.put(self.url(shared_b), self.body(shared_b), format='json').status_code, 200)
        self.assertTrue(api.get(self.url(shared_b)).data['data']['confirmed'])
        self.assertEqual(api.delete(self.url(shared_a)).status_code, 200)
        self.assertTrue(api.get(self.url(shared_b)).data['data']['confirmed'])
        lookalike = User.objects.create_user('look-1', 'shared@example.test', first_name='王小明')
        from booking.models import ReservationGroup
        ReservationGroup.objects.filter(pk=shared_b.pk).update(user=lookalike)  # bulk move, as the account-merge tool does
        self.assertFalse(api.get(self.url(shared_b)).data['data']['confirmed'])

    def test_order_with_copy_recipients_is_flagged_and_name_stays_out_of_the_shared_message(self):
        group = self.order(self.campus_a)
        ClientEmailPolicy.objects.create(client=self.tenant, copy_emails=['copy@example.test'])
        self.assertTrue(self.authenticated(self.manager).get(self.url(group)).data['data']['copy_recipients_present'])


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentConfirmationScheduledIdentityTests(TestCase):
    """Changes made after scheduling are judged when each real sender actually dispatches."""
    setUp = fixtures.ParticipantNotificationTests.setUp
    make = PaymentConfirmationRenderTests.make
    reset = PaymentConfirmationRenderTests.reset
    run_jobs = PaymentConfirmationRenderTests.run_jobs
    name_owner = PaymentConfirmationRenderTests.name_owner
    confirm = PaymentConfirmationRenderTests.confirm

    def sender_jobs(self):
        run_sender('process_snowland_jobs')

    def sender_due(self):
        run_sender('send_due_notification_emails')

    def senders(self):
        return {'process_snowland_jobs': self.sender_jobs, 'send_due_notification_emails': self.sender_due}

    def contact(self, email):
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'contact': {'email': email}} if email else {})

    def swap_account_same_address_and_name(self):
        other = User.objects.create_user(f'lookalike-{User.objects.count()}', self.owner.email)
        other.first_name = '王小明'; other.save()
        from booking.models import ReservationGroup
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=other)
        self.group.user = other

    def swap_back(self):
        from booking.models import ReservationGroup
        other = self.group.user
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=self.owner)
        self.group.user = self.owner
        other.delete()

    def changes(self):
        def set_owner(**kw):
            for key, value in kw.items():
                setattr(self.owner, key, value)
            self.owner.save()
        return {
            'account swapped, same address and same name': (self.swap_account_same_address_and_name, self.swap_back),
            'name changed': (lambda: set_owner(first_name='王大明'), lambda: set_owner(first_name='王小明')),
            'account address changed (fallback)': (lambda: set_owner(email='moved@example.test'),
                                                   lambda: set_owner(email='owner@example.test')),
            'payment contact address added': (lambda: self.contact('billing@example.test'), lambda: self.contact('')),
            'booking contact address added': (lambda: ReservationGroupUpdate(self.group, {'email': 'booker@example.test'}),
                                              lambda: ReservationGroupUpdate(self.group, {})),
            'withdrawn': (lambda: PaymentRecipientNameConfirmation.objects.all().delete(), self.confirm),
        }

    def test_change_after_scheduling_is_judged_at_dispatch_by_each_sender_and_never_resent(self):
        for sender_name, sender in self.senders().items():
            for label, (change, restore) in self.changes().items():
                with self.subTest(sender=sender_name, change=label):
                    self.reset(); self.owner.refresh_from_db(); self.name_owner()
                    self.make(order=True, name=True)
                    schedule_payment_confirmation(self.group)
                    self.assertEqual(NotificationDelivery.objects.filter(status='scheduled').count(), 1)
                    change()
                    sender()
                    self.assertEqual(len(mail.outbox), 1)
                    self.assertNotIn('王小明', mail.outbox[0].body)
                    self.assertNotIn('王大明', mail.outbox[0].body)
                    self.assertNotIn('姓名', mail.outbox[0].body)
                    self.assertIn(self.group.order_number, mail.outbox[0].body)
                    sender(); self.sender_jobs(); self.sender_due()
                    self.assertEqual(len(mail.outbox), 1)  # no resend
                    restore()
                    self.owner.refresh_from_db(); self.group.refresh_from_db()
                    # Restoring the data does not bring the name back for a new notice; staff must re-confirm.
                    self.reset(); self.make(name=True)
                    schedule_payment_confirmation(self.group); sender()
                    if label != 'withdrawn':
                        self.assertNotIn('王小明', mail.outbox[-1].body)
                    self.confirm()
                    self.reset(); self.make(name=True)
                    schedule_payment_confirmation(self.group); sender()
                    self.assertIn('姓名：王小明', mail.outbox[-1].body)

    def test_failed_send_retry_judged_at_retry_for_each_change(self):
        for label, (change, restore) in self.changes().items():
            with self.subTest(change=label):
                self.reset(); self.owner.refresh_from_db(); self.name_owner()
                self.make(name=True)
                schedule_payment_confirmation(self.group)
                with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=0):
                    self.sender_jobs()
                delivery = NotificationDelivery.objects.get(status='failed')
                self.assertEqual(len(mail.outbox), 0)
                change()
                delivery.status = 'scheduled'; delivery.save(update_fields=['status'])
                self.sender_jobs()
                self.assertEqual(len(mail.outbox), 1)
                self.assertNotIn('王小明', mail.outbox[0].body)
                self.assertNotIn('姓名', mail.outbox[0].body)
                self.sender_jobs(); self.sender_due()
                self.assertEqual(len(mail.outbox), 1)
                restore()
                self.owner.refresh_from_db(); self.group.refresh_from_db()

    def test_other_orders_and_in_app_copy_never_inherit_a_confirmation(self):
        self.name_owner()
        self.swap_account_same_address_and_name()
        from booking.payment_confirmation_fields import confirmation_state
        state = confirmation_state(self.group)
        self.assertFalse(state['valid'])
        self.assertEqual(PaymentRecipientNameConfirmation.objects.get(group=self.group).confirmed_user_id, self.owner.pk)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentConfirmationConsecutiveWriteTests(TestCase):
    """Real saves only: change and change back with nobody reading in between must still withdraw the confirmation."""
    setUp = fixtures.ParticipantNotificationTests.setUp
    make = PaymentConfirmationRenderTests.make
    reset = PaymentConfirmationRenderTests.reset
    name_owner = PaymentConfirmationRenderTests.name_owner
    confirm = PaymentConfirmationRenderTests.confirm
    sender_jobs = PaymentConfirmationScheduledIdentityTests.sender_jobs
    sender_due = PaymentConfirmationScheduledIdentityTests.sender_due
    senders = PaymentConfirmationScheduledIdentityTests.senders

    def save_user(self, **kw):
        user = User.objects.get(pk=self.owner.pk)
        for key, value in kw.items():
            setattr(user, key, value)
        user.save()

    def save_payment(self, **kw):
        payment = Payment.objects.get(pk=self.payment.pk)
        for key, value in kw.items():
            setattr(payment, key, value)
        payment.save()

    def save_group(self, update_fields=None, **kw):
        from booking.models import ReservationGroup
        group = ReservationGroup.objects.get(pk=self.group.pk)
        for key, value in kw.items():
            setattr(group, key, value)
        group.save(update_fields=update_fields)

    def add_newer_payment(self):
        self.newer = Payment.objects.create(reservation_group=self.group, user=self.owner, status='paid',
                                            DataJSON={'contact': {'email': 'newer@example.test'}},
                                            expires_at=timezone.now() + timedelta(days=3))

    def retire_newer_payment(self):
        newer = Payment.objects.get(pk=self.newer.pk)
        newer.is_deleted = True
        newer.save()

    def lookalike(self):
        if not hasattr(self, '_lookalike'):
            self._lookalike = User.objects.create_user('lookalike-write', self.owner.email, first_name='王小明')
        return self._lookalike

    def restore_account(self):
        self.save_group(user=self.owner)
        self._lookalike.delete()
        del self._lookalike

    def writes(self):
        return {
            'account name': (lambda: self.save_user(first_name='王大明'), lambda: self.save_user(first_name='王小明')),
            'account name, update_fields': (
                lambda: (setattr(self.owner, 'first_name', '王大明'), self.owner.save(update_fields=['first_name'])),
                lambda: (setattr(self.owner, 'first_name', '王小明'), self.owner.save(update_fields=['first_name']))),
            'account address (fallback)': (lambda: self.save_user(email='moved@example.test'),
                                          lambda: self.save_user(email='owner@example.test')),
            'account deactivated': (lambda: self.save_user(is_active=False), lambda: self.save_user(is_active=True)),
            'payment contact address': (lambda: self.save_payment(DataJSON={'contact': {'email': 'billing@example.test'}}),
                                        lambda: self.save_payment(DataJSON={})),
            'newer payment with another contact, then retired': (self.add_newer_payment, self.retire_newer_payment),
            'booking contact address': (lambda: self.save_group(booking_contact={'email': 'booker@example.test'}),
                                        lambda: self.save_group(booking_contact={})),
            'booking contact supplies the address and names a booker (update_fields)': (
                lambda: self.save_group(['booking_contact'], booking_contact={'name': '李四', 'email': self.owner.email}),
                lambda: self.save_group(['booking_contact'], booking_contact={})),
            'order moved to a same-name same-address account': (
                lambda: self.save_group(user=self.lookalike()), self.restore_account),
        }

    def scheduled(self, **kw):
        self.reset(); self.owner.refresh_from_db(); self.name_owner()
        self.make(**kw)
        schedule_payment_confirmation(self.group)
        self.assertEqual(NotificationDelivery.objects.filter(status='scheduled').count(), 1)

    def test_change_and_change_back_before_any_read_withdraws_for_each_sender(self):
        for sender_name, sender in self.senders().items():
            for label, (change, restore) in self.writes().items():
                with self.subTest(sender=sender_name, write=label):
                    self.scheduled(order=True, name=True)
                    change(); restore()  # nobody read in between; data is identical to what staff confirmed
                    self.group.refresh_from_db()
                    self.assertIsNotNone(PaymentRecipientNameConfirmation.objects.get(group=self.group).invalidated_at)
                    sender()
                    self.assertEqual(len(mail.outbox), 1)
                    for text in ('王小明', '王大明', '李四', '姓名'):
                        self.assertNotIn(text, mail.outbox[0].body)
                    self.assertIn(self.group.order_number, mail.outbox[0].body)
                    sender(); self.sender_jobs(); self.sender_due()
                    self.assertEqual(len(mail.outbox), 1)  # never resent
                    # Only a fresh staff confirmation brings the name back.
                    self.reset(); self.make(name=True)
                    schedule_payment_confirmation(self.group); sender()
                    self.assertNotIn('王小明', mail.outbox[-1].body)
                    self.confirm()
                    self.reset(); self.make(name=True)
                    schedule_payment_confirmation(self.group); sender()
                    self.assertIn('姓名：王小明', mail.outbox[-1].body)

    def test_failed_send_retry_after_change_and_change_back_stays_nameless(self):
        for label, (change, restore) in self.writes().items():
            with self.subTest(write=label):
                self.scheduled(name=True)
                with patch('booking.management.commands.process_snowland_jobs.send_tenant_email', return_value=0):
                    self.sender_jobs()
                delivery = NotificationDelivery.objects.get(status='failed')
                change(); restore()
                delivery.status = 'scheduled'; delivery.save(update_fields=['status'])
                self.sender_jobs()
                self.assertEqual(len(mail.outbox), 1)
                self.assertNotIn('王小明', mail.outbox[0].body)
                self.sender_jobs(); self.sender_due()
                self.assertEqual(len(mail.outbox), 1)

    def test_unrelated_saves_keep_the_confirmation(self):
        self.scheduled(name=True)
        self.save_user(last_login=timezone.now())
        self.owner.save(update_fields=['last_login'])
        self.save_payment(status='paid')
        self.save_group(line_group_url='https://line.me/ti/g/OTHER')
        self.assertIsNone(PaymentRecipientNameConfirmation.objects.get(group=self.group).invalidated_at)
        self.sender_jobs()
        self.assertIn('姓名：王小明', mail.outbox[0].body)

    def test_rolled_back_change_leaves_the_confirmation_untouched_and_committed_one_withdraws(self):
        self.scheduled(name=True)
        with self.assertRaises(_Rollback):
            with transaction.atomic():
                self.save_user(first_name='王大明')
                self.assertIsNotNone(PaymentRecipientNameConfirmation.objects.get(group=self.group).invalidated_at)
                raise _Rollback
        self.assertIsNone(PaymentRecipientNameConfirmation.objects.get(group=self.group).invalidated_at)
        self.assertEqual(User.objects.get(pk=self.owner.pk).first_name, '王小明')
        self.sender_jobs()
        self.assertIn('姓名：王小明', mail.outbox[0].body)
        self.scheduled(name=True)
        with transaction.atomic():
            self.save_user(first_name='王大明')
            self.save_user(first_name='王小明')
        self.sender_jobs()
        self.assertNotIn('王小明', mail.outbox[0].body)

    def test_confirmation_committed_while_a_writer_was_still_open_is_judged_again_after_that_writer_commits(self):
        """The writer could not see a confirmation another connection committed meanwhile; re-judge after commit."""
        self.name_owner(confirm=False)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.save_user(email='moved@example.test')  # the writer's own in-transaction check finds nothing to withdraw
        self.save_user(email='owner@example.test')
        self.confirm()  # staff confirmed the original address while the writer's transaction was still open
        self.assertIsNone(PaymentRecipientNameConfirmation.objects.get(group=self.group).invalidated_at)
        User.objects.filter(pk=self.owner.pk).update(email='moved@example.test')
        for callback in callbacks:
            callback()
        self.assertIsNotNone(PaymentRecipientNameConfirmation.objects.get(group=self.group).invalidated_at)



@unittest.skipUnless(connection.vendor == 'mysql', 'replays the real migrations; the SQLite unit settings disable them')
@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentConfirmationUpgradeTests(TransactionTestCase):
    """Run the real payment confirmation migrations over templates that existed before the feature."""
    setUp = fixtures.ParticipantNotificationTests.setUp
    make = PaymentConfirmationRenderTests.make
    reset = PaymentConfirmationRenderTests.reset
    send_one = PaymentConfirmationRenderTests.send_one
    run_jobs = PaymentConfirmationRenderTests.run_jobs
    name_owner = PaymentConfirmationRenderTests.name_owner
    confirm = PaymentConfirmationRenderTests.confirm

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        return executor.migrate([('booking', target)])

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_d0_upgrade_from_0071_preserves_existing_payment_data(self):
        self.migrate('0060_reservation_requires_support_confirmation')
        old_apps = self.migrate('0071_payment_recipient_confirmation').apps
        template = old_apps.get_model('booking', 'NotificationTemplate').objects.create(
            client_id=self.tenant.pk, event='payment_confirmed', channel='email',
            subject='Existing payment confirmation', body='Payment confirmed.',
            show_order_number=True, show_customer_name=True,
        )
        confirmation = old_apps.get_model('booking', 'PaymentRecipientNameConfirmation').objects.create(
            group_id=self.group.pk, confirmed_user_id=self.owner.pk,
            confirmed_name='Existing recipient', confirmed_address='owner@example.test',
        )
        version = old_apps.get_model('booking', 'PaymentRecipientIdentityVersion').objects.create(
            group_id=self.group.pk, epoch=9,
        )

        d0_target = ('booking', '0072_merge_d0_and_payment_confirmation')
        transfer_target = ('booking', '0073_designated_coach_transfers')
        executor = MigrationExecutor(connection)
        self.assertEqual(
            [(migration.app_label, migration.name, backwards)
             for migration, backwards in executor.migration_plan([d0_target])],
            [('booking', name, False) for name in (
                '0061_insurance_extra_day',
                '0062_reservation_billing_resort',
                '0063_newebpay_receipt',
                '0064_reservationgroup_first_arrangement',
                '0067_merge_bot_schema_and_lesson_origin',
                '0072_merge_d0_and_payment_confirmation',
            )],
        )
        executor.migrate([d0_target])
        executor = MigrationExecutor(connection)
        self.assertEqual(
            [(migration.app_label, migration.name, backwards)
             for migration, backwards in executor.migration_plan([transfer_target])],
            [(*transfer_target, False)],
        )
        booking_targets = executor.loader.graph.leaf_nodes('booking')
        upgrade_plan = [
            (migration.app_label, migration.name, backwards)
            for migration, backwards in executor.migration_plan(booking_targets)
        ]
        self.assertIn((*transfer_target, False), upgrade_plan)
        self.assertFalse(any(backwards for _, _, backwards in upgrade_plan), upgrade_plan)
        new_apps = executor.migrate(booking_targets).apps
        self.assertEqual(MigrationExecutor(connection).migration_plan(booking_targets), [])
        updated = NotificationTemplate.objects.get(pk=template.pk)
        self.assertEqual((updated.subject, updated.body), (template.subject, template.body))
        self.assertTrue(updated.show_order_number)
        self.assertTrue(updated.show_customer_name)
        confirmed = PaymentRecipientNameConfirmation.objects.get(pk=confirmation.pk)
        self.assertEqual(confirmed.confirmed_name, confirmation.confirmed_name)
        self.assertEqual(confirmed.confirmed_address, confirmation.confirmed_address)
        self.assertEqual(
            new_apps.get_model('booking', 'PaymentRecipientIdentityVersion')
            .objects.get(pk=version.pk).epoch, 9,
        )
        self.group.refresh_from_db()
        self.reservation.refresh_from_db()
        self.assertFalse(self.group.arrangement_tracked)
        self.assertIsNone(self.group.first_arranged_at)
        self.assertFalse(self.reservation.billing_resort_fixed)
        self.assertIsNone(self.reservation.billing_resort_id)
        old_group = old_apps.get_model('booking', 'ReservationGroup').objects.create(client_id=self.tenant.pk)
        old_reservation = old_apps.get_model('booking', 'Reservation').objects.create(group_id=old_group.pk)
        self.assertFalse(new_apps.get_model('booking', 'Reservation').objects.get(pk=old_reservation.pk).billing_resort_fixed)
        call_command('makemigrations', check=True, dry_run=True, stdout=StringIO())

    def test_d0_and_payment_confirmation_upgrade_from_139(self):
        self.migrate('0060_reservation_requires_support_confirmation')
        old_apps = self.migrate('0062_memberdetail_lesson_source').apps
        template = old_apps.get_model('booking', 'NotificationTemplate').objects.create(
            client_id=self.tenant.pk, event='payment_confirmed', channel='email',
            subject='Existing 139 template', body='Order {order_number}',
        )
        self.migrate('0072_merge_d0_and_payment_confirmation')
        current = NotificationTemplate.objects.get(pk=template.pk)
        self.assertTrue(current.show_order_number)
        self.assertFalse(current.show_customer_name)
        self.group.refresh_from_db()
        self.assertFalse(self.group.arrangement_tracked)

    def test_upgrade_only_opens_what_was_explicitly_placed_and_toggles_cleanly_afterwards(self):
        explicit = self.make(subject='付款完成', body='訂單編號：{order_number}\n感謝您的付款。')
        plain = self.make(body='感謝您的付款。', subject='付款完成 B')
        lookalike = self.make(body='訂單編號與姓名請見官網\n客戶姓名請洽櫃台\n感謝。', subject='付款完成 C')
        subject_token = self.make(subject='付款完成 {order_number}', body='感謝。')
        name_token = self.make(body='{customer_name} 您好', subject='付款完成 D')
        other_event = self.make(event='pre_course', body='{order_number}', subject='課前')
        line = self.make(channel='line', body='{order_number} {customer_name}', subject='L')
        ids = {k: v.pk for k, v in dict(explicit=explicit, plain=plain, lookalike=lookalike, subject_token=subject_token,
                                        name_token=name_token, other_event=other_event, line=line).items()}
        self.migrate('0062_memberdetail_lesson_source')
        columns = {c.name for c in connection.introspection.get_table_description(connection.cursor(), 'booking_notificationtemplate')}
        self.assertNotIn('show_order_number', columns)
        self.migrate('0071_payment_recipient_confirmation')
        flags = {k: tuple(NotificationTemplate.objects.filter(pk=pk).values_list('show_order_number', 'show_customer_name')[0])
                 for k, pk in ids.items()}
        self.assertEqual(flags, {
            'explicit': (True, False), 'plain': (False, False), 'lookalike': (False, False),
            'subject_token': (True, False), 'name_token': (False, True),
            'other_event': (False, False), 'line': (False, False)})
        # Rendered: explicit field is one row in place; the others stay as they were without extra rows.
        self.name_owner()
        number = self.group.order_number
        NotificationTemplate.objects.exclude(pk=explicit.pk).delete()
        message = self.send_one_existing()
        self.assertEqual(message.body, f'訂單編號：{number}\n感謝您的付款。')
        self.assertEqual(message.body.count(number), 1)
        # Untick after the upgrade: the hand-typed token must not bypass the new setting.
        NotificationTemplate.objects.filter(pk=explicit.pk).update(show_order_number=False)
        message = self.send_one_existing()
        self.assertNotIn(number, message.body)
        self.assertNotIn('訂單編號', message.body)
        self.assertIn('感謝您的付款。', message.body)
        # Tick again: back to exactly one.
        NotificationTemplate.objects.filter(pk=explicit.pk).update(show_order_number=True)
        self.assertEqual(self.send_one_existing().body.count(number), 1)

    def test_old_template_model_can_write_after_upgrade(self):
        old_apps = self.migrate('0062_memberdetail_lesson_source').apps
        self.migrate('0071_payment_recipient_confirmation')
        old_template = old_apps.get_model('booking', 'NotificationTemplate')
        row = old_template.objects.create(
            client_id=self.group.client_id, event='payment_confirmed', channel='email',
            subject='舊版新增', body='測試範本',
        )
        old_template.objects.filter(pk=row.pk).update(subject='舊版修改')
        updated = NotificationTemplate.objects.get(pk=row.pk)
        self.assertEqual(updated.subject, '舊版修改')
        self.assertFalse(updated.show_order_number)
        self.assertFalse(updated.show_customer_name)

    def send_one_existing(self):
        NotificationDelivery.objects.all().delete(); mail.outbox.clear()
        schedule_payment_confirmation(self.group)
        self.run_jobs()
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]


class _ShownFormMixin:
    """The staff screen as a client really uses it: read what is shown, then submit exactly that, version included."""

    def shown(self, api, group):
        return api.get(self.url(group)).data['data']

    def submit(self, api, group, shown, **extra):
        body = {'name': shown['name'], 'address': shown['address'], 'confirm': True, **extra}
        if 'version' in shown:  # absent only on a server that does not issue one yet
            body['version'] = shown['version']
        return api.put(self.url(group), body, format='json')


class PaymentRecipientIdentityVersionTests(_ShownFormMixin, TestCase):
    """The screen staff looked at must still be the order's recipient identity when they confirm it."""
    setUp = PaymentRecipientConfirmationApiTests.setUp
    authenticated = PaymentRecipientConfirmationApiTests.authenticated
    template = PaymentRecipientConfirmationApiTests.template
    order = PaymentRecipientConfirmationApiTests.order
    url = PaymentRecipientConfirmationApiTests.url

    def lookalike(self):
        return User.objects.create_user(f'look-{User.objects.count()}', 'buyer@example.test', first_name='王小明')

    def test_stale_screen_after_same_name_same_address_account_swap_is_refused_then_fresh_screen_confirms(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        shown = self.shown(api, group)
        group.user = self.lookalike(); group.save()
        refused = self.submit(api, group, shown)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)
        fresh = self.shown(api, group)
        self.assertEqual(self.submit(api, group, fresh).status_code, 200)
        row = PaymentRecipientNameConfirmation.objects.get(group=group)
        self.assertEqual(row.confirmed_user_id, group.user_id)

    def test_stale_screen_after_change_and_change_back_is_refused_then_fresh_screen_confirms(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        user = User.objects.get(pk=group.user_id)
        payment = Payment.objects.create(reservation_group=group, status='paid')

        def change_payment_and_restore():
            with transaction.atomic():
                payment.DataJSON = {'contact': {'email': 'buyer@example.test', 'name': '代付人'}}
                payment.save(update_fields=['DataJSON'])
                payment.DataJSON = {}
                payment.save(update_fields=['DataJSON'])

        writes = {
            'name': lambda: (setattr(user, 'first_name', '王大明'), user.save(), setattr(user, 'first_name', '王小明'), user.save()),
            'account address': lambda: (setattr(user, 'email', 'x@example.test'), user.save(), setattr(user, 'email', 'buyer@example.test'), user.save()),
            'booking contact': lambda: (setattr(group, 'booking_contact', {'email': 'b@example.test'}), group.save(),
                                        setattr(group, 'booking_contact', {}), group.save()),
            'account swapped and back': lambda: (setattr(group, 'user', self.lookalike()), group.save(),
                                                 setattr(group, 'user', user), group.save()),
            'payment address basis changed and restored before commit': change_payment_and_restore,
        }
        for label, write in writes.items():
            with self.subTest(label):
                shown = self.shown(api, group)
                write()
                group.refresh_from_db()
                self.assertEqual(self.submit(api, group, shown).status_code, 409)
                self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)
                self.assertEqual(self.submit(api, group, self.shown(api, group)).status_code, 200)
                api.delete(self.url(group))

    def test_old_form_without_a_version_is_refused(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        self.assertEqual(api.put(self.url(group), {'name': '王小明', 'address': 'buyer@example.test', 'confirm': True}, format='json').status_code, 400)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_version_does_not_depend_on_name_or_email_alone(self):
        group = self.order(self.campus_a)
        api = self.authenticated(self.manager)
        one = self.shown(api, group)['version']
        self.assertEqual(self.shown(api, group)['version'], one)  # a read never changes it
        group.user = self.lookalike(); group.save()
        self.assertNotEqual(self.shown(api, group)['version'], one)

    def test_proxy_booking_mismatch_never_answers_success(self):
        group = self.order(self.campus_a)
        group.booking_contact = {'name': '代訂人', 'email': 'buyer@example.test'}; group.save()
        api = self.authenticated(self.manager)
        response = api.put(self.url(group), {**self.submit_body(api, group)}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def submit_body(self, api, group):
        shown = self.shown(api, group)
        body = {'name': shown['name'], 'address': shown['address'], 'confirm': True}
        if 'version' in shown:
            body['version'] = shown['version']
        return body

    def test_proxy_mismatch_with_payment_contact_is_also_refused(self):
        group = self.order(self.campus_a)
        Payment.objects.create(reservation_group=group, user=group.user, status='paid',
                               DataJSON={'contact': {'name': '付款人乙', 'email': 'payer@example.test'}})
        api = self.authenticated(self.manager)
        self.assertEqual(api.put(self.url(group), self.submit_body(api, group), format='json').status_code, 409)
        self.assertEqual(PaymentRecipientNameConfirmation.objects.count(), 0)

    def test_payer_only_difference_keeps_a_confirmation_whose_recipient_is_unchanged(self):
        group = self.order(self.campus_a)
        payment = Payment.objects.create(reservation_group=group, user=group.user, status='paid', DataJSON={})
        api = self.authenticated(self.manager)
        shown = self.shown(api, group)
        self.assertEqual(self.submit(api, group, shown).status_code, 200)
        payment.DataJSON = {'contact': {'name': '付款人乙'}}; payment.save()  # payer named, no address supplied
        data = self.shown(api, group)
        self.assertEqual((data['confirmed'], data['needs_reconfirm']), (True, False))
        self.assertEqual(data['version'], shown['version'])
        group.booking_contact = {'name': '李四'}; group.save()
        data = self.shown(api, group)
        self.assertEqual((data['confirmed'], data['needs_reconfirm']), (True, False))
        self.assertEqual((data['name'], data['address']), ('王小明', 'buyer@example.test'))

    def test_payer_change_that_moves_the_address_basis_or_recipient_withdraws(self):
        cases = {
            'basis moves to the payment contact with the same address text': {'contact': {'email': 'buyer@example.test'}},
            'payment contact now supplies the address and names someone else': {'contact': {'name': '付款人乙', 'email': 'buyer@example.test'}},
            'payment contact now supplies another address': {'contact': {'email': 'payer@example.test'}},
        }
        for label, data in cases.items():
            with self.subTest(label):
                PaymentRecipientNameConfirmation.objects.all().delete(); Payment.objects.all().delete()
                group = self.order(self.campus_a)
                payment = Payment.objects.create(reservation_group=group, user=group.user, status='paid', DataJSON={})
                api = self.authenticated(self.manager)
                self.assertEqual(self.submit(api, group, self.shown(api, group)).status_code, 200)
                payment.DataJSON = data; payment.save()
                shown = self.shown(api, group)
                self.assertEqual((shown['confirmed'], shown['needs_reconfirm']), (False, True))


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentConfirmationMidSendTests(TestCase):
    """A change after a sender picked the delivery up and before it hands the message over: one decision, or no name."""
    setUp = fixtures.ParticipantNotificationTests.setUp
    make = PaymentConfirmationRenderTests.make
    reset = PaymentConfirmationRenderTests.reset
    name_owner = PaymentConfirmationRenderTests.name_owner
    confirm = PaymentConfirmationRenderTests.confirm
    sender_jobs = PaymentConfirmationScheduledIdentityTests.sender_jobs
    sender_due = PaymentConfirmationScheduledIdentityTests.sender_due
    senders = PaymentConfirmationScheduledIdentityTests.senders

    def interleave(self, change):
        from booking import payment_confirmation_fields as managed

        snapshot = managed.payment_email_snapshot

        def after_claim(delivery_id, status):
            self.assertEqual(status, 'sending')
            change()
            return snapshot(delivery_id, status)

        return patch.object(managed, 'payment_email_snapshot', side_effect=after_claim)

    def ready(self, subject='付款完成 {customer_name}'):
        from booking.models import ReservationGroup
        if not hasattr(self, '_base_payment'):
            self._base_payment = Payment.objects.get(pk=self.payment.pk).DataJSON
        ClientEmailPolicy.objects.all().delete()
        ReservationGroup.objects.filter(pk=self.group.pk).update(user=self.owner)
        User.objects.filter(username__startswith='swap-').delete()
        Payment.objects.filter(pk=self.payment.pk).update(DataJSON=self._base_payment, status='paid')
        self.group.refresh_from_db()
        self.reset(); self.owner.first_name = ''; self.owner.save(); self.owner.refresh_from_db(); PaymentRecipientNameConfirmation.objects.all().delete()
        self.name_owner()
        self.make(order=True, name=True, subject=subject, body='感謝您的付款。')
        schedule_payment_confirmation(self.group)

    def changes(self):
        def rename():
            self.owner.first_name = '王大明'; self.owner.save()

        def copy_policy():
            ClientEmailPolicy.objects.update_or_create(client=self.tenant, defaults={'copy_emails': ['copy@example.test']})

        def template_edit():
            editor = User.objects.create_superuser(f'template-editor-{User.objects.count()}')
            api = APIClient()
            api.force_authenticate(editor)
            template = NotificationTemplate.objects.get()
            response = api.patch(
                f'/api/admin/snowland/notification-templates/{template.pk}/',
                {'body': '感謝您的付款。（改版）', 'subject': '付款完成 {customer_name}（改版）'}, format='json',
            )
            self.assertEqual(response.status_code, 200, response.data)

        def template_flag_off():
            NotificationTemplate.objects.update(show_customer_name=False)

        def move_address():
            Payment.objects.filter(pk=self.payment.pk).update(DataJSON={'contact': {'email': 'moved@example.test'}})

        def swap_account():
            other = User.objects.create_user(f'swap-{User.objects.count()}', self.owner.email, first_name='王小明')
            from booking.models import ReservationGroup
            ReservationGroup.objects.filter(pk=self.group.pk).update(user=other)

        def cancel_delivery():
            NotificationDelivery.objects.filter(status__in=('scheduled', 'sending')).update(status='cancelled')

        def payment_reversed():
            Payment.objects.filter(pk=self.payment.pk).update(status='refunded')

        return {'name changed': rename, 'BCC copy added': copy_policy, 'template body edited': template_edit,
                'template flag switched off': template_flag_off, 'address moved': move_address,
                'account swapped (bulk)': swap_account, 'delivery cancelled': cancel_delivery,
                'payment reversed': payment_reversed}

    def test_a_change_after_pickup_never_leaves_a_name_in_any_part_of_the_message_or_its_copies(self):
        for sender_name, sender in self.senders().items():
            for label, change in self.changes().items():
                with self.subTest(sender=sender_name, change=label):
                    self.ready()
                    with self.interleave(change):
                        sender()
                    delivery = NotificationDelivery.objects.get(recipient=self.owner.email)
                    cancelled = label in {'delivery cancelled', 'payment reversed'}
                    if cancelled:
                        self.assertEqual(delivery.status, 'cancelled')
                        self.assertEqual(mail.outbox, [])
                    else:
                        self.assertEqual(delivery.status, 'sent')
                        self.assertEqual(len(mail.outbox), 1)
                        message = mail.outbox[0]
                        self.assertEqual(message.to, [self.owner.email])
                        if label == 'BCC copy added':
                            self.assertEqual(message.bcc, ['copy@example.test'])
                        if label == 'template body edited':
                            self.assertIn('改版', message.subject)
                            self.assertIn('改版', message.body)
                        else:
                            for rendered in (message.subject, message.body):
                                self.assertNotIn('王小明', rendered)
                                self.assertNotIn('王大明', rendered)
                    sender()
                    self.sender_jobs()
                    self.sender_due()
                    self.assertEqual(len(mail.outbox), int(not cancelled))

    def test_unchanged_data_still_shows_the_confirmed_name_in_subject_or_as_a_body_row(self):
        for sender_name, sender in self.senders().items():
            with self.subTest(sender=sender_name, where='subject token'):
                self.ready(subject='付款完成 {customer_name}')
                sender()
                self.assertEqual(len(mail.outbox), 1)
                self.assertIn('王小明', mail.outbox[0].subject)
                self.assertIn(self.group.order_number, mail.outbox[0].body)
                self.assertEqual(mail.outbox[0].bcc, [])
            with self.subTest(sender=sender_name, where='managed body row'):
                self.ready(subject='付款完成')
                sender()
                self.assertEqual(len(mail.outbox), 1)
                self.assertIn('姓名：王小明', mail.outbox[0].body)
                self.assertIn(self.group.order_number, mail.outbox[0].body)

    def test_in_app_mirror_and_native_payment_confirmed_never_carry_the_name(self):
        self.ready()
        native = self.make(channel='in_app', subject='Payment {customer_name}',
                           body='Dear {customer_name}\nOrder {order_number}')
        ClientEmailPolicy.objects.create(client=self.tenant, copy_emails=['copy@example.test'])
        native_row, = schedule_group_notifications(self.group, 'payment_confirmed')
        self.assertEqual(native_row.template_id, native.pk)
        self.sender_jobs()
        native_row.refresh_from_db()
        self.assertEqual(native_row.status, 'sent')
        mirror = NotificationDelivery.objects.get(payload__has_key='in_app_mirror_of')
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.bcc, ['copy@example.test'])
        for subject, body in [(row.payload['in_app_subject'], row.payload['in_app_body'])
                              for row in (native_row, mirror)] + [(message.subject, message.body)]:
            self.assertTrue(subject)
            self.assertIn(self.group.order_number, body)
            for name in ('王小明', 'ORGANIZER-NAME-ONLY', '{customer_name}'):
                self.assertNotIn(name, subject)
                self.assertNotIn(name, body)

    def test_accepted_smtp_remains_sent_when_the_mirror_fails(self):
        from booking.management.commands.process_snowland_jobs import Command

        for sender in self.senders().values():
            self.ready()
            with patch.object(Command, '_sync_email_in_app', side_effect=ValueError('synthetic mirror failure')):
                sender()
            self.assertEqual(NotificationDelivery.objects.get().status, 'sent')
            self.sender_jobs()
            self.sender_due()
            self.assertEqual(len(mail.outbox), 1)

    def test_cancel_after_snapshot_wins_even_if_smtp_accepts_the_old_name(self):
        from django.core.mail.backends.locmem import EmailBackend

        send = EmailBackend.send_messages
        for sender in self.senders().values():
            self.ready()

            def cancel_and_accept(backend, messages):
                self.changes()['name changed']()
                self.changes()['delivery cancelled']()
                return send(backend, messages)

            with patch.object(EmailBackend, 'send_messages', cancel_and_accept):
                sender()
                self.sender_jobs()
                self.sender_due()
            self.assertEqual(NotificationDelivery.objects.get().status, 'cancelled')
            message, = mail.outbox
            self.assertIn('王小明', message.subject)

    def test_refusal_and_lost_reply_never_repeat_through_either_sender(self):
        from django.core.mail.backends.locmem import EmailBackend

        for sender_name, sender in self.senders().items():
            for failure, expected, accepts in (
                (smtplib.SMTPDataError(554, b'synthetic refusal'), 'failed', False),
                (smtplib.SMTPServerDisconnected('synthetic lost reply'), 'sending', True),
            ):
                with self.subTest(sender=sender_name, status=expected):
                    self.ready()
                    send = EmailBackend.send_messages

                    def deliver(backend, messages):
                        if accepts:
                            send(backend, messages)
                        raise failure

                    with patch.object(EmailBackend, 'send_messages', autospec=True, side_effect=deliver) as smtp:
                        sender()
                        self.sender_jobs()
                        self.sender_due()
                    smtp.assert_called_once()
                    self.assertEqual(NotificationDelivery.objects.get().status, expected)
                    self.assertEqual(len(mail.outbox), int(accepts))

    def test_smtp_acceptance_with_failed_status_write_leaves_committed_claim(self):
        from django.db import DatabaseError

        self.ready()
        queryset = type(NotificationDelivery.all_objects.all())
        update = queryset.update

        def fail_recording_sent(rows, **fields):
            if fields.get('status') == 'sent':
                raise DatabaseError('synthetic write failure after SMTP acceptance')
            return update(rows, **fields)

        with patch.object(queryset, 'update', fail_recording_sent):
            self.sender_due()
        self.assertEqual(NotificationDelivery.objects.get().status, 'sending')
        self.sender_jobs()
        self.sender_due()
        self.assertEqual(len(mail.outbox), 1)

    def test_outer_business_transaction_cannot_claim_or_send(self):
        from django.core.mail.backends.locmem import EmailBackend

        for sender in self.senders().values():
            self.ready()
            with patch.object(EmailBackend, 'open') as open_smtp:
                with self.assertRaisesMessage(RuntimeError, 'durable atomic block'):
                    with transaction.atomic():
                        sender()
            open_smtp.assert_not_called()
            self.assertEqual(NotificationDelivery.objects.get().status, 'scheduled')

    def test_generic_send_cannot_reuse_another_workers_payment_claim(self):
        from django.core.mail.backends.locmem import EmailBackend
        from booking.email_dispatch import EmailOnlySender

        self.ready()
        NotificationDelivery.objects.update(status='sending')
        delivery = NotificationDelivery.objects.get()
        with patch.object(EmailBackend, 'open') as open_smtp:
            result = EmailOnlySender()._transmit(delivery, timezone.now())
        self.assertEqual(result, (0, 0))
        open_smtp.assert_not_called()

    def test_admin_approval_before_snapshot_cancels_the_payment_notice(self):
        self.ready()
        Payment.objects.filter(pk=self.payment.pk).update(payment_method='credit_card')
        editor = APIClient()
        editor.force_authenticate(User.objects.create_superuser('cancel-editor'))

        def cancel_and_approve():
            requested = editor.post(
                f'/api/admin/snowland/orders/{self.group.pk}/cancel/', {'reason': 'schedule'}, format='json',
            )
            self.assertEqual(requested.status_code, 200, requested.data)
            cancellation = self.group.cancellation_requests.get()
            approved = editor.post(
                f'/api/admin/snowland/cancellations/{cancellation.pk}/process/', {'status': 'approved'}, format='json',
            )
            self.assertEqual(approved.status_code, 200, approved.data)

        with self.interleave(cancel_and_approve):
            self.sender_due()
        self.sender_jobs()
        delivery = NotificationDelivery.objects.get()
        self.assertEqual((delivery.status, delivery.error_message), ('cancelled', 'order_not_eligible:order_cancelled'))
        self.assertEqual(mail.outbox, [])


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentEmailAutocommitTests(TransactionTestCase):
    setUp = fixtures.ParticipantNotificationTests.setUp
    make = PaymentConfirmationRenderTests.make

    def test_both_jobs_see_the_claim_while_the_fake_transport_runs_in_autocommit(self):
        from django.core.mail.backends.locmem import EmailBackend

        self.make()
        delivery, = schedule_payment_confirmation(self.group)
        trace = []
        send = EmailBackend.send_messages

        def record(phase):
            state = NotificationDelivery.objects.get(pk=delivery.pk).status
            trace.append((phase, state, transaction.get_autocommit(), connection.in_atomic_block))

        def send_and_try_other_worker(backend, messages):
            record('send')
            run_sender('process_snowland_jobs')
            return send(backend, messages)

        with (
            patch.object(EmailBackend, 'open', side_effect=lambda: record('open')),
            patch.object(EmailBackend, 'send_messages', send_and_try_other_worker),
            patch.object(EmailBackend, 'close', side_effect=lambda: record('close')),
        ):
            run_sender('send_due_notification_emails')
            run_sender('process_snowland_jobs')
        self.assertEqual(trace, [(phase, 'sending', True, False) for phase in ('open', 'send', 'close')])
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(len(mail.outbox), 1)


@unittest.skipUnless(connection.vendor == 'mysql', 'requires independent MySQL row locks')
@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class PaymentWriteAndHandoffLockTests(_ShownFormMixin, TransactionTestCase):
    setUp = PaymentRecipientConfirmationApiTests.setUp
    authenticated = PaymentRecipientConfirmationApiTests.authenticated
    template = PaymentRecipientConfirmationApiTests.template
    order = PaymentRecipientConfirmationApiTests.order
    url = PaymentRecipientConfirmationApiTests.url

    def set_up_payment_email(self):
        group = self.order(self.campus_a, email=f'buyer-{User.objects.count()}@example.test')
        payment = Payment.objects.create(reservation_group=group, user=group.user, status='paid', payment_method='credit_card')
        api = self.authenticated(self.manager)
        shown = self.shown(api, group)
        self.assertEqual(self.submit(api, group, shown).status_code, 200)
        NotificationTemplate.objects.create(
            client=self.tenant, name='Synthetic payment notice', event='payment_confirmed', channel='email',
            subject='Paid {customer_name}', body='{customer_name}\n{order_number}',
            show_customer_name=True, show_order_number=True,
        )
        delivery, = schedule_payment_confirmation(group)
        return group, payment, shown, delivery

    def test_real_payment_write_blocks_confirmation_until_change_and_restore_commit(self):
        group, payment, shown, delivery = self.set_up_payment_email()
        changed = Event()
        locking = Event()
        finish_write = Event()

        def write():
            try:
                with transaction.atomic():
                    row = Payment.objects.get(pk=payment.pk)
                    row.DataJSON = {'contact': {'email': shown['address'], 'name': '代付人'}}
                    row.save(update_fields=['DataJSON'])
                    changed.set()
                    if not finish_write.wait(10):
                        raise AssertionError('confirmation did not reach the order lock')
                    row.DataJSON = {}
                    row.save(update_fields=['DataJSON'])
            finally:
                connections.close_all()

        def confirm():
            def observe(execute, sql, params, many, context):
                if 'booking_reservationgroup' in sql and 'FOR UPDATE' in sql:
                    locking.set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(observe):
                    return self.submit(self.authenticated(self.manager), group, shown).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(write)
            try:
                self.assertTrue(changed.wait(10))
                confirmer = pool.submit(confirm)
                self.assertTrue(locking.wait(10))
                with self.assertRaises(TimeoutError):
                    confirmer.result(timeout=0.2)
            finally:
                finish_write.set()
            writer.result(timeout=10)
            self.assertEqual(confirmer.result(timeout=10), 409)

        self.assertIsNotNone(PaymentRecipientNameConfirmation.objects.get(group=group).invalidated_at)
        run_sender('process_snowland_jobs')
        run_sender('send_due_notification_emails')
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        message, = mail.outbox
        self.assertIn(group.order_number, message.body)
        self.assertNotIn('王小明', message.subject + message.body)

    @staticmethod
    def limit_lock_wait():
        with connection.cursor() as cursor:
            cursor.execute('SET SESSION innodb_lock_wait_timeout = 2')

    def payment_sender(self, command):
        from django.db import OperationalError

        lock_errors = []

        def observe(execute, sql, params, many, context):
            try:
                return execute(sql, params, many, context)
            except OperationalError as exc:
                if exc.args and exc.args[0] in (1205, 1213):
                    lock_errors.append(exc.args[0])
                raise

        try:
            self.limit_lock_wait()
            with connection.execute_wrapper(observe):
                run_sender(command)
            self.assertEqual(lock_errors, [])
        finally:
            connections.close_all()

    def test_template_admin_write_can_hold_the_tenant_while_payment_email_takes_its_snapshot(self):
        from django.core.mail.backends.locmem import EmailBackend

        group, _, _, delivery = self.set_up_payment_email()
        editor_ready = Event()
        write = Event()
        in_smtp = Event()
        finish_send = Event()
        real_send = EmailBackend.send_messages
        template_url = f'/api/admin/snowland/notification-templates/{delivery.template_id}/'

        def edit():
            def pause_before_update(execute, sql, params, many, context):
                if sql.startswith('UPDATE `booking_notificationtemplate`'):
                    editor_ready.set()  # the real admin endpoint already holds Client
                    if not write.wait(8):
                        raise AssertionError('the template update was never released')
                return execute(sql, params, many, context)

            try:
                self.limit_lock_wait()
                with connection.execute_wrapper(pause_before_update):
                    api = self.authenticated(self.superuser)
                    return api.patch(template_url, {'subject': '新版付款通知', 'body': '新版付款內容'}, format='json')
            finally:
                connections.close_all()

        def send(backend, messages):
            self.assertTrue(transaction.get_autocommit())
            self.assertFalse(connection.in_atomic_block)
            in_smtp.set()
            if not finish_send.wait(8):
                raise AssertionError('the SMTP fixture was never released')
            return real_send(backend, messages)

        with patch.object(EmailBackend, 'send_messages', send), ThreadPoolExecutor(max_workers=2) as pool:
            editor = pool.submit(edit)
            try:
                self.assertTrue(editor_ready.wait(5))
                sender = pool.submit(self.payment_sender, 'process_snowland_jobs')
                self.assertTrue(in_smtp.wait(5), 'the final snapshot waited on the template editor')
                write.set()
                response = editor.result(timeout=5)
                self.assertEqual(response.status_code, 200, response.data)
            finally:
                write.set()
                finish_send.set()
            sender.result(timeout=5)

        run_sender('send_due_notification_emails')
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, 'sent')
        self.assertEqual(NotificationTemplate.objects.get(pk=delivery.template_id).body, '新版付款內容')
        message, = mail.outbox
        self.assertIn('王小明', message.subject)
        self.assertIn(group.order_number, message.body)

    def test_same_school_reports_payment_and_same_order_cancels_during_smtp_io(self):
        from booking.models import Booking
        from django.core.mail.backends.locmem import EmailBackend

        self.tenant.bank_name = 'QA bank'
        self.tenant.bank_branch = 'QA branch'
        self.tenant.bank_account_number = 'QA account'
        self.tenant.bank_account_holder = 'QA holder'
        self.tenant.save()
        self.limit_lock_wait()
        for phase, command in (
            ('open', 'send_due_notification_emails'),
            ('send_messages', 'process_snowland_jobs'),
            ('close', 'send_due_notification_emails'),
        ):
            with self.subTest(phase=phase):
                NotificationDelivery.objects.all().delete()
                NotificationTemplate.objects.all().delete()
                mail.outbox.clear()
                group, _, _, delivery = self.set_up_payment_email()
                Booking.objects.create(
                    reservation=group.reservations.get(), date=timezone.localdate() + timedelta(days=3),
                    start_time=time(9), end_time=time(11),
                )
                other = self.order(self.campus_a, email=f'reporter-{phase}@example.test')
                other.reservations.update(status='auto_assigned')
                payment = Payment.objects.create(
                    reservation_group=other, user=other.user, status='unpaid',
                    expires_at=timezone.now() + timedelta(days=1),
                )
                entered_smtp = Event()
                finish = Event()
                real = getattr(EmailBackend, phase)

                def pause(backend, *args):
                    self.assertTrue(transaction.get_autocommit())
                    self.assertFalse(connection.in_atomic_block)
                    entered_smtp.set()
                    if not finish.wait(8):
                        raise AssertionError('the SMTP fixture was never released')
                    return real(backend, *args)

                with patch.object(EmailBackend, phase, pause), ThreadPoolExecutor(max_workers=1) as pool:
                    sender = pool.submit(self.payment_sender, command)
                    try:
                        self.assertTrue(entered_smtp.wait(5))
                        report = self.authenticated(other.user).post(
                            '/booking/snowland/api/process-payment/',
                            {'reservation_group_id': other.pk, 'payment_type': 'bank_transfer', 'sender_account': '12345'},
                            format='json',
                        )
                        self.assertEqual(report.status_code, 200, report.data)
                        admin = self.authenticated(self.superuser)
                        requested = admin.post(
                            f'/api/admin/snowland/orders/{group.pk}/cancel/', {'reason': 'schedule'}, format='json',
                        )
                        self.assertEqual(requested.status_code, 200, requested.data)
                        cancellation = group.cancellation_requests.get()
                        approval = admin.post(
                            f'/api/admin/snowland/cancellations/{cancellation.pk}/process/',
                            {'status': 'approved'}, format='json',
                        )
                        self.assertEqual(approval.status_code, 200, approval.data)
                    finally:
                        finish.set()
                    sender.result(timeout=5)

                run_sender('process_snowland_jobs')
                run_sender('send_due_notification_emails')
                payment.refresh_from_db()
                cancellation.refresh_from_db()
                delivery.refresh_from_db()
                self.assertEqual((payment.status, cancellation.status, delivery.status), ('pending', 'approved', 'sent'))
                self.assertEqual(list(group.reservations.values_list('status', flat=True)), ['cancelled'])
                message, = mail.outbox
                self.assertEqual(message.to, [group.user.email])
                self.assertIn('王小明', message.subject)
