import logging

from django.core import signing
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from rest_framework import serializers

from Client.models import Client
from Coach.models import Coach, PayrollLine, PayrollStatement
from booking.models import Booking, Payment
from booking.operations import COURSE_COMPLETION_STATUSES
from booking.order_archive import ArchiveError, payroll_draft_restore_batches, restore_archive
from booking.order_testing import exclude_test_orders


logger = logging.getLogger(__name__)
INACCESSIBLE_REASON = '找不到這個校區可結算的紀錄'
NO_WORK_REASON = '本期沒有可結算項目'
RESTORE_CONFIRMATION_REASON = '封存草稿或結算條件已變更，請重新確認還原名單'
UNSAFE_ARCHIVE_REASON = '此薪資單不是完整的單張草稿封存，請由平台管理者核對'
OVERLAPPING_ARCHIVE_REASON = '薪資單的教練、校區及日期與有效期間重疊，無法還原'
CALCULATION_FAILED_REASON = '計算失敗，請核對此筆後再試'
RESTORE_SIGNER = signing.Signer(salt='payroll-draft-restore')
LOCKED_STATUSES = {
    'review': '已送出，待教練確認，不能重新計算',
    'confirmed': '已確認，不能重新計算',
    'paid': '已發放，不能重新計算',
}


class PayrollRestoreConfirmationRequired(Exception):
    pass


class PayrollRestoreConfirmation(serializers.Serializer):
    coach_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    token = serializers.CharField(max_length=512)

    def to_internal_value(self, data):
        if not isinstance(data, dict) or data.keys() != {'coach_id', 'token'}:
            raise serializers.ValidationError('還原確認須對應一位教練及一個封存批次')
        return super().to_internal_value(data)


class PayrollBatchInput(serializers.Serializer):
    mode = serializers.ChoiceField(choices=('coaches', 'campus', 'drafts'))
    campus = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    coach_ids = serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=2**63 - 1), required=False, allow_empty=False)
    statement_ids = serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=2**63 - 1), required=False, allow_empty=False)
    period_start = serializers.DateField(required=False)
    period_end = serializers.DateField(required=False)
    restore_confirmations = PayrollRestoreConfirmation(many=True, required=False, allow_empty=False)

    def validate(self, attrs):
        mode = attrs['mode']
        expected = {
            'coaches': {'coach_ids', 'period_start', 'period_end'},
            'campus': {'period_start', 'period_end'},
            'drafts': {'statement_ids'},
        }[mode]
        allowed = {'mode', 'campus', *expected}
        if mode != 'drafts' and 'restore_confirmations' in attrs:
            allowed.add('restore_confirmations')
        if set(self.initial_data) != allowed or not expected.issubset(attrs):
            raise serializers.ValidationError('批次選取與結算期間不符合操作方式')
        confirmations = attrs.get('restore_confirmations', [])
        confirmed = {item['coach_id']: item['token'] for item in confirmations}
        if len(confirmed) != len(confirmations) or (
            mode == 'coaches' and confirmed.keys() - set(attrs['coach_ids'])
        ):
            raise serializers.ValidationError('還原確認須與本批選取教練一致')
        if confirmed:
            attrs['restore_confirmations'] = confirmed
        if mode != 'drafts' and attrs['period_end'] < attrs['period_start']:
            raise serializers.ValidationError('結束日不能早於開始日')
        for key in ('coach_ids', 'statement_ids'):
            if key in attrs:
                attrs[key] = list(dict.fromkeys(attrs[key]))
        return attrs


def _period_lessons(campus, start, end):
    return exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
        reservation__group__campus=campus, reservation__group__client_id=campus.client_id,
        date__range=(start, end),
    )


def _available_referrals(campus, start, end):
    from Coach.payroll import referral_orders

    published = PayrollLine.all_objects.filter(
        is_deleted=False, line_type='referral', statement__is_deleted=False,
        statement__campus=campus, statement__coach__client_id=campus.client_id,
        booking__reservation__group_id=OuterRef('pk'),
    ).exclude(statement__status='draft')
    return referral_orders().filter(
        ~Exists(published), client_id=campus.client_id, campus=campus,
        referral_pending=False, referral_import_review=False, referral_completion_date__range=(start, end),
    )


def _has_referral_items(coach, orders):
    from Coach.payroll import referral_breakdown

    if not coach.user_id or not coach.user.is_active:
        return False
    for order in orders.filter(referral_user_id=coach.user_id).distinct():
        try:
            if any(percent > 0 for _, _, percent, _ in referral_breakdown(order, coach)):
                return True
        except ValueError:
            # Include the coach so the calculator can report which rule needs attention.
            return True
    return False


def _archived_payroll_drafts(campus, start, end):
    archived = list(PayrollStatement.all_objects.filter(
        campus=campus, coach__client_id=campus.client_id, is_deleted=True,
        period_start=start, period_end=end,
    ).select_related('coach').order_by('coach_id'))
    conflicts = set(PayrollStatement.objects.live().filter(
        campus=campus, coach_id__in=[row.coach_id for row in archived],
        period_start__lte=end, period_end__gte=start,
    ).values_list('coach_id', flat=True))
    batches = payroll_draft_restore_batches(campus.client_id, (row for row in archived if row.coach_id not in conflicts))
    return archived, batches


def payroll_candidates(campus, start, end, *, archived_coach_ids=()):
    lessons = _period_lessons(campus, start, end).filter(
        reservation__status='completed', reservation__preferred_coach_id=OuterRef('pk'),
    )
    drafts = PayrollStatement.objects.live().filter(
        campus=campus, coach_id=OuterRef('pk'), period_start=start, period_end=end, status='draft',
    )
    orders = _available_referrals(campus, start, end)
    referrers = orders.filter(referral_user_id=OuterRef('user_id'))
    coaches = Coach.objects.filter(client_id=campus.client_id).select_related('user').annotate(
        has_lessons=Exists(lessons), has_draft=Exists(drafts),
        has_referrals=Exists(referrers),
    ).filter(Q(has_lessons=True) | Q(has_draft=True) | Q(has_referrals=True) | Q(pk__in=archived_coach_ids)).order_by('pk')
    return [coach for coach in coaches
            if coach.pk in archived_coach_ids or coach.has_lessons or coach.has_draft or _has_referral_items(coach, orders)]


def _unfinished_lessons(lessons):
    paid = Payment.objects.live().filter(reservation_group_id=OuterRef('reservation__group_id'), status='paid')
    return lessons.filter(
        Exists(paid), is_scheduled=True, reservation__status__in=COURSE_COMPLETION_STATUSES,
    ).exclude(reservation__shared_course_class__status='cancelled')


def _lesson_key(shared, booking_id):
    return ('class', shared) if shared else ('lesson', booking_id)


def _count_unfinished(lessons):
    rows = _unfinished_lessons(lessons).values_list('reservation__shared_course_class_id', 'pk')
    return len({_lesson_key(shared, pk) for shared, pk in rows})


def _restore_scope(statement, batch, actor):
    return [actor.pk, batch.client_id, statement.campus_id, statement.coach_id,
            statement.period_start.isoformat(), statement.period_end.isoformat(),
            statement.pk, str(batch.pk), batch.plan_digest]


def _confirmed_restore(token, statement, batch, actor):
    if not token:
        return False
    try:
        return RESTORE_SIGNER.unsign_object(token) == _restore_scope(statement, batch, actor)
    except signing.BadSignature:
        return False


def _overlapping_archived_draft_coaches(campus, start, end):
    rows = PayrollStatement.all_objects.filter(
        campus=campus, coach__client_id=campus.client_id, is_deleted=True, status='draft',
        period_start__lte=end, period_end__gte=start,
        published_at__isnull=True, confirmed_at__isnull=True, signed_at__isnull=True,
    ).exclude(period_start=start, period_end=end)
    return sorted(set(rows.values_list('coach_id', flat=True)))


def payroll_preview(campus, start, end, *, actor):
    archived, batches = _archived_payroll_drafts(campus, start, end)
    eligible = {row.coach_id for row in archived if row.pk in batches}
    candidates = payroll_candidates(campus, start, end, archived_coach_ids=eligible)
    locked = list(PayrollStatement.objects.live().filter(
        campus=campus, coach__client_id=campus.client_id, period_start=start, period_end=end,
    ).exclude(status='draft').order_by('coach_id').values_list('coach_id', 'status'))
    locked_ids = [coach_id for coach_id, _ in locked]
    blocked = {row.coach_id for row in archived} - eligible
    included = {coach.pk for coach in candidates} | set(locked_ids) | blocked
    rows = _unfinished_lessons(_period_lessons(campus, start, end)).filter(
        reservation__preferred_coach__client_id=campus.client_id,
    ).exclude(reservation__preferred_coach_id__in=included).order_by(
        'reservation__preferred_coach__name', 'reservation__preferred_coach_id',
    ).values_list(
        'reservation__preferred_coach_id', 'reservation__preferred_coach__name',
        'reservation__shared_course_class_id', 'pk',
    )

    outstanding = {}
    for coach_id, name, shared, pk in rows:
        outstanding.setdefault((coach_id, name), set()).add(_lesson_key(shared, pk))

    return {
        'list': [{'id': coach.pk, 'name': coach.name} for coach in candidates],
        'locked_coach_ids': locked_ids,
        'paid_coach_ids': [coach_id for coach_id, status in locked if status == 'paid'],
        'restore_candidates': [
            {'coach_id': row.coach_id, 'name': row.coach.name,
             'token': RESTORE_SIGNER.sign_object(_restore_scope(row, batches[row.pk], actor))}
            for row in archived if row.pk in batches
        ],
        'blocked_archive_coach_ids': sorted(blocked),
        'overlapping_archived_draft_coach_ids': _overlapping_archived_draft_coaches(campus, start, end),
        'unfinished': [{'id': coach_id, 'name': name, 'count': len(lessons)}
                       for (coach_id, name), lessons in outstanding.items()],
    }


def _batch_targets(campus, selection):
    if selection['mode'] == 'drafts':
        statements = PayrollStatement.objects.live().filter(
            campus=campus, coach__client_id=campus.client_id, pk__in=selection['statement_ids'],
        ).values_list('pk', 'coach_id')
        coach_by_statement = dict(statements)
        return [(coach_by_statement.get(pk), pk) for pk in selection['statement_ids']]

    ids = selection.get('coach_ids')
    if ids is None:
        start, end = selection['period_start'], selection['period_end']
        archived, batches = _archived_payroll_drafts(campus, start, end)
        eligible = {row.coach_id for row in archived if row.pk in batches}
        candidates = payroll_candidates(campus, start, end, archived_coach_ids=eligible)
        ids = dict.fromkeys([*(coach.pk for coach in candidates), *selection.get('restore_confirmations', {})])
    return [(pk, None) for pk in ids]


def calculate_payroll_item(campus, selection, coach_id, statement_id=None, *, actor, allow_empty_draft=False):
    from Coach.payroll import calculate_payroll_statement

    draft_selection = selection['mode'] == 'drafts'
    result = {'statement_id': statement_id} if draft_selection else {'coach_id': coach_id}
    confirmation = selection.get('restore_confirmations', {}).get(coach_id)
    restore_batch = None
    try:
        with transaction.atomic():
            # Match the lock order in the single-person calculator and publishing operations.
            tenant = Client.objects.select_for_update().get(pk=campus.client_id)
            coach = Coach.objects.select_for_update().filter(client_id=campus.client_id, pk=coach_id).first()
            if coach is None:
                return {**result, 'status': 'not_accessible', 'reason': INACCESSIBLE_REASON}, None

            statements = PayrollStatement.all_objects.select_for_update().filter(campus=campus, coach=coach)
            if draft_selection:
                statement = statements.filter(pk=statement_id, is_deleted=False).first()
                if statement is None:
                    return {**result, 'status': 'not_accessible', 'reason': INACCESSIBLE_REASON}, None
                period_start, period_end = statement.period_start, statement.period_end
            else:
                period_start, period_end = selection['period_start'], selection['period_end']
                statement = statements.filter(period_start=period_start, period_end=period_end).first()

            existing = statement and not statement.is_deleted
            lessons = _period_lessons(campus, period_start, period_end).filter(reservation__preferred_coach=coach)
            if statement is None:
                has_work = lessons.filter(reservation__status='completed').exists() or _has_referral_items(
                    coach, _available_referrals(campus, period_start, period_end),
                )
                if not has_work and not coach.campuses.filter(pk=campus.pk).exists():
                    return {**result, 'status': 'not_accessible', 'reason': INACCESSIBLE_REASON}, None

            result.update(
                coach_id=coach.pk, coach_name=coach.name, period_start=period_start, period_end=period_end,
                statement_id=statement.pk if existing else None, unfinished_lesson_count=_count_unfinished(lessons),
            )
            if existing and statement.status != 'draft':
                return {**result, 'status': 'skipped_locked', 'statement_status': statement.status,
                        'reason': LOCKED_STATUSES.get(statement.status, '薪資已鎖定，不能重新計算')}, None
            if statement is not None and statement.is_deleted:
                restore_batch = payroll_draft_restore_batches(tenant.pk, (statement,), lock=True).get(statement.pk)
                if restore_batch is None:
                    return {**result, 'status': 'archive_blocked', 'reason': UNSAFE_ARCHIVE_REASON}, None
                if statements.live().filter(period_start__lte=period_end, period_end__gte=period_start).exists():
                    return {**result, 'status': 'archive_blocked', 'reason': OVERLAPPING_ARCHIVE_REASON}, None
            if (restore_batch is not None and (allow_empty_draft or not _confirmed_restore(
                confirmation, statement, restore_batch, actor,
            ))) or (restore_batch is None and confirmation is not None):
                return {**result, 'status': 'restore_confirmation_required', 'reason': RESTORE_CONFIRMATION_REASON}, None
            if statement is None and not has_work and not allow_empty_draft:
                return {**result, 'status': 'no_work', 'reason': NO_WORK_REASON}, None
            if allow_empty_draft:
                if existing:
                    return {**result, 'status': 'calculated'}, statement.pk
                if has_work:
                    return {**result, 'status': 'failed', 'reason': '本期已有可結算項目，請重新確認'}, None

            if restore_batch is not None:
                restore_archive(tenant, restore_batch, actor, payroll_draft=statement)
                # The existing calculator replaces live derived lines. Remove restored derived
                # lines whose lesson has since been archived, so they cannot reappear later.
                PayrollLine.all_objects.filter(
                    pk__in=restore_batch.targets[PayrollLine._meta.label], is_deleted=False,
                ).exclude(PayrollLine.live_filter()).exclude(line_type='adjustment').delete()
            saved = calculate_payroll_statement(
                coach=coach, campus=campus, period_start=period_start, period_end=period_end,
            )
            if restore_batch is not None:
                result['restored'] = True
            return {**result, 'status': 'calculated', 'statement_id': saved.pk}, saved.pk
    except ArchiveError:
        logger.exception('Payroll draft archive changed during restore (campus=%s, coach=%s)', campus.pk, coach_id)
        return {**result, 'status': 'archive_blocked', 'reason': UNSAFE_ARCHIVE_REASON}, None
    except ValueError as exc:
        reason = str(exc)
        missing = '尚未設定薪資規則' in reason or '介紹費比例尚未正確設定' in reason
        status = 'missing_rule' if missing else 'failed'
        if restore_batch is not None:
            # Map known business errors to text free of coach or order identifiers.
            if reason == '既有手動扣款超過重新計算後的薪資，請先核對':
                pass
            elif '課程尚未設定薪資規則（' in reason:
                reason = '缺少課程薪資規則，請先設定時薪再結算'
            elif '介紹費比例尚未正確設定（' in reason:
                reason = '介紹費比例尚未正確設定，請先核對薪資規則'
            elif reason == '介紹人須為同租戶且帳號有效的教練，請由財務核對':
                reason = '請由財務核對介紹人是否為同一學校且帳號有效的教練'
            elif reason.startswith('匯入訂單 ') and reason.endswith(' 的課程費與加購或指定費須由財務核對'):
                reason = '請由財務核對匯入訂單的課程費、加購及指定費'
            elif reason.endswith('的同一工作類型及適用課程有多筆啟用薪資規則，請先停用不適用的規則再結算'):
                reason = '同一工作類型及適用課程有多筆啟用薪資規則，請先停用不適用的規則'
            elif reason.endswith('的薪資規則有不合法的介紹費百分比或裝備協助時數，請先編輯原規則再結算'):
                reason = '薪資規則的介紹費百分比或裝備協助時數不合法，請先編輯原規則'
            else:
                reason = CALCULATION_FAILED_REASON
        return {**result, 'status': status, 'reason': reason}, None
    except Exception:
        logger.exception('Payroll batch item failed (campus=%s, coach=%s, statement=%s)', campus.pk, coach_id, statement_id)
        return {**result, 'status': 'failed', 'reason': CALCULATION_FAILED_REASON}, None


def calculate_payroll_batch(campus, selection, *, actor):
    targets = _batch_targets(campus, selection)
    if len(targets) > 1 and selection['mode'] != 'drafts':
        selected = {coach_id for coach_id, _ in targets}
        archived, batches = _archived_payroll_drafts(campus, selection['period_start'], selection['period_end'])
        required = {row.coach_id: row for row in archived if row.coach_id in selected and row.pk in batches}
        confirmed = selection.get('restore_confirmations', {})
        if required.keys() != confirmed.keys() or any(
            not _confirmed_restore(confirmed[pk], row, batches[row.pk], actor) for pk, row in required.items()
        ):
            raise PayrollRestoreConfirmationRequired(RESTORE_CONFIRMATION_REASON)

    results, saved_ids = [], []
    for coach_id, statement_id in targets:
        result, saved_id = calculate_payroll_item(campus, selection, coach_id, statement_id, actor=actor)
        results.append(result)
        if saved_id is not None:
            saved_ids.append(saved_id)
    return results, saved_ids
