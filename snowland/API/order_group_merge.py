"""後台「併入同組」：把同一張訂單被拆開的兩筆 Reservation 併回同一組。

規則（小陌 2026-12-13）：盡量保留一張單、不拆教練，真的不可能才拆。
- 只可併同訂單、同雪場、同人數、同課程類型（也要同語言）的兩筆 Reservation。
- 來源的 Booking 改掛到目標、金額加總（訂單總額與堂數不變），來源軟刪除。
- 目標有教練：併入的堂次沿用目標教練，且必須先通過 check_manual_assignment 衝突檢查，不過就整個擋下。
  兩筆都沒教練：維持待排課，自動排課以一組處理。只有來源有教練時擋下，請改選有教練的那組當目標。
- 擋下：已開課、有評量、有未結清差額、跨團體班。
- 不改價、不建立差額。整段在一個 transaction（訂單／兩筆預約／教練都加鎖），並寫 OrderRevision 與 LogEntry。
不重試、不輪詢；只由員工手動觸發。
"""
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from Client.models import Client
from Coach.models import Coach
from booking.scheduler import ability_level_index
from booking.models import Booking, CourseEvaluation, MemberDetail, Reservation, ReservationGroup

from .admin_views import IsTenantManager, _require_admin_permission

INACTIVE_STATUSES = ('cancelled', 'deleted', 'completed')
# 這些狀態還沒排定教練；即使帶 preferred_coach（例如客人指定），堂次也不能標成已排定。
UNSCHEDULED_STATUSES = ('created', 'auto_assignment_failed', 'manual_assignment_needed')
SUM_FIELDS = ('course_fee', 'coach_fee', 'language_fee', 'equipment_rental_fee', 'discount_amount',
              'total_fee', 'payment_amount')
REVISION_REASON = '併入同組'


class MergeBlocked(Exception):
    def __init__(self, msg, status=400, extra=None):
        super().__init__(msg)
        self.msg, self.status, self.extra = msg, status, extra or {}


def _label(group, reservation):
    ids = list(group.reservations.live().order_by('pk').values_list('pk', flat=True))
    return f'第 {ids.index(reservation.pk) + 1} 組課程' if reservation.pk in ids else f'課程 {reservation.pk}'


def _member_rows(reservation):
    """該預約底下沒被刪除的學員（含已退出留底者），軟刪除預約時它們都會被連帶隱藏。"""
    return MemberDetail._base_manager.filter(reservation=reservation, is_deleted=False)


def _pair_rules(group, source, target):
    """不碰教練與帳務狀態的配對規則；不符合就丟 MergeBlocked。"""
    if source.pk == target.pk:
        raise MergeBlocked('來源與目標不能是同一組課程')
    for row in (source, target):
        if row.group_id != group.pk or row.is_deleted:
            raise MergeBlocked('只能併入同一張訂單內的課程')
        if row.status in INACTIVE_STATUSES:
            raise MergeBlocked(f'{_label(group, row)}已取消、已刪除或已完成，不能併組')
        if row.shared_course_class_id:
            raise MergeBlocked('跨訂單團體班需整班調整，不能併組')
    if not source.resort_id or source.resort_id != target.resort_id:
        raise MergeBlocked('兩組課程的雪場不同，不能併組')
    if source.number_of_people != target.number_of_people:
        raise MergeBlocked('兩組課程的人數不同，不能併組')
    if not source.course_type_id or source.course_type_id != target.course_type_id:
        raise MergeBlocked('兩組課程的課程類型不同，不能併組')
    if source.language != target.language:
        raise MergeBlocked('兩組課程的語言不同，不能併組')
    if source.discount_code and target.discount_code and source.discount_code != target.discount_code:
        raise MergeBlocked('兩組課程套用了不同的折扣碼，不能併組')
    if source.need_equipment and target.need_equipment:
        if source.equipment != target.equipment:
            raise MergeBlocked('兩組課程的裝備租借內容不同，不能併組')
        # 自動拆單會清空副本的協助時段；只有兩邊都有時段且不同才擋，單邊為空併回後保留有的那個。
        if (source.equipment == 'purchaseAssistanceTime'
                and source.equipment_assistance_time_slot_id and target.equipment_assistance_time_slot_id
                and source.equipment_assistance_time_slot_id != target.equipment_assistance_time_slot_id):
            raise MergeBlocked('兩組課程加購協助的時段不同，不能併組')
    if source.preferred_coach_id and not target.preferred_coach_id:
        raise MergeBlocked('只有來源課程有教練，請改選有教練的那組當目標')
    if _is_scheduled(source) and not _is_scheduled(target):
        raise MergeBlocked('來源課程已排定教練，目標尚未排定，請改選已排定教練的那組當目標')
    if source.is_preferred_coach and source.preferred_coach_id != target.preferred_coach_id:
        raise MergeBlocked('來源課程是客人指定的教練，與目標教練不同，不能併組')
    # 來源軟刪除會連帶隱藏它底下的學員（含已投保、已簽聲明書）。目標沒有學員時整批搬過去；
    # 目標已有學員時，來源只要還有任何學員資料就擋下，避免資料被隱藏。
    if _member_rows(source).exists() and MemberDetail.objects.live().filter(reservation=target).exists():
        raise MergeBlocked('兩組課程都有學員資料，請先在其中一組整理學員後再併組（避免已投保或已簽聲明書的資料被隱藏）')
    from booking.scheduler import bookings_overlap
    if bookings_overlap(list(target.bookings.live()) + list(source.bookings.live())):
        raise MergeBlocked('兩組課程的上課時段重疊，併組後無法排課', 409)


def _state_rules(group, source, target):
    """已開課、有評量、有未結清差額。"""
    from booking.operations import outstanding_amendments
    from .order_bulk_reschedule import _started_reservation_ids

    if outstanding_amendments(group).exists():
        raise MergeBlocked('這張訂單有尚未結清的修改差額，請先結清後再併組', 409)
    if {source.pk, target.pk} & _started_reservation_ids(group):
        raise MergeBlocked('課程已開始或已上過，不能併組', 409)
    if CourseEvaluation.objects.live().filter(booking__reservation__in=(source, target)).exists():
        raise MergeBlocked('課程已有評量紀錄，不能併組', 409)


def _is_scheduled(target):
    return bool(target.preferred_coach_id) and target.status not in UNSCHEDULED_STATUSES


def _check_coach(group, source, target, source_bookings):
    """目標已排定教練時，併入後的整組要通過與人工排定相同的衝突檢查。回傳教練或 None。"""
    if not _is_scheduled(target):
        return None
    from booking.scheduler import ManualAssignmentReason, check_manual_assignment, manual_assignment_occupancy
    from .order_scheduling import manual_assignment_failure

    coach = Coach.objects.select_for_update().get(pk=target.preferred_coach_id)
    bookings = list(target.bookings.live().order_by('date', 'start_time')) + source_bookings
    slots = [(b.date, b.start_time, b.end_time) for b in bookings]
    busy = manual_assignment_occupancy(
        {coach.pk: coach}, {date for date, _, _ in slots},
        released_reservations={source.pk, target.pk}, hold_client_id=group.client_id,
    )
    if coach.client_id != group.client_id:
        reasons = {ManualAssignmentReason.TENANT_MISMATCH: slots}
    else:
        candidate, = check_manual_assignment(target, bookings, [coach], busy, slots=slots)
        reasons = candidate.reason_slots
    if reasons:
        failure = manual_assignment_failure(target, reasons, status=409)
        raise MergeBlocked(f'併組後教練時間或資格衝突，未做任何變更。{failure["msg"]}', 409,
                           {'reason_codes': failure.get('reason_codes'), 'reason_details': failure.get('reason_details')})
    return coach


def _move_discount_usages(source, target):
    """折扣碼使用次數跟著目標；目標已有同一規則的紀錄就丟掉來源那筆（唯一鍵）。"""
    from booking.models import OrderDiscountUsage
    have = set(OrderDiscountUsage.objects.filter(reservation=target).values_list('rule_id', flat=True))
    for usage in OrderDiscountUsage.objects.filter(reservation=source):
        if usage.rule_id in have:
            usage.delete()
        else:
            usage.reservation = target
            usage.save(update_fields=['reservation'])
            have.add(usage.rule_id)


def _order_total(group):
    return sum(r.payment_amount for r in group.reservations.live().exclude(status__in=('cancelled', 'deleted')))


def merge_reservations(*, tenant, user, group_id, source_id, target_id, campus_ids=None):
    """回傳結果 dict；不符合就丟 MergeBlocked（整個 transaction 回復）。"""
    with transaction.atomic():
        Client.objects.select_for_update().get(pk=tenant.pk)
        groups = ReservationGroup.objects.live().filter(client=tenant, pk=group_id)
        if campus_ids is not None:
            groups = groups.filter(campus_id__in=campus_ids)
        group = groups.select_for_update().first()
        if group is None:
            raise MergeBlocked('找不到這張訂單', 404)
        rows = {r.pk: r for r in Reservation.objects.live().select_for_update()
                .filter(group=group, pk__in=[source_id, target_id]).select_related('resort', 'preferred_coach').order_by('pk')}
        if source_id not in rows or target_id not in rows:
            raise MergeBlocked('只能併入同一張訂單內的課程')
        source, target = rows[source_id], rows[target_id]
        _pair_rules(group, source, target)
        _state_rules(group, source, target)
        source_bookings = list(source.bookings.live().order_by('date', 'start_time'))
        if not source_bookings:
            raise MergeBlocked('來源課程沒有可移動的堂次')
        target_bookings = list(target.bookings.live().order_by('date', 'start_time'))
        # 每堂各自帶著自己的模板：先回填空白的，才不會併進去後被誤套目標模板。
        for row, owner in [(b, source) for b in source_bookings] + [(b, target) for b in target_bookings]:
            if row.course_template_id is None and owner.course_template_id:
                row.course_template_id = owner.course_template_id
                Booking.objects.filter(pk=row.pk).update(course_template_id=owner.course_template_id)
        # 資格以兩組中較高的程度、兩邊曾拒接的教練為準（交易回復時一併還原）。
        if ability_level_index(source.max_ability_level) > ability_level_index(target.max_ability_level):
            target.max_ability_level = source.max_ability_level
            Reservation.objects.filter(pk=target.pk).update(max_ability_level=target.max_ability_level)
        target.rejected_coaches.add(*source.rejected_coaches.all())
        coach = _check_coach(group, source, target, source_bookings)

        before_total = _order_total(group)
        before_count = Booking.objects.live().filter(reservation__group=group).count()
        moved = len(source_bookings)

        Booking.objects.filter(pk__in=[b.pk for b in source_bookings]).update(
            reservation=target, is_scheduled=coach is not None)
        target.bookings.live().update(is_scheduled=coach is not None)
        # 學員、折扣使用紀錄跟著搬到目標，來源軟刪除後才不會懸空或被隱藏。
        MemberDetail._base_manager.filter(reservation=source, is_deleted=False).update(reservation=target)
        _move_discount_usages(source, target)
        templates = {b.course_template_id: b.course_template for b in
                     Booking.objects.live().filter(reservation=target).select_related('course_template')
                     if b.course_template_id}
        if templates:
            from booking.api_views import representative_course_template
            target.course_template = representative_course_template(list(templates.values()))
        for field in SUM_FIELDS:
            setattr(target, field, getattr(target, field) + getattr(source, field))
        if source.addon_fee is not None or target.addon_fee is not None:
            target.addon_fee = (target.addon_fee or 0) + (source.addon_fee or 0)
        if not target.discount_code and source.discount_code:
            target.discount_code = source.discount_code
        if not target.discount_name and source.discount_name:
            target.discount_name = source.discount_name
        if source.need_equipment and not target.need_equipment:
            target.need_equipment, target.equipment = source.need_equipment, source.equipment
        if source.need_equipment and target.equipment == source.equipment:
            if not target.equipment_assistance_time_slot_id and source.equipment_assistance_time_slot_id:
                target.equipment_assistance_time_slot = source.equipment_assistance_time_slot
            if not target.equipment_assistance_time_label and source.equipment_assistance_time_label:
                target.equipment_assistance_time_label = source.equipment_assistance_time_label
        target.scheduling_locked = target.scheduling_locked or source.scheduling_locked
        target.is_preferred_coach = target.is_preferred_coach or source.is_preferred_coach
        # 金額直接相加，不重算，確保訂單總額完全不變。
        target.save(recalculate_fees=False)

        Reservation.objects.filter(pk=source.pk).update(
            is_deleted=True, deleted_at=timezone.now(), deleted_by=user if getattr(user, 'is_authenticated', False) else None,
            # 折扣已併入目標；清空來源，避免軟刪除的舊單被 rebuild_discount_usage 當成 legacy 折扣單。
            discount_code='', discount_name='', discount_amount=0)

        after_total = _order_total(group)
        after_count = Booking.objects.live().filter(reservation__group=group).count()
        if after_total != before_total or after_count != before_count:
            raise MergeBlocked('併組後訂單總額或堂數不一致，已回復，未做任何變更', 409)

        if coach is not None:
            from booking.operations import sync_pending_assessment_coach
            target.refresh_from_db()
            sync_pending_assessment_coach(target)
        from booking.operations import record_order_revision
        record_order_revision(group, user=user, change_type='modify', previous_total=before_total,
                              reason=f'{REVISION_REASON}：預約 {source.pk} 併入預約 {target.pk}（{moved} 堂）')
        LogEntry.objects.create(
            user=user, content_type=ContentType.objects.get_for_model(Reservation), object_id=str(target.pk),
            object_repr=f'訂單 {group.order_number} 預約 {target.pk}', action_flag=CHANGE,
            change_message=f'{REVISION_REASON}：預約 {source.pk} 的 {moved} 堂併入，金額加總、來源軟刪除',
        )
    return {'order_id': group.pk, 'source_reservation_id': source_id, 'target_reservation_id': target_id,
            'moved_bookings': moved, 'order_total': after_total, 'booking_count': after_count,
            'coach_id': coach.pk if coach else None}


def merge_candidates(*, tenant, group_id, source_id, campus_ids=None):
    """唯讀：來源可併入的各目標與不能併的原因（用同一套規則）。"""
    groups = ReservationGroup.objects.live().filter(client=tenant, pk=group_id)
    if campus_ids is not None:
        groups = groups.filter(campus_id__in=campus_ids)
    group = groups.first()
    if group is None:
        raise MergeBlocked('找不到這張訂單', 404)
    source = Reservation.objects.live().filter(group=group, pk=source_id).select_related('preferred_coach').first()
    if source is None:
        raise MergeBlocked('找不到來源課程', 404)
    rows = []
    for target in group.reservations.live().exclude(pk=source.pk).select_related('preferred_coach').order_by('pk'):
        try:
            _pair_rules(group, source, target)
            _state_rules(group, source, target)
            reason = ''
        except MergeBlocked as blocked:
            reason = blocked.msg
        rows.append({'id': target.pk, 'label': _label(group, target), 'eligible': not reason, 'reason': reason,
                     'coach': target.preferred_coach.name if target.preferred_coach_id else ''})
    return rows


def _scope(request):
    if getattr(request, 'selected_campus_id', None) is None and (
            request.user.is_superuser or getattr(request, 'can_view_all_campuses', False)):
        return None
    return getattr(request, 'campus_ids', [])


@api_view(['GET', 'POST'])
@permission_classes([IsTenantManager])
def order_group_merge(request, client_code, order_id):
    """GET ?source=<預約ID>：列出可併入的目標。POST {source_reservation_id, target_reservation_id}：執行併組。"""
    denied = _require_admin_permission(request, 'order_edit')
    if denied:
        return denied
    try:
        if request.method == 'GET':
            source = request.query_params.get('source', '')
            if not source.isdigit():
                return Response({'code': 400, 'msg': '請指定來源課程'}, status=400)
            rows = merge_candidates(tenant=request.tenant, group_id=order_id, source_id=int(source),
                                    campus_ids=_scope(request))
            return Response({'code': 200, 'data': {'targets': rows}})
        SessionAuthentication().enforce_csrf(request)
        body = request.data if isinstance(request.data, dict) else {}
        ids = [body.get('source_reservation_id'), body.get('target_reservation_id')]
        if any(type(value) is not int for value in ids):
            return Response({'code': 400, 'msg': '請指定來源與目標課程'}, status=400)
        data = merge_reservations(tenant=request.tenant, user=request.user, group_id=order_id,
                                  source_id=ids[0], target_id=ids[1], campus_ids=_scope(request))
    except MergeBlocked as blocked:
        return Response({'code': blocked.status, 'msg': blocked.msg, **blocked.extra}, status=blocked.status)
    return Response({'code': 200, 'msg': '已併入同組', 'data': data})
