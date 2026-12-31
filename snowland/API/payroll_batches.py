import logging

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from rest_framework import serializers

from Client.models import Client
from Coach.models import Coach, PayrollStatement


logger = logging.getLogger(__name__)
LOCKED_REASON = '已送交確認、已確認或已發放的薪資單不能重新計算'
INACCESSIBLE_REASON = '找不到這個校區可結算的紀錄'


class PayrollBatchInput(serializers.Serializer):
    mode = serializers.ChoiceField(choices=('coaches', 'campus', 'drafts'))
    campus = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    coach_ids = serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=2**63 - 1), required=False, allow_empty=False)
    statement_ids = serializers.ListField(child=serializers.IntegerField(min_value=1, max_value=2**63 - 1), required=False, allow_empty=False)
    period_start = serializers.DateField(required=False)
    period_end = serializers.DateField(required=False)

    def validate(self, attrs):
        mode = attrs['mode']
        expected = {
            'coaches': {'coach_ids', 'period_start', 'period_end'},
            'campus': {'period_start', 'period_end'},
            'drafts': {'statement_ids'},
        }[mode]
        if set(self.initial_data) != {'mode', 'campus', *expected}:
            raise serializers.ValidationError('批次選取與結算期間不符合操作方式')
        if mode != 'drafts' and attrs['period_end'] < attrs['period_start']:
            raise serializers.ValidationError('結束日不能早於開始日')
        for key in ('coach_ids', 'statement_ids'):
            if key in attrs:
                attrs[key] = list(dict.fromkeys(attrs[key]))
        return attrs


def payroll_coaches_for_period(campus, period_start, period_end):
    from Coach.payroll import eligible_referral_coaches, referral_orders

    referrals = referral_orders().filter(
        client_id=campus.client_id, campus=campus, referral_user_id=OuterRef('user_id'),
        referral_pending=False, referral_completion_date__range=(period_start, period_end),
    )
    referrers = eligible_referral_coaches(campus.client_id).filter(Exists(referrals))
    return Coach.objects.filter(client_id=campus.client_id).filter(
        Q(campuses=campus) | Q(pk__in=referrers.values('pk')),
    ).distinct()


def _batch_targets(campus, selection):
    if selection['mode'] == 'drafts':
        statements = PayrollStatement.objects.live().filter(
            campus=campus, coach__client_id=campus.client_id, pk__in=selection['statement_ids'],
        ).values_list('pk', 'coach_id')
        coach_by_statement = dict(statements)
        return [(coach_by_statement.get(pk), pk) for pk in selection['statement_ids']]

    ids = selection.get('coach_ids')
    if ids is None:
        coaches = payroll_coaches_for_period(campus, selection['period_start'], selection['period_end'])
        ids = coaches.order_by('pk').values_list('pk', flat=True)
    return [(pk, None) for pk in ids]


def _batch_result(campus, selection, coach_id, statement_id):
    from Coach.payroll import calculate_payroll_statement

    draft_selection = selection['mode'] == 'drafts'
    result = {'statement_id': statement_id} if draft_selection else {'coach_id': coach_id}
    try:
        with transaction.atomic():
            # Match the lock order in the single-person calculator and publishing operations.
            Client.objects.select_for_update().get(pk=campus.client_id)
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

            coach_allowed = payroll_coaches_for_period(campus, period_start, period_end).filter(pk=coach.pk).exists()
            if not coach_allowed and not draft_selection:
                return {**result, 'status': 'not_accessible', 'reason': INACCESSIBLE_REASON}, None

            result.update(
                coach_id=coach.pk, coach_name=coach.name, period_start=period_start, period_end=period_end,
                statement_id=statement.pk if statement else None,
            )
            if statement and not statement.is_deleted and statement.status != 'draft':
                return {**result, 'status': 'skipped_locked', 'statement_status': statement.status, 'reason': LOCKED_REASON}, None
            if not coach_allowed:
                return {**result, 'status': 'not_accessible', 'reason': INACCESSIBLE_REASON}, None

            saved = calculate_payroll_statement(
                coach=coach, campus=campus, period_start=period_start, period_end=period_end,
            )
            return {**result, 'status': 'calculated', 'statement_id': saved.pk}, saved.pk
    except ValueError as exc:
        reason = str(exc)
        # The existing calculator reports validation with ValueError; keep rate policy there.
        missing = '尚未設定薪資規則' in reason or '介紹費比例尚未正確設定' in reason
        status = 'missing_rule' if missing else 'failed'
        return {**result, 'status': status, 'reason': reason}, None
    except Exception:
        logger.exception('Payroll batch item failed (campus=%s, coach=%s, statement=%s)', campus.pk, coach_id, statement_id)
        return {**result, 'status': 'failed', 'reason': '計算失敗，請核對此筆後再試'}, None


def calculate_payroll_batch(campus, selection):
    results, saved_ids = [], []
    for coach_id, statement_id in _batch_targets(campus, selection):
        result, saved_id = _batch_result(campus, selection, coach_id, statement_id)
        results.append(result)
        if saved_id is not None:
            saved_ids.append(saved_id)
    return results, saved_ids
