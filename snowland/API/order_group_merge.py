"""後台「併入同組」：把同一張訂單被拆開的兩筆 Reservation 併回同一組。

規則（小陌 2026-12-13）：盡量保留一張單、不拆教練，真的不可能才拆。
- 只可併同訂單、同雪場、同人數、同課程類型（也要同語言）的兩筆 Reservation。
- 來源的 Booking 改掛到目標、金額加總（訂單總額與堂數不變），來源軟刪除。
- 目標有教練：併入的堂次沿用目標教練，且必須先通過 check_manual_assignment 衝突檢查，不過就整個擋下。
  兩筆都沒教練：維持待排課，自動排課以一組處理。只有來源有教練時擋下，請改選有教練的那組當目標。
- 擋下：已開課、有評量、有未結清差額、跨團體班。
- 不改價、不建立差額。整段在一個 transaction（訂單／兩筆預約／教練都加鎖），並寫 OrderRevision 與 LogEntry。
不重試、不輪詢；只由員工手動觸發。

另有「只統一教練」模式（mode=same_coach，2026-12-14 Lily）：同單、同雪場但人數不同的連續日，
不能併成一筆（一筆預約只有一個人數，學員／保險／通知都吃它），改成兩筆各自保留、只把來源的教練改成目標的教練。
人數、金額、學員、堂次都不動；教練檢查與人工排定相同（資格、請假、衝突、付款保留）。
"""
from collections import defaultdict

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import BigIntegerField, CharField, Count, Exists, OuterRef, Q
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone
from django.middleware.csrf import get_token
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from Client.models import Client
from Coach.models import Coach
from booking.insurance_ledger_models import InsuranceLedgerEntry
from booking.models import (
    Booking, CourseAlbumAsset, CourseEvaluation, InsuranceIdentityCorrection, LessonMemberOrigin, MemberCourseDocumentRevision,
    MemberDetail, MemberWaiverSignature, ParticipantInvitation, Reservation, ReservationGroup,
)
from booking.one_time_charges import MERGE_REASON, merge_allocations
from booking.scheduler import ability_level_index

from .admin_views import IsTenantManager, _require_admin_permission
from .admin_permissions import user_has_admin_permission

INACTIVE_STATUSES = ('cancelled', 'deleted', 'completed')
# 這些狀態還沒排定教練；即使帶 preferred_coach（例如客人指定），堂次也不能標成已排定。
UNSCHEDULED_STATUSES = ('created', 'auto_assignment_failed', 'manual_assignment_needed')
SUM_FIELDS = ('course_fee', 'coach_fee', 'language_fee', 'equipment_rental_fee', 'discount_amount',
              'total_fee', 'payment_amount')
REVISION_REASON = MERGE_REASON
SAME_COACH_REASON = '統一教練'
MODE_MERGE, MODE_SAME_COACH = 'merge', 'same_coach'


class MergeBlocked(Exception):
    def __init__(self, msg, status=400, extra=None):
        super().__init__(msg)
        self.msg, self.status, self.extra = msg, status, extra or {}


class MemberReconcileRequired(MergeBlocked):
    pass


def _label(group, reservation):
    ids = list(group.reservations.live().order_by('pk').values_list('pk', flat=True))
    return f'第 {ids.index(reservation.pk) + 1} 組課程' if reservation.pk in ids else f'課程 {reservation.pk}'


def _has_placeholder_fields(member, organizer_id):
    # 建立名額時可能預填訂購人帳號，但不會綁定 LearnerProfile 或填入表單。
    # 只承認建名額流程留下的空值。預設成人年齡、含空值的 JSON 等資料仍保留。
    return (
        member.is_active and member.user_id in (None, organizer_id)
        and member.filled_by == 'user' and member.age_range == ''
        and member.snowboard_skills in (None, []) and member.ski_skills in (None, [])
        and member.insurance_data == {} and member.pre_course_answers == {}
        and member.insurance_processing_status == 'pending'
        and member.insurance_premium_currency == '' and member.waiver_signature == ''
        and member.waiver_document_version == '' and member.waiver_document_snapshot == ''
        and member.media_consent == '' and not member.waiver_resign_required
        and all(value is None for value in (
            member.learner_id, member.guardian_id, member.archived_at, member.evaluation_display_name,
            member.insurance_premium_amount, member.insurance_premium_ledger_key,
            member.insurance_processing_updated_at, member.insurance_processing_updated_by_id,
            member.insurance_completed_at, member.waiver_completed_at, member.deleted_at, member.deleted_by_id,
        ))
    )


def _merge_member_rows(group, reservation_ids, *, lock=False):
    # 包含已退出留底的學員。確認時先取得列鎖，再查表單及歷史。
    rows = MemberDetail.all_objects.filter(
        reservation_id__in=reservation_ids, is_deleted=False, lesson_source__isnull=True,
    ).order_by('pk')
    if lock:
        rows = rows.select_for_update()
    by_reservation = defaultdict(list)
    possible_placeholders = set()
    for member in rows:
        by_reservation[member.reservation_id].append(member)
        if _has_placeholder_fields(member, group.user_id):
            possible_placeholders.add(member.pk)
    if not possible_placeholders:
        return by_reservation, possible_placeholders

    # 封存或過期的紀錄同樣是歷史。帳本的名額編號可能在外鍵清除後仍保留。
    member_id = OuterRef('pk')
    member_type = ContentType.objects.get_for_model(MemberDetail)
    with_history = MemberDetail.all_objects.filter(pk__in=possible_placeholders).filter(
        Exists(LessonMemberOrigin.objects.filter(logical_member_id=member_id))
        | Exists(ParticipantInvitation.all_objects.filter(member_id=member_id))
        | Exists(InsuranceIdentityCorrection.objects.filter(member_id=member_id))
        | Exists(InsuranceLedgerEntry.objects.filter(Q(member_id=member_id) | Q(member_record_id=member_id)))
        | Exists(MemberCourseDocumentRevision.all_objects.filter(member_id=member_id))
        | Exists(MemberWaiverSignature.objects.filter(member_id=member_id))
        | Exists(CourseEvaluation.all_objects.filter(member_id=member_id))
        | Exists(CourseAlbumAsset.objects.filter(tagged_members=member_id))
        | Exists(LogEntry.objects.filter(content_type=member_type, object_id=Cast(member_id, CharField())))
    ).values_list('pk', flat=True)
    return by_reservation, possible_placeholders.difference(with_history)


def _redundant_placeholders(source, target, by_reservation, placeholders):
    source_rows, target_rows = by_reservation[source.pk], by_reservation[target.pk]
    source_has_data = any(member.pk not in placeholders for member in source_rows)
    # 目標已退出的學員原地留底，不佔名額。來源已退出的歷史仍須保留或擋下。
    target_has_data = any(member.is_active and member.pk not in placeholders for member in target_rows)
    if source_has_data and target_has_data:
        raise MemberReconcileRequired('兩組課程都有學員資料，須人工核對學員與每堂來源後才能併組')
    # 優先留有資料那組的名額。兩組都空白時優先留目標，缺額才從另一組補。
    rows = source_rows + target_rows if source_has_data else target_rows + source_rows
    occupied = sum(member.is_active for member in rows if member.pk not in placeholders)
    empty_slots = max(0, target.number_of_people - occupied)
    return [member.pk for member in rows if member.pk in placeholders][empty_slots:]


def _action(mode):
    return '統一教練' if mode == MODE_SAME_COACH else '併組'


def _course_no(group, reservation):
    """與訂單畫面一致的稱呼（課程 #N，依預約順序）；找不到就退回預約編號。"""
    ids = list(group.reservations.live().order_by('pk').values_list('pk', flat=True))
    return f'課程 #{ids.index(reservation.pk) + 1}' if reservation.pk in ids else f'課程 #{reservation.pk}'


def _pair_rules(group, source, target, mode=MODE_MERGE, *, member_rows=None, reconciliation=None):
    """確認配對是否符合規則，回傳併組後多出的空白名額。"""
    if source.pk == target.pk:
        raise MergeBlocked('來源與目標不能是同一組課程')
    for row in (source, target):
        if row.group_id != group.pk or row.is_deleted:
            raise MergeBlocked('只能併入同一張訂單內的課程' if mode == MODE_MERGE else '只能選同一張訂單內的課程')
        if row.status in INACTIVE_STATUSES:
            raise MergeBlocked(f'{_label(group, row)}已取消、已刪除或已完成，不能' + _action(mode))
        if row.shared_course_class_id:
            raise MergeBlocked(f'跨訂單團體班需整班調整，不能{_action(mode)}')
    if not source.resort_id or source.resort_id != target.resort_id:
        raise MergeBlocked('兩組課程的雪場不同，不能' + _action(mode))
    redundant = []
    if mode == MODE_SAME_COACH:
        _same_coach_rules(source, target)
    else:
        _merge_only_rules(source, target)
        try:
            redundant = _redundant_placeholders(source, target, *member_rows)
        except MemberReconcileRequired:
            if reconciliation is None:
                raise
            # The matching plan must validate every seat before proceeding.
            reconciliation()
        else:
            if reconciliation is not None:
                raise MergeBlocked('此配對適用原有空白名額併組流程')
            if LessonMemberOrigin.objects.filter(booking__reservation__in=(source, target), booking__is_deleted=False).exists():
                raise MergeBlocked('課程已包含逐堂學員來源，需人工核對後才能再次併組')
    from booking.scheduler import bookings_overlap
    if bookings_overlap(list(target.bookings.live()) + list(source.bookings.live())):
        raise MergeBlocked('兩組課程的上課時段重疊，' + ('無法由同一位教練上課' if mode == MODE_SAME_COACH else '併組後無法排課'), 409)
    return redundant


def _same_coach_rules(source, target):
    """只統一教練：兩筆預約都保留，不要求人數、課程類型、語言、折扣、裝備相同。"""
    if not _is_scheduled(target):
        if _is_scheduled(source):
            raise MergeBlocked('目標課程尚未排定教練，請改選已排定教練的那組當目標')
        raise MergeBlocked('兩組都還沒排定教練，不需要統一；自動排課會盡量把同一張訂單排給同一位教練')
    if source.is_preferred_coach and source.preferred_coach_id != target.preferred_coach_id:
        raise MergeBlocked('來源課程是客人指定的教練，與目標教練不同，不能統一教練')
    if _is_scheduled(source) and source.preferred_coach_id == target.preferred_coach_id:
        raise MergeBlocked('兩組課程已經是同一位教練')


def _merge_only_rules(source, target):
    if source.number_of_people != target.number_of_people:
        raise MergeBlocked('兩組課程的人數不同，不能併組（併成一組會讓其中一天的人數錯誤）。若只想讓兩組由同一位教練上課，請改用「只統一教練」')
    if not source.course_type_id and not target.course_type_id:
        raise MergeBlocked('來源與目標課程皆未設定課程類型，不能併組')
    if not source.course_type_id:
        raise MergeBlocked('來源課程未設定課程類型，不能併組')
    if not target.course_type_id:
        raise MergeBlocked('目標課程未設定課程類型，不能併組')
    if source.course_type_id != target.course_type_id:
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


def _state_rules(group, source, target, mode=MODE_MERGE):
    """已開課、有評量、有未結清差額。"""
    from booking.operations import outstanding_amendments
    from .order_bulk_reschedule import _started_reservation_ids

    if outstanding_amendments(group).exists():
        raise MergeBlocked(f'這張訂單有尚未結清的修改差額，請先結清後再{_action(mode)}', 409)
    if {source.pk, target.pk} & _started_reservation_ids(group):
        raise MergeBlocked(f'課程已開始或已上過，不能{_action(mode)}', 409)
    if CourseEvaluation.objects.live().filter(booking__reservation__in=(source, target)).exists():
        raise MergeBlocked(f'課程已有評量紀錄，不能{_action(mode)}', 409)
    if mode == MODE_MERGE:
        from booking.lesson_member_origins import live_origins
        originals = live_origins().filter(booking_id=OuterRef('booking_id'), original_member_id=OuterRef('member_id'))
        if CourseEvaluation.all_objects.filter(
            Exists(originals), is_deleted=False, booking__reservation__in=(source, target),
        ).exists():
            raise MergeBlocked('課程已有原始學員評量紀錄，不能併組', 409)


def _is_scheduled(target):
    return bool(target.preferred_coach_id) and target.status not in UNSCHEDULED_STATUSES


def _check_coach(group, source, target, source_bookings):
    """目標已排定教練時，併入後的整組要通過與人工排定相同的衝突檢查。回傳教練或 None。"""
    if not _is_scheduled(target):
        return None
    bookings = list(target.bookings.live().order_by('date', 'start_time')) + source_bookings
    return _coach_conflicts(group, target, bookings, target.preferred_coach_id, {source.pk, target.pk})


def _coach_conflicts(group, reservation, bookings, coach_id, released, prefix='併組後'):
    """用人工排定的同一套檢查（資格、請假、衝突、付款保留）驗證教練能上這些堂次；有問題就丟 MergeBlocked。"""
    from booking.scheduler import ManualAssignmentReason, check_manual_assignment, manual_assignment_occupancy
    from .order_scheduling import manual_assignment_failure

    coach = Coach.objects.select_for_update().get(pk=coach_id)
    slots = [(b.date, b.start_time, b.end_time) for b in bookings]
    busy = manual_assignment_occupancy(
        {coach.pk: coach}, {date for date, _, _ in slots},
        released_reservations=released, hold_client_id=group.client_id,
    )
    if coach.client_id != group.client_id:
        reasons = {ManualAssignmentReason.TENANT_MISMATCH: slots}
    else:
        candidate, = check_manual_assignment(reservation, bookings, [coach], busy, slots=slots)
        reasons = candidate.reason_slots
    if reasons:
        failure = manual_assignment_failure(reservation, reasons, status=409)
        raise MergeBlocked(f'{prefix}教練時間或資格衝突，未做任何變更。{failure["msg"]}', 409,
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


def merge_reservations(*, tenant, user, group_id, source_id, target_id, campus_ids=None, reconciliation=None):
    """回傳結果 dict；不符合就丟 MergeBlocked（整個 transaction 回復）。"""
    with transaction.atomic():
        if reconciliation is not None and not all(user_has_admin_permission(user, key, tenant)
                                                  for key in ('order_edit', 'insurance_records')):
            raise MergeBlocked('沒有核對學員資料的權限', 403)
        group, source, target = _lock_pair(tenant, group_id, source_id, target_id, campus_ids)
        member_rows = _merge_member_rows(group, (source.pk, target.pk), lock=True)
        plan = None

        def confirm_members():
            nonlocal plan
            from .group_member_reconcile import plan_reconciliation, verify_confirmation
            plan = plan_reconciliation(group, source, target, member_rows, lock=True)
            verify_confirmation(plan, user, reconciliation['token'], reconciliation['pairs'])

        redundant = _pair_rules(group, source, target, member_rows=member_rows,
                                reconciliation=confirm_members if reconciliation is not None else None)
        _state_rules(group, source, target)
        source_bookings = list(source.bookings.live().order_by('date', 'start_time'))
        if not source_bookings:
            raise MergeBlocked('來源課程沒有可移動的堂次')
        target_bookings = list(target.bookings.live().order_by('date', 'start_time'))
        from booking.lesson_coach_fees import imported_order, recorded_lesson_fees, snapshot_has_decision
        if any(snapshot_has_decision(row.fee_snapshot) for row in source_bookings + target_bookings):
            imported = imported_order(group)
            if not (recorded_lesson_fees(source, source_bookings, imported=imported)
                    and recorded_lesson_fees(target, target_bookings, imported=imported)):
                raise MergeBlocked('缺少可核對的原堂指定費或課程費，請先核對原單')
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
        source_no, target_no = _course_no(group, source), _course_no(group, target)

        before_total = _order_total(group)
        before_count = Booking.objects.live().filter(reservation__group=group).count()
        moved = len(source_bookings)
        merge_allocations(source, source_bookings, target, target_bookings)
        Booking.objects.filter(pk__in=[b.pk for b in source_bookings]).update(
            reservation=target, is_scheduled=coach is not None)
        target.bookings.live().update(is_scheduled=coach is not None)
        # 只封存確定多出的空白名額，其餘學員與折扣紀錄跟著搬到目標。
        MemberDetail.all_objects.filter(pk__in=redundant).update(
            is_deleted=True, deleted_at=timezone.now(), deleted_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        if plan is None:
            MemberDetail.all_objects.filter(reservation=source, is_deleted=False).update(reservation=target)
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
        revision = record_order_revision(group, user=user, change_type='modify', previous_total=before_total,
                                         reason=f'{REVISION_REASON}：{source_no} 併入 {target_no}（{moved} 堂）')
        if plan is not None:
            from .group_member_reconcile import record_origins
            record_origins(plan, revision)
        LogEntry.objects.create(
            user=user, content_type=ContentType.objects.get_for_model(Reservation), object_id=str(target.pk),
            object_repr=f'訂單 {group.order_number} 預約 {target.pk}', action_flag=CHANGE,
            change_message=f'{REVISION_REASON}：{source_no} 的 {moved} 堂併入 {target_no}，金額加總、來源軟刪除',
        )
        from .split_coach_substitution import cancel_waiting_substitution_notices
        notice_cancelled = cancel_waiting_substitution_notices(group, {source.pk, target.pk})
    result = {'order_id': group.pk, 'source_reservation_id': source_id, 'target_reservation_id': target_id,
              'moved_bookings': moved, 'order_total': after_total, 'booking_count': after_count,
              'coach_id': coach.pk if coach else None}
    if notice_cancelled:
        result['customer_notice_cancelled'] = True
    return result


def _lock_pair(tenant, group_id, source_id, target_id, campus_ids, mode=MODE_MERGE):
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
        raise MergeBlocked('只能併入同一張訂單內的課程' if mode == MODE_MERGE else '只能選同一張訂單內的課程')
    return group, rows[source_id], rows[target_id]


def same_coach_reservations(*, tenant, user, group_id, source_id, target_id, campus_ids=None):
    """只統一教練：來源改由目標的教練上課。兩筆預約、人數、金額、學員、堂次都不動，不建立差額。"""
    with transaction.atomic():
        group, source, target = _lock_pair(tenant, group_id, source_id, target_id, campus_ids, MODE_SAME_COACH)
        _pair_rules(group, source, target, MODE_SAME_COACH)
        _state_rules(group, source, target, MODE_SAME_COACH)
        source_bookings = list(source.bookings.live().order_by('date', 'start_time'))
        if not source_bookings:
            raise MergeBlocked('來源課程沒有可排定的堂次')
        coach = _coach_conflicts(group, source, source_bookings, target.preferred_coach_id, {source.pk}, prefix='統一教練後')
        source_no, target_no = _course_no(group, source), _course_no(group, target)

        total = _order_total(group)
        source.preferred_coach = coach
        source.status = 'pending_coach_confirmation' if coach.availability_status == 'passive' else 'manually_assigned'
        source.assignment_unpublished_until = None
        source.save(update_fields=['preferred_coach', 'status', 'assignment_unpublished_until'], recalculate_fees=False)
        source.bookings.live().update(is_scheduled=True)

        from booking.operations import record_order_revision, sync_group_payment_window, sync_pending_assessment_coach
        sync_pending_assessment_coach(source)
        sync_group_payment_window(group)
        after_total = _order_total(group)
        if after_total != total:
            raise MergeBlocked('統一教練後訂單總額不一致，已回復，未做任何變更', 409)
        from .split_coach_substitution import settle_waiting_substitution_notices

        settle_waiting_substitution_notices(group)
        record_order_revision(group, user=user, change_type='modify', previous_total=total,
                              reason=f'{SAME_COACH_REASON}：{source_no} 改由 {target_no} 的教練上課')
        LogEntry.objects.create(
            user=user, content_type=ContentType.objects.get_for_model(Reservation), object_id=str(source.pk),
            object_repr=f'訂單 {group.order_number} 預約 {source.pk}', action_flag=CHANGE,
            change_message=f'{SAME_COACH_REASON}：{source_no} 改由 {target_no} 的教練 {coach.pk} 上課，人數與金額不變',
        )
    return {'order_id': group.pk, 'source_reservation_id': source_id, 'target_reservation_id': target_id,
            'coach_id': coach.pk, 'order_total': after_total}


def _blocked_reason(group, source, target, mode, member_rows):
    try:
        _pair_rules(group, source, target, mode, member_rows=member_rows)
        _state_rules(group, source, target, mode)
    except MergeBlocked as blocked:
        return blocked.msg, isinstance(blocked, MemberReconcileRequired)
    return '', False


def reconciliation_preview(*, tenant, user, group_id, source_id, target_id, campus_ids=None):
    from .group_member_reconcile import plan_reconciliation, preview_token

    if not all(user_has_admin_permission(user, key, tenant) for key in ('order_edit', 'insurance_records')):
        raise MergeBlocked('沒有核對學員資料的權限', 403)
    with transaction.atomic():
        group, source, target = _lock_pair(tenant, group_id, source_id, target_id, campus_ids)
        member_rows = _merge_member_rows(group, (source.pk, target.pk), lock=True)
        plan = None

        def prepare_members():
            nonlocal plan
            plan = plan_reconciliation(group, source, target, member_rows, lock=True)

        _pair_rules(group, source, target, member_rows=member_rows, reconciliation=prepare_members)
        _state_rules(group, source, target)
        if ability_level_index(source.max_ability_level) > ability_level_index(target.max_ability_level):
            target.max_ability_level = source.max_ability_level
        if _is_scheduled(target) and source.rejected_coaches.filter(pk=target.preferred_coach_id).exists():
            raise MergeBlocked('來源曾拒接此教練，不能併組', 409)
        _check_coach(group, source, target, list(source.bookings.live()))
        return {'groups': plan['groups'], 'pairs': plan['pairs'], 'token': preview_token(plan, user)}


def reconciliation_origins(*, tenant, group_id, reservation_id, campus_ids=None):
    from booking.lesson_member_origins import current_origins
    from booking.legal_documents import get_current_waiver, waiver_requires_resign
    from booking.pre_course_questions import insurance_questions_need_update
    from booking.insurance_identity import insurance_id_ready

    reservations = Reservation.objects.live().filter(group_id=group_id, group__client=tenant, pk=reservation_id)
    if campus_ids is not None:
        reservations = reservations.filter(group__campus_id__in=campus_ids)
    reservation = reservations.first()
    if reservation is None:
        raise MergeBlocked('找不到這組課程', 404)
    origins = list(current_origins().filter(
        revision__group_id=group_id, booking__reservation=reservation, booking__is_deleted=False,
        original_member__reservation__group_id=group_id,
    ).select_related('booking', 'revision', 'original_member__lesson_source__booking').order_by('booking__date', 'booking_id', 'logical_member_id'))
    member_ids = {row.original_member_id for row in origins}
    ledger_counts = dict(InsuranceLedgerEntry.objects.filter(account__client=tenant).annotate(
        source_member_id=Coalesce('member_record_id', 'member_id', output_field=BigIntegerField()),
    ).filter(source_member_id__in=member_ids).values('source_member_id').annotate(count=Count('pk')).values_list('source_member_id', 'count'))
    signatures = dict(MemberWaiverSignature.objects.filter(member_id__in=member_ids)
                      .values('member_id').annotate(count=Count('pk')).values_list('member_id', 'count'))
    history = dict(MemberCourseDocumentRevision.all_objects.filter(member_id__in=member_ids)
                   .values('member_id').annotate(count=Count('pk')).values_list('member_id', 'count'))
    evaluations = {(booking_id, member_id): count for booking_id, member_id, count in CourseEvaluation.all_objects.filter(
        booking_id__in={row.booking_id for row in origins}, member_id__in=member_ids, is_deleted=False,
    ).values('booking_id', 'member_id').annotate(count=Count('pk')).values_list('booking_id', 'member_id', 'count')}
    rows = []
    document = get_current_waiver(tenant)
    for origin in origins:
        member = origin.original_member
        selected_source = member.lesson_source
        rows.append({
            'booking_id': origin.booking_id, 'date': str(origin.booking.date),
            'logical_member_id': origin.logical_member_id, 'original_member_id': member.pk,
            'original_reservation_id': origin.original_reservation_id, 'version': origin.revision.version,
            'actor_id': origin.revision.created_by_id,
            'evidence_kind': origin.evidence_kind, 'archived': member.is_deleted or not member.is_active,
            **({'selected_source': {
                'origin_id': selected_source.pk, 'booking_id': selected_source.booking_id,
                'date': str(selected_source.booking.date),
                'reservation_id': selected_source.original_reservation_id,
                'member_id': selected_source.original_member_id,
            }} if selected_source else {}),
            'insurance_status': member.insurance_processing_status,
            'insurance_completed': bool(member.insurance_completed_at),
            'insurance_requires_update': bool(insurance_questions_need_update(member, document) or (
                tenant.internal_code == 'snowland' and not insurance_id_ready(member.insurance_data)
            )),
            'insurance_premium_amount': member.insurance_premium_amount,
            'insurance_premium_currency': member.insurance_premium_currency,
            'waiver_completed': bool(member.waiver_completed_at), 'waiver_resign_required': waiver_requires_resign(member, document),
            'ledger_count': ledger_counts.get(member.pk, 0),
            'signature_count': signatures.get(member.pk, 0),
            'document_history_count': history.get(member.pk, 0),
            'evaluation_count': evaluations.get((origin.booking_id, member.pk), 0),
        })
    return rows


def merge_candidates(*, tenant, group_id, source_id, campus_ids=None, can_reconcile=False):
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
    targets = list(group.reservations.live().exclude(pk=source.pk).select_related('preferred_coach').order_by('pk'))
    member_rows = _merge_member_rows(group, [source.pk, *(target.pk for target in targets)])
    rows = []
    for target in targets:
        reasons = {
            mode: _blocked_reason(group, source, target, mode, member_rows) for mode in (MODE_MERGE, MODE_SAME_COACH)
        }
        rows.append({'id': target.pk, 'label': _label(group, target), 'eligible': not reasons[MODE_MERGE][0],
                     'reason': reasons[MODE_MERGE][0], 'reconcile_required': can_reconcile and reasons[MODE_MERGE][1],
                     'same_coach_eligible': not reasons[MODE_SAME_COACH][0], 'same_coach_reason': reasons[MODE_SAME_COACH][0],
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
    """GET ?source=<預約ID>：列出可併入的目標。POST {source_reservation_id, target_reservation_id, mode?}：執行併組；mode=same_coach 只統一教練。"""
    denied = _require_admin_permission(request, 'order_edit')
    if denied:
        return denied
    try:
        if request.method == 'GET':
            get_token(request._request)
            origins = request.query_params.get('origins')
            if origins is not None:
                denied = _require_admin_permission(request, 'insurance_records')
                if denied:
                    return denied
                if not origins.isdigit():
                    return Response({'code': 400, 'msg': '請指定課程'}, status=400)
                rows = reconciliation_origins(tenant=request.tenant, group_id=order_id, reservation_id=int(origins),
                                              campus_ids=_scope(request))
                return Response({'code': 200, 'data': {'origins': rows}}, headers={'Cache-Control': 'no-store'})
            source = request.query_params.get('source', '')
            if not source.isdigit():
                return Response({'code': 400, 'msg': '請指定來源課程'}, status=400)
            reconcile_target = request.query_params.get('reconcile_target')
            if reconcile_target is not None:
                if not reconcile_target.isdigit():
                    return Response({'code': 400, 'msg': '請指定目標課程'}, status=400)
                data = reconciliation_preview(tenant=request.tenant, user=request.user, group_id=order_id,
                                              source_id=int(source), target_id=int(reconcile_target), campus_ids=_scope(request))
                return Response({'code': 200, 'data': data}, headers={'Cache-Control': 'no-store'})
            rows = merge_candidates(tenant=request.tenant, group_id=order_id, source_id=int(source),
                                    campus_ids=_scope(request), can_reconcile=user_has_admin_permission(
                                        request.user, 'insurance_records', request.tenant))
            return Response({'code': 200, 'data': {'targets': rows}})
        SessionAuthentication().enforce_csrf(request)
        body = request.data if isinstance(request.data, dict) else {}
        ids = [body.get('source_reservation_id'), body.get('target_reservation_id')]
        if any(type(value) is not int for value in ids):
            return Response({'code': 400, 'msg': '請指定來源與目標課程'}, status=400)
        mode = body.get('mode', MODE_MERGE)
        if mode not in (MODE_MERGE, MODE_SAME_COACH, 'reconcile'):
            return Response({'code': 400, 'msg': '不支援的操作'}, status=400)
        run = same_coach_reservations if mode == MODE_SAME_COACH else merge_reservations
        kwargs = {}
        if mode == 'reconcile':
            if not isinstance(body.get('preview_token'), str) or not isinstance(body.get('pairs'), list):
                raise MergeBlocked('請重新預覽並逐一確認學員配對')
            kwargs['reconciliation'] = {'token': body['preview_token'], 'pairs': body['pairs']}
        data = run(tenant=request.tenant, user=request.user, group_id=order_id,
                   source_id=ids[0], target_id=ids[1], campus_ids=_scope(request), **kwargs)
    except MergeBlocked as blocked:
        return Response({'code': blocked.status, 'msg': blocked.msg, **blocked.extra}, status=blocked.status)
    message = '已統一教練' if mode == MODE_SAME_COACH else '已併入同組'
    if data.get('customer_notice_cancelled'):
        message += '。原本的通知不會寄，需要的話請重新勾選或自行通知。'
    return Response({'code': 200, 'msg': message, 'data': data})
