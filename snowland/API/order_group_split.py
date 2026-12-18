"""Admin-only, explicit split of current lessons. No automatic scheduling or pricing.

The source-aware transaction for #99 must supply per-lesson participant/document
ownership and the accounting allocation before recorded learners or ambiguous
charges can be split. Same-date partitions also need that durable ownership for
subsequent assignment paths. Those cases are previewable but cannot be committed.
"""
import hashlib
import json

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from Client.models import Client
from Coach.models import Coach, PayrollLine
from Coursekit.models import CourseTemplate
from booking.capacity import lock_booking_resources
from booking.group_split import (
    FEE_FIELDS, SplitBlocked, check_split_staffing, exact_split_prices, partition_lessons, shared_dates,
)
from booking.insurance_ledger_models import InsuranceLedgerEntry
from booking.models import (
    Booking, CancellationRequest, CourseAlbumAsset, CourseEvaluation, MemberDetail, OrderAmendment, OrderDiscountUsage, OrderRevision,
    Reservation, ReservationGroup,
)
from booking.operations import record_order_revision
from booking.schedule_publication import photo_lessons
from booking.scheduler import bookings_overlap, check_manual_assignment, manual_assignment_occupancy

from .admin_views import IsTenantManager, _require_admin_permission
from .order_bulk_reschedule import _started_reservation_ids
from .order_scheduling import manual_assignment_details

SALT = 'admin-order-group-split-v1'
PREVIEW_SECONDS = 600
ACTIVE_STATUSES = ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation')
UNSCHEDULED_STATUSES = ('created', 'auto_assignment_failed', 'manual_assignment_needed')


def _load(tenant, order_id, reservation_id, campus_ids, *, lock=False):
    if lock:
        Client.objects.select_for_update().get(pk=tenant.pk)
    groups = ReservationGroup.objects.live().filter(client=tenant, pk=order_id)
    if campus_ids is not None:
        groups = groups.filter(campus_id__in=campus_ids)
    group = (groups.select_for_update() if lock else groups).first()
    if group is None:
        raise SplitBlocked('order_not_found', '找不到這張訂單', 404)
    reservations = group.reservations.live().filter(pk=reservation_id)
    source = (reservations.select_for_update() if lock else reservations).first()
    if source is None:
        raise SplitBlocked('reservation_not_found', '找不到這張訂單的來源課程', 404)
    lessons = source.bookings.live().order_by('date', 'start_time', 'pk')
    if lock:
        lessons = lessons.select_for_update()
        list(group.payments.live().select_for_update().order_by('pk'))
    return group, source, list(lessons)


def _lesson_payload(row, source):
    return {
        'id': row.pk, 'date': row.date.isoformat(), 'start_time': row.start_time.isoformat(),
        'end_time': row.end_time.isoformat(), 'course_name': row.course_name,
        'course_template_id': row.course_template_id or source.course_template_id,
    }


def _order_totals(group):
    totals = {field: 0 for field in FEE_FIELDS}
    for row in group.reservations.live().exclude(status__in=('cancelled', 'deleted')).values(*FEE_FIELDS):
        for field in FEE_FIELDS:
            totals[field] += row[field] or 0
    return totals


def _state_blockers(group, source, bookings):
    if source.status not in (*ACTIVE_STATUSES, *UNSCHEDULED_STATUSES) or source.pk in _started_reservation_ids(group):
        yield 'inactive_course', '已取消、已完成、已填表單或已開始的課程不能拆組'
    if ((source.status in ACTIVE_STATUSES and (not source.preferred_coach_id or not all(b.is_scheduled for b in bookings)))
            or (source.status in UNSCHEDULED_STATUSES and any(b.is_scheduled for b in bookings))):
        yield 'assignment_state', '原組排課狀態與堂次不一致，請先核對'
    if source.shared_course_class_id or source.bookings.live().filter(photo_lessons()).exists():
        yield 'unsupported_course', '跨訂單團體班或攝影課不能使用拆組代班'
    template_ids = {b.course_template_id or source.course_template_id for b in bookings}
    valid_templates = set(CourseTemplate.objects.filter(
        pk__in=template_ids, course_type__category__client_id=group.client_id,
    ).values_list('pk', flat=True))
    if (not group.campus_id or group.campus.client_id != group.client_id
            or not source.resort_id or source.resort.client_id not in (None, group.client_id)
            or not source.course_type_id or source.course_type.category.client_id != group.client_id
            or source.number_of_people < 1 or template_ids != valid_templates
            or any(b.start_time >= b.end_time for b in bookings) or bookings_overlap(bookings)):
        yield 'invalid_course', '請先核對原組校區、雪場、人數、課程模板及不重疊的堂次時段'
    if source.requires_support_confirmation:
        yield 'payment_window', '原組需支援教練確認付款資格，需先核對付款期限'
    # A previous merge may have left archived places on an old reservation.
    # Without the lesson origin, their connection to today's group is unknown.
    if MemberDetail.all_objects.filter(reservation__group=group).filter(
        Q(reservation=source) | Q(reservation__is_deleted=True),
    ).exists():
        yield 'participant_source_required', '原組已有學員名額或歷史，需逐堂學員及文件來源介面（項目 99）'
    if (CourseEvaluation.all_objects.filter(booking__reservation=source).exists()
            or CourseAlbumAsset.objects.filter(booking__reservation=source).exists()):
        yield 'document_source_required', '已有評量或課程附件，需核對原始文件來源（項目 99）'
    if InsuranceLedgerEntry.objects.filter(order_id=group.pk).exists():
        yield 'insurance_source_required', '已有保險帳本，需核對逐堂學員及帳本來源（項目 99）'
    if PayrollLine.all_objects.filter(booking__reservation=source).exists() or group.referral_user_id:
        yield 'payroll_source_required', '已有薪資或介紹人，需核對薪資計算歸屬'
    if (source.need_equipment or source.equipment_assistance_time_slot_id or source.equipment_assistance_time_label
            or OrderDiscountUsage.objects.filter(reservation=source).exists()
            or OrderAmendment.all_objects.filter(group=group).exists()
            or CancellationRequest.all_objects.filter(group=group).exists()):
        yield 'financial_source_required', '已有裝備協助、折扣使用、改單差額或取消帳務，需核對帳務歸屬'
    if (group.payments.live().filter(status__in=('expired', 'refunded')).exists()
            or group.payments.live().filter(status='unpaid', expires_at__lte=timezone.now()).exists()):
        yield 'payment_history', '有過期或退款付款紀錄，需先核對訂單狀態'


def _coach_candidates(source, moved, coach_ids=None):
    coaches = Coach.objects.filter(client_id=source.group.client_id).order_by('pk')
    if source.group.campus_id:
        coaches = coaches.filter(campuses__pk=source.group.campus_id)
    if coach_ids is not None:
        coaches = coaches.filter(pk__in=coach_ids)
    coaches = list(coaches.distinct())
    slots = [(b.date, b.start_time, b.end_time) for b in moved]
    busy = manual_assignment_occupancy(
        {coach.pk for coach in coaches}, {b.date for b in moved},
        released_bookings=[b.pk for b in moved], hold_client_id=source.group.client_id,
    )
    return check_manual_assignment(source, moved, coaches, busy, slots=slots)


def _plan(group, source, bookings, selected_ids, requested_coach_id, *, include_candidates):
    retained, moved = partition_lessons(bookings, selected_ids)
    old_id = source.preferred_coach_id
    new_id = requested_coach_id if requested_coach_id is not None else old_id
    if requested_coach_id is not None and (type(requested_coach_id) is not int or requested_coach_id <= 0):
        raise SplitBlocked('invalid_coach', '教練編號格式錯誤', 400)
    blockers = dict(_state_blockers(group, source, bookings))
    try:
        check_split_staffing(retained, moved, old_id, new_id)
    except SplitBlocked as exc:
        blockers[exc.code] = str(exc)
    if shared_dates(retained, moved):
        # #99: durable original-group/day membership must be read by future
        # manual assignment and amendments before such a partition can persist.
        blockers['same_day_source_required'] = '同日部分堂次需先接上原組逐堂來源，才能保證後續指派仍為同一位教練'
    if new_id != old_id and Booking.objects.live().filter(
        reservation__group=group, date__in={b.date for b in moved},
    ).exclude(reservation=source).exclude(reservation__status__in=('cancelled', 'deleted')).exists():
        blockers['sibling_source_required'] = '同單其他組有同日堂次，需核對是否來自同一原組（項目 99）'

    prices = None
    try:
        prices = exact_split_prices(source, retained, moved)
    except SplitBlocked as exc:
        blockers[exc.code] = str(exc)
    if source.is_preferred_coach and new_id != old_id:
        blockers['designated_coach'] = '客人指定教練不可透過拆組更換'

    can_substitute = (old_id is not None and source.status in ACTIVE_STATUSES
                      and all(b.is_scheduled for b in bookings))
    old_coach = source.preferred_coach
    new_coach = old_coach
    candidates = []
    payment = group.latest_live_payment()
    payment_fixed = payment is not None and payment.status in ('paid', 'pending')
    if new_id != old_id and not can_substitute:
        blockers['unscheduled_source'] = '跨日代班僅適用於原本已排定的教練'
    if can_substitute and not source.is_preferred_coach:
        checked = _coach_candidates(source, moved, None if include_candidates else {new_id})
        if include_candidates and not shared_dates(retained, moved):
            candidates = [{'id': c.coach.pk, 'name': c.coach.name,
                           'requires_confirmation': c.coach.availability_status == 'passive'}
                          for c in checked if not c.reason_slots
                          and (payment_fixed or c.coach.availability_status == 'active')]
        if new_id != old_id:
            chosen = next((c for c in checked if c.coach.pk == new_id), None)
            new_coach = chosen.coach if chosen else None
            if not chosen:
                blockers['coach_scope'] = '找不到此租戶及校區可指派的教練'
            elif chosen.reason_slots:
                blockers['coach_qualification'] = ' '.join(
                    detail['message'] for detail in manual_assignment_details(chosen.reason_slots))
            elif not payment_fixed and (chosen.coach.availability_status == 'passive'
                                        or source.status == 'pending_coach_confirmation'):
                blockers['coach_confirmation'] = '此教練需另外確認接課，請先核對付款及通知流程'

    new_status = source.status
    if new_id != old_id and new_coach is not None:
        new_status = 'pending_coach_confirmation' if new_coach.availability_status == 'passive' else 'manually_assigned'
    preview = {
        'reservation_id': source.pk,
        'number_of_people': source.number_of_people,
        'before': {'coach_id': old_id, 'coach_name': old_coach.name if old_coach else '', 'status': source.status,
                   'lessons': [_lesson_payload(b, source) for b in bookings],
                   'fees': {field: getattr(source, field) for field in FEE_FIELDS}},
        'retained': {'coach_id': old_id, 'coach_name': old_coach.name if old_coach else '', 'status': source.status,
                     'lessons': [_lesson_payload(b, source) for b in retained], 'fees': prices[0] if prices else None},
        'moved': {'coach_id': new_id, 'coach_name': new_coach.name if new_coach else '', 'status': new_status,
                  'lessons': [_lesson_payload(b, source) for b in moved], 'fees': prices[1] if prices else None},
        'order_totals': _order_totals(group),
        'payments': list(group.payments.live().order_by('pk').values('id', 'status', 'expires_at')),
        'blockers': [{'code': code, 'message': message} for code, message in blockers.items()],
        'candidate_coaches': candidates,
        'can_confirm': not blockers,
        'restore_available': False,
    }
    return preview, retained, moved, new_coach


def _fingerprint(group, source, preview):
    # Hash (never send) financial payloads and state. A change to the order,
    # including one outside this reservation, invalidates the confirmation.
    state = {
        'preview': {key: value for key, value in preview.items() if key != 'candidate_coaches'},
        'group': ReservationGroup.objects.filter(pk=group.pk).values().get(),
        'reservations': list(group.reservations.live().order_by('pk').values()),
        'bookings': list(Booking.objects.live().filter(reservation__group=group).order_by('pk').values()),
        'rejected_coaches': list(source.rejected_coaches.order_by('pk').values_list('pk', flat=True)),
        'payments': list(group.payments.live().order_by('pk').values()),
        'last_revision': OrderRevision.all_objects.filter(group=group).order_by('-version').values_list('version', flat=True).first(),
    }
    return hashlib.sha256(json.dumps(state, cls=DjangoJSONEncoder, sort_keys=True).encode()).hexdigest()


def preview_group_split(*, tenant, user, order_id, reservation_id, selected_ids, coach_id=None, campus_ids=None):
    group, source, bookings = _load(tenant, order_id, reservation_id, campus_ids)
    preview, _, moved, _ = _plan(group, source, bookings, selected_ids, coach_id, include_candidates=True)
    if preview['can_confirm']:
        preview['preview_token'] = signing.dumps({
            'tenant': tenant.pk, 'user': user.pk, 'order': order_id, 'reservation': source.pk,
            'bookings': [b.pk for b in moved], 'coach': coach_id, 'fingerprint': _fingerprint(group, source, preview),
        }, salt=SALT)
    return preview


def _representative(source, bookings):
    # A missing per-lesson template already falls back to the original
    # representative. Keep that same effective template in both partitions.
    if any(b.course_template_id is None for b in bookings):
        return source.course_template
    from booking.api_views import representative_course_template
    return representative_course_template([b.course_template for b in bookings])


@transaction.atomic
def confirm_group_split(*, tenant, user, order_id, token, campus_ids=None):
    try:
        payload = signing.loads(token, salt=SALT, max_age=PREVIEW_SECONDS)
    except (signing.BadSignature, TypeError):
        raise SplitBlocked('stale_preview', '預覽已過期或無效，請手動重新預覽')
    if (payload['tenant'], payload['user'], payload['order']) != (tenant.pk, user.pk, order_id):
        raise SplitBlocked('stale_preview', '預覽不屬於此操作人或訂單，請重新預覽')

    group, source, bookings = _load(tenant, order_id, payload['reservation'], campus_ids, lock=True)
    lock_booking_resources(
        template_ids={b.course_template_id or source.course_template_id for b in bookings} - {None},
        coach_ids={source.preferred_coach_id, payload['coach']} - {None},
    )
    try:
        preview, retained, moved, new_coach = _plan(
            group, source, bookings, payload['bookings'], payload['coach'], include_candidates=False,
        )
    except SplitBlocked:
        raise SplitBlocked('stale_preview', '堂次已變更，請手動重新預覽')
    if not preview['can_confirm']:
        blocker = preview['blockers'][0]
        raise SplitBlocked(blocker['code'], blocker['message'])
    if payload['fingerprint'] != _fingerprint(group, source, preview):
        raise SplitBlocked('stale_preview', '訂單或教練已變更，請手動重新預覽')

    before_total = preview['order_totals']
    retained_template, moved_template = _representative(source, retained), _representative(source, moved)
    old_id = source.preferred_coach_id
    changed = preview['moved']['coach_id'] != old_id
    # Only the scheduling attributes and verified fees are inherited. There
    # is no learner/document migration in this independent transaction.
    new = Reservation(
        group=group, resort=source.resort, language=source.language, number_of_people=source.number_of_people,
        course_template=moved_template, course_type=moved_template.course_type,
        equipment=source.equipment,
        max_ability_level=source.max_ability_level, ability_level_counts=source.ability_level_counts,
        preferred_coach=new_coach, is_preferred_coach=source.is_preferred_coach,
        scheduling_locked=source.scheduling_locked,
        status=preview['moved']['status'],
        assignment_unpublished_until=None if changed else source.assignment_unpublished_until,
        **preview['moved']['fees'],
    )
    new.save(force_insert=True, recalculate_fees=False)
    new.rejected_coaches.set(source.rejected_coaches.all())
    Reservation.objects.filter(pk=source.pk).update(
        course_template=retained_template, course_type=retained_template.course_type, **preview['retained']['fees'],
    )
    moved_ids = [b.pk for b in moved]
    if Booking.objects.live().filter(reservation=source, pk__in=moved_ids).update(reservation=new) != len(moved_ids):
        raise SplitBlocked('stale_preview', '堂次已變更，拆組已回復')
    if _order_totals(group) != before_total:
        raise SplitBlocked('total_mismatch', '拆組前後訂單金額不一致，已回復')

    audit = {'source_reservation_id': source.pk, 'new_reservation_id': new.pk,
             'moved_booking_ids': moved_ids, 'retained_booking_ids': [b.pk for b in retained],
             'old_coach_id': old_id, 'new_coach_id': new.preferred_coach_id}
    audit_message = json.dumps(audit, ensure_ascii=False)
    record_order_revision(group, user=user, change_type='modify', previous_total=before_total['payment_amount'],
                          reason=f'依目前堂次拆組／代班 {audit_message}')
    LogEntry.objects.create(
        user=user, content_type=ContentType.objects.get_for_model(Reservation), object_id=str(new.pk),
        object_repr=f'訂單 {group.order_number} 預約 {new.pk}', action_flag=CHANGE,
        change_message=f'依目前堂次拆組／代班 {audit_message}',
    )
    return audit


@api_view(['POST'])
@permission_classes([IsTenantManager])
def order_group_split(request, client_code, order_id):
    denied = _require_admin_permission(request, 'order_edit')
    if denied:
        return denied
    SessionAuthentication().enforce_csrf(request)
    campus_ids = (None if getattr(request, 'selected_campus_id', None) is None
                  and (request.user.is_superuser or getattr(request, 'can_view_all_campuses', False))
                  else getattr(request, 'campus_ids', []))
    body = request.data if isinstance(request.data, dict) else {}
    kwargs = dict(tenant=request.tenant, user=request.user, order_id=order_id, campus_ids=campus_ids)
    try:
        if body.get('action') == 'preview' and type(body.get('reservation_id')) is int:
            data = preview_group_split(**kwargs, reservation_id=body['reservation_id'],
                                       selected_ids=body.get('booking_ids'), coach_id=body.get('coach_id'))
        elif body.get('action') == 'confirm' and body.get('confirmed') is True and isinstance(body.get('preview_token'), str):
            data = confirm_group_split(**kwargs, token=body['preview_token'])
        else:
            raise SplitBlocked('invalid_request', '請先預覽堂次，並明確確認拆組', 400)
    except SplitBlocked as exc:
        return Response({'code': exc.status, 'msg': str(exc), 'reason_code': exc.code}, status=exc.status)
    return Response({'code': 200, 'msg': '已拆組' if body['action'] == 'confirm' else '拆組預覽', 'data': data})
