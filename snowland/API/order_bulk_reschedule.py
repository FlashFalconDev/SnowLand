"""訂單列表「批次改回自動排課」。

處理三種堂次，跑一次與「儲存並 AI 排課」相同的排課：
1. 人工排定（非客人指定）且有教練：清掉教練再重排（release）。匯入時建立的人工排定預設保留，
   勾選「一併放掉匯入時建立的人工排定」才放掉；客人指定的堂次永遠不放。
   「依目前篩選全選」模式下更嚴格：後台手動安排（建單紀錄沒有 import_batch_id）的人工排定一律不放，
   只放帶 import_batch_id 且員工有勾選的；單筆／手動勾選訂單維持原行為。
2. 不指定、沒有教練，狀態是需人工排課／排定失敗（或尚未排定）：直接重排（schedule）。
每張訂單各自一個 transaction；排不出來、找不到教練或發生錯誤時整張訂單回復原教練與狀態，
絕不留下沒有教練的堂次。不寄通知、不自動重試；每一批都由員工先預覽、再手動確認執行。
"""
import logging
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from Client.models import Client
from booking.models import Booking, OrderRevision, Reservation

from .order_console_schedule import run_console_schedule
from .order_scheduling import console_schedule_choices, imported_payments, photography_reservations

logger = logging.getLogger(__name__)

MAX_ORDERS = 50
TARGET_STATUS = 'manually_assigned'
NO_COACH_STATUSES = ('created', 'manual_assignment_needed', 'auto_assignment_failed')
REVISION_REASON = '批次改回自動排課'

SKIP_MESSAGES = {
    'not_found': '找不到這張訂單（可能已刪除，或不屬於本公司）',
    'no_manual_lessons': '這張訂單沒有可改回自動排課的堂次（人工排定、需人工排課或排定失敗的不指定課）',
    'import_manual_kept': '匯入時建立的人工排定，未勾選「一併放掉匯入時建立的人工排定」，已保留原教練',
    'manual_kept': '後台手動安排的人工排定，依篩選全選時一律不放掉，已保留原教練；如需改回自動排課請單筆處理',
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


def is_import_created(group):
    """建單紀錄（第一版修改紀錄）有 import_batch_id，代表這張單是訂單匯入建立的。"""
    return group.revisions.live().filter(change_type='create', snapshot__has_key='import_batch_id').exists()


def import_created_ids(group_ids):
    """一次查出這些訂單裡哪些是匯入建立的（預覽整批用，避免逐單查詢）。"""
    return set(OrderRevision.objects.live().filter(
        group_id__in=list(group_ids), change_type='create', snapshot__has_key='import_batch_id',
    ).values_list('group_id', flat=True))


def _skip_reason(reservation, *, started_ids, photo_ids, import_state, import_created, release_import_manual,
                 filters_mode=False):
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
    if reservation.preferred_coach_id:
        if filters_mode:
            # 依篩選全選：只有「匯入建立、且員工勾了選項」的人工排定才放掉；後台手動安排的一律不放。
            if not import_created:
                return 'manual_kept'
            if not release_import_manual:
                return 'import_manual_kept'
        elif import_created and not release_import_manual:
            return 'import_manual_kept'
    return None


def _row(reservation, outcome, code, message, previous):
    return {
        'reservation_id': reservation.pk, 'outcome': outcome, 'reason_code': code, 'message': message,
        'previous_coach': previous, 'coach': _coach(reservation),
    }


def _plan_order(group, *, release_import_manual, filters_mode=False, import_created=None):
    """只讀：這張訂單哪些堂次會放掉重排（release）、哪些會直接排課（schedule）、哪些跳過與原因。

    回傳 (plans, import_state)。plans 的每一筆是 {'reservation', 'kind', 'code'}；code 不是 None 就是跳過。
    """
    reservations = list(
        group.reservations.live().filter(
            Q(status=TARGET_STATUS, preferred_coach__isnull=False)
            | Q(status__in=NO_COACH_STATUSES, preferred_coach__isnull=True),
        ).select_related('preferred_coach', 'resort').prefetch_related('bookings').order_by('pk')
    )
    started_ids = _started_reservation_ids(group)
    photo_ids = set(photography_reservations(group).values_list('pk', flat=True))
    imports = imported_payments(group)
    import_state = None
    if imports.exists():
        import_state = 'paid' if imports.filter(status='paid').exists() else 'unpaid'
    if import_created is None:
        import_created = is_import_created(group)
    eligible_ids = set(console_schedule_choices(group).values_list('pk', flat=True))
    plans = []
    for reservation in reservations:
        kind = 'release' if reservation.preferred_coach_id else 'schedule'
        code = _skip_reason(
            reservation, started_ids=started_ids, photo_ids=photo_ids, import_state=import_state,
            import_created=import_created, release_import_manual=release_import_manual,
            filters_mode=filters_mode,
        )
        if code is None and kind == 'schedule' and reservation.pk not in eligible_ids:
            code = 'not_eligible'
        plans.append({'reservation': reservation, 'kind': kind, 'code': code})
    return plans


def _lessons(reservation):
    return [{'date': booking.date.isoformat(), 'start_time': booking.start_time.strftime('%H:%M'),
             'end_time': booking.end_time.strftime('%H:%M')}
            for booking in sorted(reservation.bookings.all(), key=lambda row: (row.date, row.start_time))
            if not booking.is_deleted]


def _reschedule_order(group, user, tenant_id, *, release_import_manual=False, filters_mode=False):
    """在呼叫端的 transaction 內處理一張訂單，回傳結果；失敗時本函式內的變更已回復。"""
    result = {'order_id': group.pk, 'order_number': group.order_number}
    plans = _plan_order(group, release_import_manual=release_import_manual, filters_mode=filters_mode)
    if not plans:
        return {**result, 'outcome': 'skipped', 'reason_code': 'no_manual_lessons',
                'message': SKIP_MESSAGES['no_manual_lessons'], 'reservations': []}

    rows, chosen, previous = [], [], {}
    for plan in plans:
        reservation = plan['reservation']
        previous[reservation.pk] = _coach(reservation)
        if plan['code']:
            rows.append(_row(reservation, 'skipped', plan['code'], SKIP_MESSAGES[plan['code']], previous[reservation.pk]))
        else:
            chosen.append(plan)
    if not chosen:
        codes = {row['reason_code'] for row in rows}
        code = codes.pop() if len(codes) == 1 else 'not_eligible'
        message = SKIP_MESSAGES[code] if code != 'not_eligible' else '所有堂次都不符合處理條件，請看各堂原因'
        return {**result, 'outcome': 'skipped', 'reason_code': code, 'message': message, 'reservations': rows}

    changes = [{'reservation': plan['reservation'], 'new_coach_id': None} for plan in chosen if plan['kind'] == 'release']
    schedule_ids = {plan['reservation'].pk for plan in chosen if plan['kind'] == 'schedule'}
    chosen_reservations = [plan['reservation'] for plan in chosen]
    outcome = run_console_schedule(
        group, changes, tenant_id=tenant_id, user=user, reason=REVISION_REASON, edited_ids=schedule_ids,
        require_assigned=True,
    )
    if outcome.outcome == 'scheduled':
        fresh = Reservation.objects.live().select_related('preferred_coach').in_bulk([r.pk for r in chosen_reservations])
        for reservation in chosen_reservations:
            rows.append(_row(fresh[reservation.pk], 'rescheduled', None, '已重新排課', previous[reservation.pk]))
        rows.sort(key=lambda row: row['reservation_id'])
        return {**result, 'outcome': 'rescheduled', 'reason_code': None,
                'message': f'已重新排課 {len(chosen_reservations)} 組堂次', 'reservations': rows}

    if outcome.outcome == 'not_eligible':
        outcome_name, code, message = 'skipped', 'not_eligible', SKIP_MESSAGES['not_eligible']
    else:
        outcome_name, code, message = 'kept', 'no_coach', KEPT_MESSAGES['no_coach']
        detail = (outcome.failure or {}).get('msg')
        if detail:
            message = f'{message}（{detail}）'
    fresh = Reservation.objects.live().select_related('preferred_coach').in_bulk([r.pk for r in chosen_reservations])
    for reservation in chosen_reservations:
        rows.append(_row(fresh[reservation.pk], outcome_name, code, message, previous[reservation.pk]))
    rows.sort(key=lambda row: row['reservation_id'])
    return {**result, 'outcome': outcome_name, 'reason_code': code, 'message': message, 'reservations': rows}


def bulk_reschedule_orders(order_ids, *, tenant, user, scope, release_import_manual=False, filters_mode=False):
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
                results.append(_reschedule_order(
                    group, user, tenant.pk, release_import_manual=release_import_manual, filters_mode=filters_mode,
                ))
        except Exception as exc:  # 單張失敗不影響其他張；本張已整筆回復。
            logger.warning('Bulk reschedule failed for order %s (%s)', order_id, type(exc).__name__)
            results.append({'order_id': order_id, 'order_number': None, 'outcome': 'kept', 'reason_code': 'error',
                            'message': KEPT_MESSAGES['error'], 'reservations': []})
    summary = {key: sum(1 for row in results if row['outcome'] == key) for key in ('rescheduled', 'kept', 'skipped')}
    return {'summary': summary, 'results': results}


def preview_bulk_reschedule(order_ids, *, scope, release_import_manual=False, filters_mode=False):
    """只讀預覽：列出會動哪些單、哪些堂次，不排課、不寫任何資料。"""
    orders = []
    groups = {group.pk: group for group in scope.filter(pk__in=list(order_ids))}
    imported = import_created_ids(groups)
    for order_id in order_ids:
        group = groups.get(order_id)
        if group is None:
            orders.append({'order_id': order_id, 'order_number': None, 'reservations': [],
                           'message': SKIP_MESSAGES['not_found']})
            continue
        reservations = []
        for plan in _plan_order(group, release_import_manual=release_import_manual, filters_mode=filters_mode,
                                import_created=group.pk in imported):
            reservation = plan['reservation']
            action = 'skip' if plan['code'] else plan['kind']
            reservations.append({
                'reservation_id': reservation.pk, 'action': action, 'reason_code': plan['code'],
                'message': SKIP_MESSAGES[plan['code']] if plan['code'] else (
                    '放掉原教練後重新自動排課' if plan['kind'] == 'release' else '重新自動排課'),
                'coach': _coach(reservation), 'status': reservation.status, 'lessons': _lessons(reservation),
            })
        orders.append({
            'order_id': group.pk, 'order_number': group.order_number, 'reservations': reservations,
            'message': None if reservations else SKIP_MESSAGES['no_manual_lessons'],
        })
    counts = {'release': 0, 'schedule': 0, 'skip': 0}
    for order in orders:
        for reservation in order['reservations']:
            counts[reservation['action']] += 1
    return {'orders': orders, 'summary': {
        'orders': len(orders), 'release': counts['release'], 'schedule': counts['schedule'], 'skip': counts['skip'],
        'orders_with_work': sum(any(row['action'] != 'skip' for row in order['reservations']) for order in orders),
    }}


def candidate_reservations(*, release_import_manual=False):
    """依篩選全選時可能被批次處理的堂次（粗篩，與 _skip_reason 的篩選模式一致）。

    排除一定會被跳過的：客人指定、鎖定、跨訂單團體班、已開始。人工排定（有教練）只在員工勾了
    「一併放掉匯入時建立的人工排定」且訂單是匯入建立時才算；後台手動安排的人工排定永遠不算。
    """
    now = timezone.localtime(timezone=ZoneInfo('Asia/Taipei'))
    started = Booking.objects.live().filter(reservation_id=OuterRef('pk')).filter(
        Q(date__lt=now.date()) | Q(date=now.date(), start_time__lte=now.time()),
    )
    manual = Q(status=TARGET_STATUS, preferred_coach__isnull=False)
    if release_import_manual:
        imported = OrderRevision.objects.live().filter(
            group_id=OuterRef('group_id'), change_type='create', snapshot__has_key='import_batch_id',
        )
        manual = manual & Q(Exists(imported))
    else:
        manual = Q(pk__in=[])
    return Reservation.objects.live().filter(
        is_preferred_coach=False, shared_course_class__isnull=True, scheduling_locked=False,
    ).filter(
        manual | Q(status__in=NO_COACH_STATUSES, preferred_coach__isnull=True),
    ).exclude(Exists(started))


def select_filtered_batch(scope, *, after=None, limit=None, release_import_manual=False):
    """依篩選結果（scope）由後端分批挑訂單：上課日期從早到晚，同日依訂單編號。

    after：上一批最後一張的 {'date': 'YYYY-MM-DD', 'id': n}；回傳 (order_ids, next_after, total, remaining)。
    """
    limit = limit or MAX_ORDERS
    first_lesson = Subquery(
        Booking.objects.live().filter(
            reservation__group_id=OuterRef('pk'),
            reservation_id__in=candidate_reservations(release_import_manual=release_import_manual).values('pk'),
        ).order_by('date').values('date')[:1]
    )
    ordered = scope.annotate(first_lesson=first_lesson).filter(first_lesson__isnull=False)
    total = ordered.count()
    if after:
        ordered = ordered.filter(Q(first_lesson__gt=after['date']) | Q(first_lesson=after['date'], pk__gt=after['id']))
    remaining = ordered.count()
    rows = list(ordered.order_by('first_lesson', 'pk').values_list('pk', 'first_lesson')[:limit])
    next_after = {'date': rows[-1][1].isoformat(), 'id': rows[-1][0]} if rows and remaining > len(rows) else None
    return [pk for pk, _ in rows], next_after, total, remaining


def manual_non_designated_orders():
    """訂單列表篩選「人工排定（非客人指定）」：至少有一組這樣的有效堂次。"""
    return Exists(Reservation.objects.live().filter(
        group_id=OuterRef('pk'), status=TARGET_STATUS, preferred_coach__isnull=False, is_preferred_coach=False,
    ))
