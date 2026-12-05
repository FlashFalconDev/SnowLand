"""Plan and apply a same-school customer account merge."""
import hashlib
import json

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import OperationalError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from Client.models import Client, ClientMemberProfile
from Coach.models import Coach
from Control.models import TenantStaffMembership, UserProfile
from booking.evaluation_display_names import set_evaluation_display_name
from booking.models import (
    LearnerProfile, MemberDetail, MemberLoyaltyAccount, MemberLoyaltyEntry, MemberLoyaltyReview,
    MemberProfile, NotificationDelivery, OrderLoyalty, ParticipantInvitation, Payment, ReservationGroup,
    StaffBookingLink,
)
from chatbooking.models import ChatBookingSession

from .admin_permissions import user_has_admin_permission
from .admin_views import IsTenantManager, _is_headquarters

PREVIEW_SALT = 'snowland.member-merge'
PREVIEW_MAX_AGE = 15 * 60

# Each direct customer relationship is checked on both users before the global
# login can be retired. Use unfiltered managers for archived orders and seats.
TENANT_RELATIONS = (
    (ReservationGroup.all_objects, 'user', 'client_id'),
    (ReservationGroup.all_objects, 'referral_user', 'client_id'),
    (Payment.all_objects, 'user', 'reservation_group__client_id'),
    (MemberDetail.all_objects, 'user', 'reservation__group__client_id'),
    (MemberDetail.all_objects, 'guardian', 'reservation__group__client_id'),
    (LearnerProfile.objects, 'owner', 'client_id'),
    (ParticipantInvitation.all_objects, 'accepted_by', 'member__reservation__group__client_id'),
    (MemberLoyaltyAccount.objects, 'user', 'client_id'),
    (ClientMemberProfile.objects, 'user', 'client_id'),
    (StaffBookingLink.objects, 'used_by', 'client_id'),
    (ChatBookingSession.objects, 'user', 'client_id'),
)

LOYALTY_EMPTY = {
    'points': 0, 'reward_balance': 0, 'opening_points': None, 'opening_rewards': None,
    'previous_points': 0, 'level': 'new', 'alumni_verified': False,
}


class MergeInput(serializers.Serializer):
    source_id = serializers.IntegerField(min_value=1, max_value=2147483647)
    target_id = serializers.IntegerField(min_value=1, max_value=2147483647)
    preview_token = serializers.CharField(required=False, max_length=512)


def _check_school(tenant_id, user_ids):
    scopes = {user_id: set() for user_id in user_ids}
    for manager, owner, scope in TENANT_RELATIONS:
        for user_id, client_id in manager.filter(**{f'{owner}__in': user_ids}).values_list(
            f'{owner}_id', scope,
        ).distinct():
            scopes[user_id].add(client_id)
    if any(scope != {tenant_id} for scope in scopes.values()):
        raise PermissionDenied('兩個帳號都須只屬於目前學校，且所有關聯須有明確的學校歸屬。')


class MergePlan:
    def __init__(self, tenant, source, target, lock):
        self.tenant = tenant
        self.source = source
        self.target = target
        self.lock = lock
        self.moves = {}
        self.details = {}
        self.conflicts = []
        self.changes = []
        self.orders = []
        self.retired_referral_code = False

    def rows(self, qs, *fields):
        # Keep locks on the same rows through validation, writes and audit.
        qs = qs.order_by('pk')
        if self.lock:
            qs = qs.select_for_update()
        return list(qs.values('pk', *fields))

    def move(self, key, rows, manager, **changes):
        if rows:
            ids = [row['pk'] for row in rows]
            self.moves[key] = ids
            self.changes.append((manager.filter(pk__in=ids), changes))

    def orders_and_learners(self):
        source, target = self.source, self.target
        groups = ReservationGroup.all_objects
        payments = Payment.all_objects
        members = MemberDetail.all_objects
        learners = LearnerProfile.objects
        invitations = ParticipantInvitation.all_objects

        orders = self.rows(groups.filter(user=source), 'order_number', 'is_deleted', 'is_test', 'campus__client_id')
        if any(row['campus__client_id'] not in (None, self.tenant.pk) for row in orders):
            self.conflicts.append('有訂單的校區與學校歸屬不一致，請先核對。')
        order_ids = [row['pk'] for row in orders]
        self.orders = [{key: row[key] for key in ('pk', 'order_number', 'is_deleted', 'is_test')} for row in orders]
        self.move('orders', orders, groups, user=target)

        payment_rows = self.rows(
            payments.filter(Q(reservation_group_id__in=order_ids) | Q(user=source)),
            'user_id', 'reservation_group__user_id', 'reservation_group__newebpay_form_issued',
            'reservation_group__is_deleted', 'status', 'is_deleted', 'payment_account__client_id',
        )
        if any(row['reservation_group__user_id'] not in (source.pk, target.pk)
               or row['user_id'] not in (None, source.pk, target.pk)
               or row['payment_account__client_id'] not in (None, self.tenant.pk) for row in payment_rows):
            self.conflicts.append('付款和訂單的帳號或收款學校不一致，請先核對。')
        if any(not row['is_deleted'] and not row['reservation_group__is_deleted'] and (
            row['status'] == 'pending' or (
                row['status'] == 'unpaid' and row['reservation_group__newebpay_form_issued']
            )
        ) for row in payment_rows):
            self.conflicts.append('有待對帳或已發出藍新付款表單的訂單，請先完成付款確認。')
        self.details.update(orders=orders, payments=payment_rows)
        self.move('payments', [row for row in payment_rows if row['user_id'] == source.pk], payments, user=target)

        learner_rows = self.rows(learners.filter(owner=source), 'name')
        self.details['learners'] = learner_rows
        self.move('learners', learner_rows, learners, owner=target)
        learner_ids = self.moves.get('learners', [])
        seats = self.rows(members.filter(Q(user=source) | Q(guardian=source) | Q(learner_id__in=learner_ids)),
                          'user_id', 'guardian_id', 'learner_id', 'learner__owner_id', 'learner__client_id',
                          'reservation__group__client_id', 'reservation__group_id')
        for row in seats:
            owner_id = row['guardian_id'] or row['user_id']
            if row['reservation__group__client_id'] != self.tenant.pk or (
                row['learner_id'] and (row['learner__client_id'] != self.tenant.pk or row['learner__owner_id'] != owner_id)
            ) or (row['user_id'] == source.pk and row['guardian_id'] == target.pk) or (
                row['user_id'] == target.pk and row['guardian_id'] == source.pk
            ):
                self.conflicts.append('學員檔案與本人、監護人或學校的歸屬不一致，請先核對。')
                break
        self.move('participant_accounts', [row for row in seats if row['user_id'] == source.pk], members, user=target)
        self.move('participant_guardians', [row for row in seats if row['guardian_id'] == source.pk], members, guardian=target)
        self.details['participant_accounts'] = seats
        accepted = self.rows(invitations.filter(accepted_by=source), 'member_id', 'accepted_at', 'binding_role',
                             'member__user_id', 'member__guardian_id')
        role_fields = {'guardian': 'member__guardian_id', 'self': 'member__user_id'}
        if any(not row['accepted_at'] or row.get(role_fields.get(row['binding_role'])) != source.pk for row in accepted):
            self.conflicts.append('邀請紀錄與學員綁定帳號不一致，請先核對。')
        self.move('accepted_invitations', accepted, invitations, accepted_by=target)

        related_orders = set(order_ids) | {row['reservation__group_id'] for row in seats}
        if self.rows(NotificationDelivery.objects.live().filter(group_id__in=related_orders, status='sending')):
            self.conflicts.append('相關訂單有發送中的通知，請待發送結束後重新預覽。')
        if groups.filter(user=source, referral_user__in=(source, target)).exists() or groups.filter(referral_user=source).exists():
            self.conflicts.append('有使用這兩個帳號的員工介紹費歸屬，請先核對。')

    def school_profile(self):
        profiles = ClientMemberProfile.objects
        rows = self.rows(profiles.filter(client=self.tenant, user__in=(self.source, self.target)),
                         'user_id', 'line_user_id', 'display_name', 'referral_code')
        by_user = {row['user_id']: row for row in rows}
        source = by_user.get(self.source.pk)
        target = by_user.get(self.target.pk)
        self.retired_referral_code = bool(source and target)
        source_line = source['line_user_id'] if source else ''
        target_line = target['line_user_id'] if target else ''
        legacy = self.rows(MemberProfile.objects.filter(user__in=(self.source, self.target)),
                           'user_id', 'line_user_id', 'points', 'level', 'previous_points', 'alumni_verified')
        if any(row['line_user_id'] and row['line_user_id'] !=
               (source_line if row['user_id'] == self.source.pk else target_line) for row in legacy):
            self.conflicts.append('舊版 LINE 綁定無法核對，請先確認帳號歸屬。')
        if source_line and (target_line not in ('', source_line) or profiles.filter(
            client=self.tenant, line_user_id=source_line, user__is_active=True,
        ).exclude(user__in=(self.source, self.target)).exists()):
            self.conflicts.append('LINE 綁定有衝突，請先核對要保留的綁定。')
        revised_at = timezone.now()
        if source and not target:
            self.move('school_profile', [source], profiles, user=self.target, updated_at=revised_at)
        elif source_line:
            if not target_line:
                self.move('line_binding', [target], profiles, line_user_id=source_line, updated_at=revised_at)
            self.move('retired_line_binding', [source], profiles, line_user_id='', updated_at=revised_at)
        self.details.update(profiles=rows, legacy_profiles=legacy)
        return {row['user_id']: row['display_name'] for row in rows}

    def loyalty(self):
        accounts = MemberLoyaltyAccount.objects
        orders = OrderLoyalty.all_objects
        entries = MemberLoyaltyEntry.all_objects
        reviews = MemberLoyaltyReview.objects
        by_user = {row['user_id']: row for row in self.rows(
            accounts.filter(client=self.tenant, user__in=(self.source, self.target)), 'user_id', *LOYALTY_EMPTY,
        )}
        source = by_user.get(self.source.pk)
        target = by_user.get(self.target.pk)
        ids = [row['pk'] for row in by_user.values()]
        order_rows = self.rows(orders.filter(
            Q(account_id__in=ids) | Q(referrer_id__in=ids) | Q(group_id__in=self.moves.get('orders', [])),
        ), 'group__client_id', 'group__user_id', 'account_id', 'account__user_id', 'account__client_id',
            'referrer_id', 'referrer__user_id', 'referrer__client_id')
        if any(row['group__client_id'] != self.tenant.pk or row['account__client_id'] != self.tenant.pk
               or row['referrer__client_id'] not in (None, self.tenant.pk)
               or row['group__user_id'] != row['account__user_id'] for row in order_rows):
            self.conflicts.append('訂單與點數帳本的帳號或學校歸屬不一致，請先核對。')
        pair = {self.source.pk, self.target.pk}
        if any(row['account__user_id'] in pair and row['referrer__user_id'] in pair for row in order_rows):
            self.conflicts.append('這兩個帳號之間有會員推薦關係，合併會形成自我推薦。')

        entry_rows = self.rows(entries.filter(account_id__in=ids), 'account_id', 'order__group__client_id',
                               'order__account_id', 'order__referrer_id')
        review_rows = self.rows(reviews.filter(account_id__in=ids), 'account_id')
        self.details.update(loyalty_accounts=by_user, loyalty_orders=order_rows, loyalty_entries=entry_rows, loyalty_reviews=review_rows)
        if any(row['order__group__client_id'] != self.tenant.pk or row['account_id'] not in
               (row['order__account_id'], row['order__referrer_id']) for row in entry_rows):
            self.conflicts.append('點數流水的帳號或學校歸屬不一致，請先核對。')

        def has_history(account):
            pk = account['pk']
            return (any(account[key] != value for key, value in LOYALTY_EMPTY.items()
                        if key not in ('opening_points', 'opening_rewards'))
                    or bool(account['opening_points'] or account['opening_rewards'])
                    or any(pk in (row['account_id'], row['referrer_id']) for row in order_rows)
                    or any(row['account_id'] == pk for row in entry_rows + review_rows))

        if any((row['points'] or row['previous_points'] or row['alumni_verified'] or row['level'] != 'new')
               and (row['user_id'] not in by_user or not has_history(by_user[row['user_id']]))
               for row in self.details['legacy_profiles']):
            self.conflicts.append('有尚未歸戶的舊版會員點數或等級，請先由帳務核對。')

        if not source:
            return
        if not target:
            self.move('loyalty_account', [source], accounts, user=self.target, updated_at=timezone.now())
            return
        if not has_history(source):
            return
        if has_history(target):
            self.conflicts.append('兩個帳號都有點數、紅利、舊生審核或推薦紀錄，請先由帳務核對。')
            return
        values = {key: source[key] for key in LOYALTY_EMPTY}
        revised_at = timezone.now()
        self.move('loyalty_account', [target], accounts, **values, updated_at=revised_at)
        self.move('retired_loyalty_account', [source], accounts, **LOYALTY_EMPTY, updated_at=revised_at)
        self.move('loyalty_orders', [row for row in order_rows if row['account_id'] == source['pk']], orders, account_id=target['pk'])
        self.move('loyalty_referrals', [row for row in order_rows if row['referrer_id'] == source['pk']], orders, referrer_id=target['pk'])
        self.move('loyalty_entries', [row for row in entry_rows if row['account_id'] == source['pk']], entries, account_id=target['pk'])
        self.move('loyalty_reviews', [row for row in review_rows if row['account_id'] == source['pk']], reviews, account_id=target['pk'])

    def build(self):
        source, target = self.source, self.target
        ids = (source.pk, target.pk)
        if not source.is_active or not target.is_active:
            self.conflicts.append('其中一個帳號已停用。')
        if target.email and User.objects.filter(email__iexact=target.email).exclude(pk=target.pk).exists():
            self.conflicts.append('保留帳號的登入信箱有重複紀錄，請先核對登入帳號。')
        if any(user.is_staff or user.is_superuser for user in (source, target)) or (
            TenantStaffMembership.objects.filter(user_id__in=ids).exists()
            or UserProfile.objects.filter(user_id__in=ids).filter(Q(is_manager=True) | Q(is_coach=True)).exists()
            or Coach.objects.filter(user_id__in=ids).exists()
        ):
            self.conflicts.append('員工、教練或管理員帳號不可從會員名單合併。')
        if ChatBookingSession.objects.filter(user=source, expires_at__gt=timezone.now()).exclude(
            status__in=('completed', 'cancelled', 'expired'),
        ).exists():
            self.conflicts.append('來源帳號仍有進行中的客服訂課對話，請先結束該流程。')

        names = self.school_profile()
        self.orders_and_learners()
        self.loyalty()
        self.details['users'] = [(user.pk, user.email, user.username, user.is_active) for user in (source, target)]
        return {
            'accounts': [{'id': user.pk, 'email': user.email, 'name': names.get(user.pk) or user.username}
                         for user in (source, target)],
            'orders': [row for row in self.orders if not row['is_deleted']],
            'counts': {key: len(rows) for key, rows in self.moves.items()},
            'conflicts': self.conflicts,
            'retired_referral_code': self.retired_referral_code,
        }

    def digest(self):
        data = [self.tenant.pk, self.orders, self.moves, self.details]
        payload = json.dumps(data, sort_keys=True, cls=DjangoJSONEncoder)
        return hashlib.sha256(payload.encode()).hexdigest()

    def apply(self, actor):
        for qs, changes in self.changes:
            qs.update(**changes)
        seat_ids = set(self.moves.get('participant_accounts', ())) | set(self.moves.get('participant_guardians', ()))
        seats_with_display_names = MemberDetail.all_objects.filter(pk__in=seat_ids, evaluation_display_name__isnull=False)
        for seat in seats_with_display_names.only('evaluation_display_name'):
            set_evaluation_display_name(seat, None, actor=actor)
        User.objects.filter(pk=self.source.pk).update(is_active=False)
        return LogEntry.objects.create(
            user=actor, content_type=ContentType.objects.get_for_model(User), object_id=str(self.source.pk),
            object_repr=f'會員帳號 #{self.source.pk}', action_flag=CHANGE,
            change_message=json.dumps({
                'action': 'member_merge', 'tenant_id': self.tenant.pk,
                'source_id': self.source.pk, 'target_id': self.target.pk, 'moved': self.moves,
                'retired_source_referral_code': self.retired_referral_code,
            }),
        )


def _plan(tenant, ids, *, lock=False):
    users = User.objects.filter(pk__in=ids).order_by('pk')
    if lock:
        users = users.select_for_update()
    users = {user.pk: user for user in users}
    if len(users) != 2:
        raise PermissionDenied('兩個帳號都須屬於目前學校。')
    _check_school(tenant.pk, ids)
    plan = MergePlan(tenant, users[ids[0]], users[ids[1]], lock)
    return plan, plan.build()


@api_view(['POST'])
@authentication_classes([SessionAuthentication])
@permission_classes([IsTenantManager])
def member_merge(request, client_code, *, confirm=False):
    tenant = request.tenant
    if (not _is_headquarters(request) or request.selected_campus_id is not None
            or not user_has_admin_permission(request.user, 'member_merge', tenant)):
        raise PermissionDenied('須有合併帳號權限，並切換到全校區。')
    form = MergeInput(data=request.data)
    form.is_valid(raise_exception=True)
    values = form.validated_data
    ids = (values['source_id'], values['target_id'])
    if ids[0] == ids[1]:
        return Response({'msg': '來源帳號與保留帳號必須不同。'}, status=400)
    if request.user.pk in ids:
        raise PermissionDenied('不能合併正在操作的管理員帳號。')

    if not confirm:
        plan, result = _plan(tenant, ids)
        result['preview_token'] = None if plan.conflicts else signing.dumps(
            [request.user.pk, plan.digest()], salt=PREVIEW_SALT,
        )
        return Response({'data': result})

    try:
        signed = signing.loads(values.get('preview_token', ''), salt=PREVIEW_SALT, max_age=PREVIEW_MAX_AGE)
    except signing.BadSignature:
        return Response({'msg': '預覽已失效，請重新預覽。'}, status=409)
    try:
        with transaction.atomic():
            # Checkout, order import and archive acquire the same tenant lock.
            Client.objects.select_for_update().get(pk=tenant.pk)
            plan, result = _plan(tenant, ids, lock=True)
            if plan.conflicts or signed != [request.user.pk, plan.digest()]:
                return Response({'msg': '資料已變更或有衝突，請重新預覽。', 'data': result}, status=409)
            audit = plan.apply(request.user)
    except OperationalError as exc:
        if not exc.args or exc.args[0] not in (1205, 1213):
            raise
        return Response({'msg': '帳號資料正在處理中，請重新預覽。'}, status=409)
    return Response({'data': {'audit_id': audit.pk, 'target_id': ids[1]}})
