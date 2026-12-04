import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import CommandError
from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client, ClientMemberProfile
from Control.models import TenantStaffMembership
from Resorts.models import Campus
from booking.loyalty import checkout_rewards
from booking.management.commands.import_snowland_orders import Command as LegacyImport
from booking.models import (
    LearnerProfile, MemberDetail, MemberLoyaltyAccount, MemberLoyaltyEntry, MemberLoyaltyPolicy, MemberLoyaltyReview,
    MemberWaiverSignature, OrderLoyalty, ParticipantInvitation, Payment, Reservation, ReservationGroup,
)


class MemberMergeTests(TestCase):
    base = '/api/admin/snowland/customers/'
    member_auth = '/booking/snowland/api/member-auth/'
    password = 'test-password'

    def setUp(self):
        self.tenant = Client.objects.create(name='QA', internal_code='snowland')
        self.other = Client.objects.create(name='Other QA', internal_code='other-qa')
        self.campus = Campus.objects.create(client=self.tenant, code='a', name='QA A')
        self.source = self.member('source')
        self.target = self.member('target')
        self.staff = self.actor('merge-operator', ['member_directory', 'member_merge'])
        self.api = APIClient()
        self.api.force_authenticate(self.staff)
        self.order = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.source,
                                                      booking_contact={'source': 'qa'})
        self.payment = Payment.objects.create(reservation_group=self.order, user=self.source, status='paid',
                                              DataJSON={'amount': 1234})

    def member(self, name):
        user = User.objects.create_user(name, email=f'{name}@example.test', password=self.password)
        ClientMemberProfile.objects.create(client=self.tenant, user=user, referral_code=name.upper())
        return user

    def actor(self, name, grants, *, role='hq_admin', all_campuses=True, superuser=False):
        user = User.objects.create_user(name, password=self.password, is_superuser=superuser)
        profile = TenantStaffMembership.objects.create(
            user=user, client=self.tenant, is_manager=True, role=role,
            all_campuses=all_campuses, admin_permissions=grants,
        )
        profile.campuses.add(self.campus)
        return user

    def request_merge(self, operation='preview', api=None, **changes):
        return (api or self.api).post(
            self.base + f'merge/{operation}/',
            {'source_id': self.source.pk, 'target_id': self.target.pk, **changes},
            format='json',
        )

    def preview(self):
        result = self.request_merge()
        self.assertEqual(result.status_code, 200, result.data)
        return result.data['data']

    def token(self):
        plan = self.preview()
        self.assertTrue(plan['preview_token'], plan['conflicts'])
        return plan['preview_token']

    def check_unmerged(self):
        self.order.refresh_from_db()
        self.source.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.order.user_id, self.source.pk)
        self.assertEqual(self.payment.user_id, self.source.pk)
        self.assertTrue(self.source.is_active)
        self.assertFalse(LogEntry.objects.exists())

    def test_requires_explicit_tenant_grant_even_for_default_hq_or_superuser(self):
        for actor in (self.source, self.actor('hq-default', None), self.actor('hq-directory', ['member_directory']),
                      self.actor('root', None, superuser=True),
                      self.actor('no-global-scope', ['member_merge'], all_campuses=False),
                      self.actor('campus-operator', ['member_merge'], role='campus_manager')):
            with self.subTest(actor=actor.username):
                client = APIClient()
                client.force_authenticate(actor)
                self.assertEqual(self.request_merge(api=client).status_code, 403)
                self.assertEqual(self.request_merge('confirm', api=client).status_code, 403)
        self.api.credentials(HTTP_X_CAMPUS_ID=str(self.campus.pk))
        self.assertEqual(self.request_merge().status_code, 403)
        self.check_unmerged()

    def test_cross_tenant_and_unknown_provenance_return_403(self):
        token = self.token()
        foreign = User.objects.create_user('foreign')
        ClientMemberProfile.objects.create(client=self.other, user=foreign, referral_code='OTHER')
        for choices in ({'source_id': foreign.pk}, {'target_id': foreign.pk}):
            self.assertEqual(self.request_merge(**choices).status_code, 403)
            self.assertEqual(self.request_merge('confirm', preview_token=token, **choices).status_code, 403)
        ClientMemberProfile.objects.create(client=self.other, user=self.source, referral_code='SHARED')
        self.assertEqual(self.request_merge().status_code, 403)
        self.assertEqual(self.request_merge('confirm', preview_token=token).status_code, 403)
        ClientMemberProfile.objects.filter(client=self.other, user=self.source).delete()
        ReservationGroup.objects.create(user=self.source)
        self.assertEqual(self.request_merge().status_code, 403)
        self.check_unmerged()

    def test_preview_is_read_only_and_merge_preserves_order_payment_and_learning_history(self):
        archived = ReservationGroup.objects.create(client=self.tenant, user=self.source, is_deleted=True)
        lesson = Reservation.objects.create(group=self.order)
        learner = LearnerProfile.objects.create(client=self.tenant, owner=self.source, name='QA Learner')
        seat = MemberDetail.objects.create(reservation=lesson, guardian=self.source, learner=learner,
                                           evaluation_display_name='原學員暱稱')
        MemberDetail.all_objects.create(reservation=lesson, user=self.source, is_active=False)
        untouched = MemberDetail.objects.create(reservation=lesson, user=self.target, evaluation_display_name='保留暱稱')
        invitation = ParticipantInvitation.objects.create(
            member=seat, accepted_by=self.source, accepted_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=2), binding_role='guardian',
        )
        signature = MemberWaiverSignature.objects.create(
            member=seat, signer=self.source, signer_name='QA signer', signer_role='guardian',
            signed_at=timezone.now(), strokes=[],
        )
        ClientMemberProfile.objects.filter(client=self.tenant, user=self.source).update(line_user_id='qa-line')
        preview = self.preview()
        self.assertEqual(preview['conflicts'], [])
        self.assertEqual([row['pk'] for row in preview['orders']], [self.order.pk, archived.pk])
        self.assertTrue(preview['orders'][1]['is_deleted'])
        self.assertEqual(preview['counts']['payments'], 1)
        self.assertTrue(preview['retired_referral_code'])
        self.check_unmerged()

        result = self.request_merge('confirm', preview_token=preview['preview_token'])
        self.assertEqual(result.status_code, 200, result.data)
        for row in (self.order, self.payment, self.source, self.target, learner, seat, invitation, signature, archived):
            row.refresh_from_db()
        self.assertFalse(self.source.is_active)
        self.assertTrue(self.target.is_active)
        self.assertEqual(self.order.user_id, self.target.pk)
        self.assertEqual(archived.user_id, self.target.pk)
        self.assertTrue(archived.is_deleted)
        self.assertEqual(self.order.booking_contact, {'source': 'qa'})
        self.assertEqual(self.payment.user_id, self.target.pk)
        self.assertEqual(self.payment.status, 'paid')
        self.assertEqual(self.payment.DataJSON, {'amount': 1234})
        self.assertEqual((learner.owner_id, seat.guardian_id, invitation.accepted_by_id), (self.target.pk,) * 3)
        self.assertEqual(seat.learner_id, learner.pk)
        self.assertIsNone(seat.evaluation_display_name)
        untouched.refresh_from_db()
        self.assertEqual(untouched.evaluation_display_name, '保留暱稱')
        self.assertEqual(signature.signer_id, self.source.pk)
        self.assertTrue(MemberDetail.all_objects.filter(reservation=lesson, user=self.target, is_active=False).exists())
        self.assertEqual(ClientMemberProfile.objects.get(client=self.tenant, user=self.target).line_user_id, 'qa-line')

        audit = LogEntry.objects.get(pk=result.data['data']['audit_id'])
        message = json.loads(audit.change_message)
        self.assertEqual(audit.user_id, self.staff.pk)
        self.assertIsNotNone(audit.action_time)
        self.assertEqual((message['action'], message['tenant_id'], message['source_id'], message['target_id']),
                         ('member_merge', self.tenant.pk, self.source.pk, self.target.pk))
        self.assertEqual(message['moved']['orders'], [self.order.pk, archived.pk])
        self.assertEqual(message['moved']['participant_guardians'], [seat.pk])
        self.assertNotIn('@example.test', audit.change_message)
        name_audit = LogEntry.objects.get(content_type=ContentType.objects.get_for_model(MemberDetail),
                                          object_id=str(seat.pk))
        self.assertEqual(name_audit.user_id, self.staff.pk)
        self.assertEqual(json.loads(name_audit.change_message), {
            'field': 'evaluation_display_name', 'old': '原學員暱稱', 'new': None,
        })
        self.assertEqual(self.request_merge('confirm', preview_token=preview['preview_token']).status_code, 409)
        self.assertEqual(LogEntry.objects.count(), 2)

    def test_pristine_target_keeps_source_loyalty_and_referral_history(self):
        account = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.source, points=10, reward_balance=-2)
        target = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.target)
        original_revision = target.updated_at
        referred_member = self.member('referred')
        referred = MemberLoyaltyAccount.objects.create(client=self.tenant, user=referred_member)
        loyalty_order = OrderLoyalty.objects.create(group=self.order, account=account, rules={}, policy_revision=0)
        other_order = OrderLoyalty.objects.create(
            group=ReservationGroup.objects.create(client=self.tenant, user=referred_member),
            account=referred, referrer=account, rules={}, policy_revision=0,
        )
        entry = MemberLoyaltyEntry.objects.create(account=account, order=loyalty_order, rewards_delta=-2)
        review = MemberLoyaltyReview.objects.create(account=account, reason='QA')
        MemberLoyaltyPolicy.objects.create(client=self.tenant, rules={'enabled': True})
        preview = self.token()
        response = self.request_merge('confirm', preview_token=preview)
        self.assertEqual(response.status_code, 200, response.data)
        for row in (account, target, loyalty_order, other_order, entry, review):
            row.refresh_from_db()
        self.assertEqual((target.points, target.reward_balance, account.points, account.reward_balance), (10, -2, 0, 0))
        self.assertGreater(target.updated_at, original_revision)
        self.assertEqual((loyalty_order.account_id, other_order.referrer_id, entry.account_id, review.account_id),
                         (target.pk,) * 4)
        self.assertEqual(entry.rewards_delta, -2)
        with self.assertRaisesMessage(ValueError, '找不到此學校的推薦碼'):
            checkout_rewards(self.tenant, self.member('fresh'), {}, 0, 'SOURCE')

    def test_conflicts_are_explained_and_disallow_confirmation(self):
        token = self.token()
        User.objects.filter(pk=self.source.pk).update(email=self.target.email.upper())
        duplicate = self.preview()
        self.assertIsNone(duplicate['preview_token'])
        self.assertTrue(any('信箱有重複' in line for line in duplicate['conflicts']))
        User.objects.filter(pk=self.source.pk).update(email=self.source.email)
        MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.source, reward_balance=1)
        MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.target, previous_points=1)
        ClientMemberProfile.objects.filter(client=self.tenant, user=self.source).update(line_user_id='qa-source')
        ClientMemberProfile.objects.filter(client=self.tenant, user=self.target).update(line_user_id='qa-target')
        Payment.objects.filter(pk=self.payment.pk).update(status='pending')
        plan = self.preview()
        self.assertIsNone(plan['preview_token'])
        for expected in ('點數', 'LINE', '付款'):
            self.assertTrue(any(expected in line for line in plan['conflicts']), plan['conflicts'])
        self.assertEqual(self.request_merge('confirm', preview_token=token).status_code, 409)
        self.check_unmerged()

    def test_self_referral_is_blocked(self):
        source = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.source)
        target = MemberLoyaltyAccount.objects.create(client=self.tenant, user=self.target)
        OrderLoyalty.objects.create(group=self.order, account=source, referrer=target, rules={}, policy_revision=0)
        self.assertTrue(any('自我推薦' in reason for reason in self.preview()['conflicts']))
        self.check_unmerged()

    def test_stale_preview_and_actor_mismatch_cannot_write(self):
        token = self.token()
        second = APIClient()
        second.force_authenticate(self.actor('second-operator', ['member_merge']))
        self.assertEqual(self.request_merge('confirm', api=second, preview_token=token).status_code, 409)
        self.assertEqual(self.request_merge('confirm').status_code, 409)
        ReservationGroup.objects.create(client=self.tenant, user=self.source)
        self.assertEqual(self.request_merge('confirm', preview_token=token).status_code, 409)
        self.check_unmerged()

    def test_audit_failure_rolls_back_the_entire_transaction(self):
        token = self.token()
        with patch('API.member_merge.LogEntry.objects.create', side_effect=RuntimeError('QA audit write failed')):
            with self.assertRaisesMessage(RuntimeError, 'QA audit write failed'):
                self.request_merge('confirm', preview_token=token)
        self.check_unmerged()
        self.assertEqual(self.request_merge('confirm', preview_token=token).status_code, 200)

    def test_real_session_csrf_source_retirement_and_target_order_access(self):
        source_client = APIClient()
        self.assertTrue(source_client.login(username=self.source.username, password=self.password))
        browser = APIClient(enforce_csrf_checks=True)
        self.assertTrue(browser.login(username=self.staff.username, password=self.password))
        self.assertEqual(self.request_merge(api=browser).status_code, 403)
        browser.get(self.base)
        browser.credentials(HTTP_X_CSRFTOKEN=browser.cookies['csrftoken'].value)
        plan = self.request_merge(api=browser).data['data']
        self.assertEqual(self.request_merge('confirm', api=browser, preview_token=plan['preview_token']).status_code, 200)
        center = '/booking/snowland/api/member-center/'
        self.assertEqual(source_client.get(center).status_code, 401)
        self.assertEqual(source_client.post(self.member_auth, {
            'action': 'login', 'email': self.source.email, 'password': self.password,
        }, format='json').status_code, 400)
        self.assertTrue(source_client.login(username=self.target.username, password=self.password))
        response = source_client.get(center)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.order.pk, [order['id'] for order in response.data['orders']])
        with self.assertRaisesMessage(CommandError, '會員帳號已停用'):
            LegacyImport()._import_group(self.tenant, 'qa-legacy-row', [(2, {'W': self.source.email})])


@skipUnlessDBFeature('has_select_for_update')
class ConcurrentMemberMergeTests(TransactionTestCase):
    def test_same_preview_submitted_on_two_connections_writes_one_audit(self):
        tenant = Client.objects.create(name='QA', internal_code='snowland')
        operator = User.objects.create_user('qa-operator')
        TenantStaffMembership.objects.create(user=operator, client=tenant, is_manager=True, role='hq_admin',
                                             all_campuses=True, admin_permissions=['member_merge'])
        source = User.objects.create_user('qa-source')
        target = User.objects.create_user('qa-target')
        for user in (source, target):
            ClientMemberProfile.objects.create(client=tenant, user=user, referral_code=user.username)
        group = ReservationGroup.objects.create(client=tenant, user=source)
        api = APIClient()
        api.force_authenticate(operator)
        base = '/api/admin/snowland/customers/merge/'
        payload = {'source_id': source.pk, 'target_id': target.pk}
        preview = api.post(base + 'preview/', payload, format='json')
        self.assertEqual(preview.status_code, 200)
        payload['preview_token'] = preview.data['data']['preview_token']
        barrier = Barrier(2, timeout=10)

        def confirm():
            try:
                client = APIClient()
                client.force_authenticate(operator)
                barrier.wait()
                return client.post(base + 'confirm/', payload, format='json').status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(pool.map(lambda _: confirm(), range(2)))
        self.assertEqual(statuses, [200, 409])
        group.refresh_from_db()
        self.assertEqual(group.user_id, target.pk)
        self.assertEqual(LogEntry.objects.count(), 1)
