"""訂單列表「批次改回自動排課」。

對每張勾選的訂單，把「人工排定（非客人指定）」的堂次清掉教練後，跑一次與「儲存並 AI 排課」相同的排課。
每張訂單各自一個 transaction；排不出來、找不到教練或發生錯誤時整張訂單回復原教練與狀態，
絕不留下沒有教練的堂次。不寄通知、不自動重試。
"""
import logging
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from Client.models import Client
from booking.models import Booking, Reservation

from .order_console_schedule import run_console_schedule
from .order_scheduling import imported_payments, photography_reservations

logger = logging.getLogger(__name__)

MAX_ORDERS = 50
TARGET_STATUS = 'manually_assigned'
REVISION_REASON = '批次改回自動排課'

SKIP_MESSAGES = {
    'not_found': '找不到這張訂單（可能已刪除，或不屬於本公司）',
    'no_manual_lessons': '這張訂單沒有「人工排定（非客人指定）」的堂次',
    'customer_designated': '客人指定教練，不處理；如需改為不指定請走訂單異動流程',
    'locked': '已鎖定自動重排，不處理',
    'started': '課程已開始或已上過，不處理',
    'shared_class': '跨訂單團體班需整班調整，不處理',
    'photography': '攝影課由行政安排，不處理',
    'resort_auto_off': '雪場未開啟自動排課，不處理',
    'import_unpaid': '匯入訂單尚未付款，不處理',
    'not_eligible': '目前不符合自動排課資格（請核對日期與雪場設定），已保留原教練',
}
KEPT_MESSAGES = {
    'no_coach': '找不到可用教練，已保留原教練',
    'error': '排課發生錯誤，已保留原教練；可稍後再試一次',
}


def _coach(reservation):
    coach = reservation.preferred_coach
    return {'id': coach.pk, 'name': coach.name} if coach else None


def _started_reservation_ids(group):
    now = timezone.localtime(timezone=ZoneInfo('Asia/Taipei'))
    return set(Booking.objects.live().filter(reservation__group=group).filter(
        Q(date__lt=now.date()) | Q(date=now.date(), start_time__lte=now.time()),
    ).values_list('reservation_id', flat=True))


def _skip_reason(reservation, *, started_ids, photo_ids, import_state):
    if reservation.is_preferred_coach:
        return 'customer_designated'
    if reservation.scheduling_locked:
        return 'locked'
    if reservation.shared_course_class_id:
        return 'shared_class'
    if reservation.pk in photo_ids:
        return 'photography'
    if reservation.pk in started_ids:
        return 'started'
    if import_state is not None:
        # 匯入訂單沿用 console_schedule_choices 的資格：雪場開自動排課、匯入付款已付。
        if not reservation.resort or not reservation.resort.auto_scheduling_enabled:
            return 'resort_auto_off'
        if import_state != 'paid':
            return 'import_unpaid'
    return None


def _row(reservation, outcome, code, message, previous):
    return {
        'reservation_id': reservation.pk, 'outcome': outcome, 'reason_code': code, 'message': message,
        'previous_coach': previous, 'coach': _coach(reservation),
    }


def _reschedule_order(group, user, tenant_id):
    """在呼叫端的 transaction 內處理一張訂單，回傳結果；失敗時本函式內的變更已回復。"""
    targets = list(
        group.reservations.live().filter(status=TARGET_STATUS, preferred_coach__isnull=False)
        .select_related('preferred_coach', 'resort').order_by('pk')
    )
    result = {'order_id': group.pk, 'order_number': group.order_number}
    if not targets:
        return {**result, 'outcome': 'skipped', 'reason_code': 'no_manual_lessons',
                'message': SKIP_MESSAGES['no_manual_lessons'], 'reservations': []}

    started_ids = _started_reservation_ids(group)
    photo_ids = set(photography_reservations(group).values_list('pk', flat=True))
    imports = imported_payments(group)
    import_state = None
    if imports.exists():
        import_state = 'paid' if imports.filter(status='paid').exists() else 'unpaid'

    rows, chosen, previous = [], [], {}
    for reservation in targets:
        previous[reservation.pk] = _coach(reservation)
        code = _skip_reason(reservation, started_ids=started_ids, photo_ids=photo_ids, import_state=import_state)
        if code:
            rows.append(_row(reservation, 'skipped', code, SKIP_MESSAGES[code], previous[reservation.pk]))
        else:
            chosen.append(reservation)
    if not chosen:
        codes = {row['reason_code'] for row in rows}
        code = codes.pop() if len(codes) == 1 else 'not_eligible'
        message = SKIP_MESSAGES[code] if code != 'not_eligible' else '所有人工排定堂次都不符合處理條件，請看各堂原因'
        return {**result, 'outcome': 'skipped', 'reason_code': code, 'message': message, 'reservations': rows}

    changes = [{'reservation': reservation, 'new_coach_id': None} for reservation in chosen]
    outcome = run_console_schedule(
        group, changes, tenant_id=tenant_id, user=user, reason=REVISION_REASON, require_assigned=True,
    )
    if outcome.outcome == 'scheduled':
        fresh = Reservation.objects.live().select_related('preferred_coach').in_bulk([r.pk for r in chosen])
        for reservation in chosen:
            rows.append(_row(fresh[reservation.pk], 'rescheduled', None, '已重新排課', previous[reservation.pk]))
        rows.sort(key=lambda row: row['reservation_id'])
        return {**result, 'outcome': 'rescheduled', 'reason_code': None,
                'message': f'已重新排課 {len(chosen)} 組堂次', 'reservations': rows}

    if outcome.outcome == 'not_eligible':
        outcome_name, code, message = 'skipped', 'not_eligible', SKIP_MESSAGES['not_eligible']
    else:
        outcome_name, code, message = 'kept', 'no_coach', KEPT_MESSAGES['no_coach']
        detail = (outcome.failure or {}).get('msg')
        if detail:
            message = f'{message}（{detail}）'
    fresh = Reservation.objects.live().select_related('preferred_coach').in_bulk([r.pk for r in chosen])
    for reservation in chosen:
        rows.append(_row(fresh[reservation.pk], outcome_name, code, message, previous[reservation.pk]))
    rows.sort(key=lambda row: row['reservation_id'])
    return {**result, 'outcome': outcome_name, 'reason_code': code, 'message': message, 'reservations': rows}


def bulk_reschedule_orders(order_ids, *, tenant, user, scope):
    """scope：呼叫端已依租戶、校區與軟刪除限縮的訂單 queryset。"""
    results = []
    for order_id in order_ids:
        try:
            with transaction.atomic():
                # Same lock order as single-order editing: tenant, then order.
                Client.objects.select_for_update().get(pk=tenant.pk)
                group = scope.select_for_update().filter(pk=order_id).first()
                if group is None:
                    results.append({'order_id': order_id, 'order_number': None, 'outcome': 'skipped',
                                    'reason_code': 'not_found', 'message': SKIP_MESSAGES['not_found'],
                                    'reservations': []})
                    continue
                results.append(_reschedule_order(group, user, tenant.pk))
        except Exception as exc:  # 單張失敗不影響其他張；本張已整筆回復。
            logger.warning('Bulk reschedule failed for order %s (%s)', order_id, type(exc).__name__)
            results.append({'order_id': order_id, 'order_number': None, 'outcome': 'kept', 'reason_code': 'error',
                            'message': KEPT_MESSAGES['error'], 'reservations': []})
    summary = {key: sum(1 for row in results if row['outcome'] == key) for key in ('rescheduled', 'kept', 'skipped')}
    return {'summary': summary, 'results': results}


def manual_non_designated_orders():
    """訂單列表篩選「人工排定（非客人指定）」：至少有一組這樣的有效堂次。"""
    return Exists(Reservation.objects.live().filter(
        group_id=OuterRef('pk'), status=TARGET_STATUS, preferred_coach__isnull=False, is_preferred_coach=False,
    ))
