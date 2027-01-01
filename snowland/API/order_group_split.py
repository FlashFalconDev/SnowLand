"""Admin-only, explicit split of current lessons. No automatic scheduling or pricing.

Per-lesson evidence is versioned with the shared reconciliation model.
"""
from copy import copy
import json

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from Client.models import Client
from Coach.models import Coach, PayrollLine
from Coach.payroll import (
    assistance_pay_rule, discipline_for, has_payroll_award, lesson_pay_rules, pay_rule_for, pay_rules_by_date,
    payroll_hours, _money,
)
from Coach.payroll_awards import assistance_service_date
from Coursekit.models import CourseTemplate
from booking.capacity import lock_booking_resources
from booking.group_split import (
    FEE_FIELDS, ORIGINAL_COACH_FEE_SHIFT, SplitBlocked, check_split_staffing, partition_lessons,
    plan_split_finances, shared_dates,
)
from booking.insurance_ledger_models import InsuranceLedgerEntry
from booking.lesson_member_origins import current_origins
from booking.one_time_charges import seed_allocations, split_allocations, store_allocations, unverified_merged_fees
from booking.split_history import SPLIT_AUDIT_PREFIX
from .group_split_origins import plan_split_origins, save_split_origins
from .admin_permissions import user_has_admin_permission
from .original_equipment_coverage import neutral_coverage_amendment
from booking.models import (
    Booking, CancellationRequest, CourseAlbumAsset, CourseEvaluation, EQUIPMENT_CHOICES, LessonMemberOrigin, MemberCourseDocumentRevision, MemberDetail, MemberWaiverSignature, OrderAmendment, OrderDiscountUsage, OrderRevision,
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
ACTIVE_STATUSES = ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation', 'form_filled')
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
        list(MemberDetail.all_objects.select_for_update().filter(reservation__group=group).order_by('pk'))
        list(Reservation.all_objects.select_for_update().filter(group=group).order_by('pk'))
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


def _verified_lesson_fee_amendment(amendment, source):
    from booking.lesson_coach_fees import SNAPSHOT_KEY

    before = {row['id']: row for row in amendment.before_snapshot.get('reservations', [])}
    after = {row['id']: row for row in amendment.revision.snapshot.get('reservations', [])}
    if before.keys() != after.keys() or source.pk not in before:
        return False
    if any(before[pk] != after[pk] for pk in before if pk != source.pk):
        return False
    old, new = before[source.pk], after[source.pk]
    group_fee_fields = {'coach_fee', 'payable', 'bookings'}
    if any(old.get(key) != new.get(key) for key in (old.keys() | new.keys()) - group_fee_fields):
        return False
    old_lessons = {row['id']: row for row in old.get('bookings', [])}
    new_lessons = {row['id']: row for row in new.get('bookings', [])}
    if not old_lessons or old_lessons.keys() != new_lessons.keys():
        return False
    changed = False
    previous_total = new_total = 0
    for pk, previous in old_lessons.items():
        current = new_lessons[pk]
        if any(previous.get(key) != current.get(key)
               for key in (previous.keys() | current.keys()) - {'fee_snapshot'}):
            return False
        old_fee, new_fee = previous['fee_snapshot'], current['fee_snapshot']
        if not all(isinstance(fee, dict) and type(fee.get('coach')) is int
                   and fee['coach'] >= 0 and fee.get('coach_fee_known') is not False
                   for fee in (old_fee, new_fee)):
            return False
        if old_fee != new_fee:
            decision = new_fee.get(SNAPSHOT_KEY)
            if not isinstance(decision, dict) or decision.get('source') != 'amendment':
                return False
            if any(old_fee.get(key) != new_fee.get(key) for key in
                   (old_fee.keys() | new_fee.keys()) - {'coach', 'coach_fee_known', SNAPSHOT_KEY}):
                return False
            changed = True
        previous_total += old_fee['coach']
        new_total += new_fee['coach']
    return (changed and previous_total == old['coach_fee'] and new_total == new['coach_fee']
            and new_total - previous_total == new['payable'] - old['payable'] == amendment.difference_amount)


def _has_unverified_amendments(group, source):
    # A completed source-reviewed addition is an order-level charge. Its
    # original amendment stays intact; plan_split_finances still has to prove
    # the full current charge can be partitioned without repricing.
    reviewed = LessonMemberOrigin.objects.filter(
        revision__group=group, revision__is_deleted=False,
        booking__reservation=source, booking__is_deleted=False,
        original_member__lesson_source__isnull=False,
        original_member__is_deleted=False, original_member__is_active=True,
    )
    for amendment in OrderAmendment.all_objects.filter(group=group).select_related('revision'):
        if (amendment.is_deleted or amendment.revision.is_deleted
                or amendment.status not in ('included_in_order', 'no_difference', 'settled')):
            return True
        if amendment.before_snapshot.get('lesson_coach_fee_adjustment') is True:
            if not _verified_lesson_fee_amendment(amendment, source):
                return True
            continue
        if amendment.difference_amount < 0:
            return True
        if neutral_coverage_amendment(amendment):
            continue
        added = set(reviewed.filter(revision=amendment.revision).values_list('booking_id', flat=True))
        if not added or amendment.is_resort_negotiated or amendment.before_snapshot.get('original_coach_fee_backfills'):
            return True
        # Keep the exception scoped to an addition in this reservation. A
        # combined amendment affecting other groups retains the original guard.
        before = {row['id']: row for row in amendment.before_snapshot.get('reservations', [])}
        after = {row['id']: row for row in amendment.revision.snapshot.get('reservations', [])}
        if before.keys() != after.keys() or source.pk not in before:
            return True
        if any(before[pk] != after[pk] for pk in before if pk != source.pk):
            return True
        old_lessons = {row['id']: row for row in before[source.pk]['bookings']}
        new_lessons = {row['id']: row for row in after[source.pk]['bookings']}
        if set(new_lessons) - set(old_lessons) != added or not old_lessons.keys() <= new_lessons.keys():
            return True
        fields = ('course_template_id', 'date', 'start_time', 'end_time')
        if any(old_lessons[pk].get(field) != new_lessons[pk].get(field) for pk in old_lessons for field in fields):
            return True
    return False


def _state_blockers(group, source, bookings):
    inactive = {
        'cancelled': '課程已取消，不能拆組。',
        'completed': '課程已完成，不能拆組。',
        'form_filled': '課程已填表單，不能拆組。',
    }
    if source.status in inactive:
        yield 'inactive_course', inactive[source.status]
    elif source.status not in (*ACTIVE_STATUSES, *UNSCHEDULED_STATUSES):
        yield 'inactive_course', '目前課程狀態不能拆組。'
    if source.pk in _started_reservation_ids(group):
        yield 'started_course', '已有堂次開始上課，不能拆組。'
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
    if PayrollLine.all_objects.filter(booking__reservation=source).exists() or PayrollLine.all_objects.filter(
            booking__reservation__group=group, line_type='referral').exists():
        yield 'payroll_source_required', '已有薪資或介紹人，需核對薪資計算歸屬'
    if OrderDiscountUsage.objects.filter(reservation=source).exists():
        yield 'discount_usage_required', '已有折扣使用紀錄，請在訂單明細核對折扣歸屬後交財務處理。'
    if _has_unverified_amendments(group, source):
        yield 'amendment_source_required', '已有未核實歸屬的改單紀錄，請在訂單明細查歷史版本及「差額回報與核對」。'
    if CancellationRequest.all_objects.filter(group=group).exists():
        yield 'cancellation_source_required', '已有取消帳務，請在訂單明細的取消／退款紀錄核對。'
    if (group.payments.live().filter(status='expired').exists()
            or group.payments.live().filter(status='unpaid', expires_at__lte=timezone.now()).exists()):
        yield 'payment_history', '有過期付款紀錄，請先核對訂單的付款狀態。'
    if group.payments.live().filter(status='refunded').exists():
        yield 'refund_history', '有退款付款紀錄，請先核對訂單的退款狀態。'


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


def _plan(group, source, bookings, selected_ids, requested_coach_id, allocation, *, include_candidates, user):
    retained, moved = partition_lessons(bookings, selected_ids)
    old_id = source.preferred_coach_id
    new_id = requested_coach_id if requested_coach_id is not None else old_id
    if requested_coach_id is not None and (type(requested_coach_id) is not int or requested_coach_id <= 0):
        raise SplitBlocked('invalid_coach', '教練編號格式錯誤', 400)
    blockers = dict(_state_blockers(group, source, bookings))
    if missing := unverified_merged_fees(source, bookings):
        blockers['legacy_merge_charge_source_required'] = (
            f'訂單 {group.order_number} 的舊併組缺少可核實的{"、".join(missing)}，或拆前只發過一筆薪資。'
            '請到訂單明細的歷史版本與「差額回報與核對」查原收費及原組別後，再處理拆組。'
        )
    try:
        check_split_staffing(retained, moved, old_id, new_id)
    except SplitBlocked as exc:
        blockers[exc.code] = str(exc)
    origins = None
    try:
        origins = plan_split_origins(group, source, bookings, moved)
    except SplitBlocked as exc:
        blockers[exc.code] = str(exc)
    if origins and origins['members'] and not user_has_admin_permission(user, 'insurance_records', group.client):
        blockers['participant_permission'] = '拆分既有學員須有核對學員資料的權限'
    if new_id != old_id and CourseEvaluation.all_objects.filter(booking__in=moved).exists():
        blockers['document_source_required'] = '已有評量的堂次不能更換教練，須保留原評量歸屬'
    sibling_bookings = Booking.objects.live().filter(
        reservation__group=group, date__in={b.date for b in moved},
    ).exclude(reservation=source).exclude(reservation__status__in=('cancelled', 'deleted'))
    if new_id != old_id and sibling_bookings.exclude(pk__in=current_origins().filter(revision__group=group).values('booking_id')).exists():
        blockers['sibling_source_required'] = '同日另有課程且缺少可核實來源'

    from .order_amendments import _amendment_import_flags, _assistance_fee_included
    imported, _ = _amendment_import_flags(group)
    bundled = all(row.fee_snapshot is None or isinstance(row.fee_snapshot, dict) for row in bookings) and (
        _assistance_fee_included(source, bookings, imported)
    )
    finances = plan_split_finances(source, retained, moved, allocation, imported=imported, bundled_equipment=bundled)
    prices = finances.prices
    blockers.update(finances.blockers)
    if finances.allocation['equipment_booking_id'] and source.equipment_assistance_time_slot_id:
        from booking.api_views import resolve_equipment_assistance_time_slot
        row = next(row for row in bookings if row.pk == finances.allocation['equipment_booking_id'])
        template = row.course_template or source.course_template
        if template and source.equipment == 'purchaseAssistanceTime':
            try:
                resolve_equipment_assistance_time_slot(
                    source.resort, source.equipment, source.equipment_assistance_time_slot_id,
                    template.duration_hours, row.start_time, template.pk,
                )
            except ValueError:
                blockers['equipment_time'] = '原裝備協助時段不適用於所選堂次，請改選或在訂單明細核對原時段。'
    if (source.is_preferred_coach or source.coach_fee or any(finances.allocation['coach_fees'].values())) and new_id != old_id:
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

    payroll, payroll_basis = {}, []
    if prices and source.course_template_id and 'invalid_course' not in blockers and (new_id == old_id or new_coach):
        try:
            payroll, payroll_basis = _check_payroll_partition(
                group, source, retained, moved, finances, new_coach,
            )
        except SplitBlocked as exc:
            blockers[exc.code] = str(exc)
    new_status = source.status
    if new_id != old_id and new_coach is not None:
        new_status = 'pending_coach_confirmation' if new_coach.availability_status == 'passive' else 'manually_assigned'
    correctable = {'equipment_allocation_required', 'addon_allocation_required', 'allocation_reference_required',
                   'coach_fee_source_required', 'bundled_equipment', 'equipment_time'}
    requires_inputs = not (blockers.keys() - correctable)
    if not requires_inputs:
        for code in ('equipment_allocation_required', 'addon_allocation_required', 'allocation_reference_required'):
            blockers.pop(code, None)
    equipment_labels = [
        dict(EQUIPMENT_CHOICES).get(service['equipment'], '') for service in finances.equipment
    ] if prices else ['', '']
    preview = {
        'reservation_id': source.pk,
        'number_of_people': source.number_of_people,
        'before': {'coach_id': old_id, 'coach_name': old_coach.name if old_coach else '', 'status': source.status,
                   'lessons': [_lesson_payload(b, source) for b in bookings],
                   'fees': {field: getattr(source, field) for field in FEE_FIELDS}},
        'retained': {'coach_id': old_id, 'coach_name': old_coach.name if old_coach else '', 'status': source.status,
                     'lessons': [_lesson_payload(b, source) for b in retained], 'fees': prices[0] if prices else None,
                     'equipment_label': equipment_labels[0]},
        'moved': {'coach_id': new_id, 'coach_name': new_coach.name if new_coach else '', 'status': new_status,
                  'lessons': [_lesson_payload(b, source) for b in moved], 'fees': prices[1] if prices else None,
                  'equipment_label': equipment_labels[1]},
        'order_totals': _order_totals(group),
        'allocation_requirements': finances.requirements if requires_inputs else None,
        'allocation': {key: value for key, value in finances.allocation.items() if key != 'reference'},
        'original_coach_fees': [
            sum(((finances.snapshots.get(row.pk, row.fee_snapshot).get('coach') or 0)
                 + finances.snapshots.get(row.pk, row.fee_snapshot).get(ORIGINAL_COACH_FEE_SHIFT, 0)) for row in rows)
            for rows in (retained, moved)
        ] if prices else None,
        'payments': list(group.payments.live().order_by('pk').values('id', 'status', 'expires_at')),
        'blockers': [{'code': code, 'message': message} for code, message in blockers.items()],
        'candidate_coaches': candidates,
        'can_confirm': not blockers,
        'restore_available': bool(origins and origins['restore_id']),
        'restore_reservation_id': origins['restore_id'] if origins else None,
        'origins': [{'booking_id': booking, 'logical_member_id': logical, 'original_member_id': original,
                     'original_reservation_id': original_group} for booking, logical, original, original_group, _ in origins['rows']]
                    if origins and 'participant_permission' not in blockers else [],
    }
    return preview, retained, moved, new_coach, origins, finances, payroll, payroll_basis


def _fingerprint(group, source, preview, payroll_basis):
    # Hash (never send) financial payloads and state. A change to the order,
    # including one outside this reservation, invalidates the confirmation.
    state = {
        'preview': {key: value for key, value in preview.items() if key != 'candidate_coaches'},
        'payroll_basis': payroll_basis,
        'group': ReservationGroup.objects.filter(pk=group.pk).values().get(),
        'reservations': list(group.reservations.live().order_by('pk').values()),
        'bookings': list(Booking.objects.live().filter(reservation__group=group).order_by('pk').values()),
        'rejected_coaches': list(source.rejected_coaches.order_by('pk').values_list('pk', flat=True)),
        'payments': list(group.payments.live().order_by('pk').values()),
        'amendments': list(OrderAmendment.all_objects.filter(group=group).order_by('pk').values()),
        'members': list(MemberDetail.all_objects.filter(reservation__group=group).order_by('pk').values()),
        'origins': list(current_origins().filter(revision__group=group).order_by('pk').values()),
        'signatures': list(MemberWaiverSignature.objects.filter(member__reservation__group=group).order_by('pk').values()),
        'documents': list(MemberCourseDocumentRevision.all_objects.filter(member__reservation__group=group).order_by('pk').values()),
        'ledger': list(InsuranceLedgerEntry.objects.filter(order_id=group.pk).order_by('pk').values()),
        'evaluations': list(CourseEvaluation.all_objects.filter(booking__reservation__group=group).order_by('pk').values()),
        'assets': list(CourseAlbumAsset.objects.filter(booking__reservation__group=group).order_by('pk').values_list('pk', 'booking_id', 'tagged_members')),

        'last_revision': OrderRevision.all_objects.filter(group=group).order_by('-version').values_list('version', flat=True).first(),
    }
    return salted_hmac(SALT, json.dumps(state, cls=DjangoJSONEncoder, sort_keys=True), algorithm='sha256').hexdigest()


def preview_group_split(*, tenant, user, order_id, reservation_id, selected_ids, coach_id=None, allocation=None, campus_ids=None):
    if isinstance(allocation, dict) and 'coach_fees' in allocation and not user_has_admin_permission(user, 'order_payments', tenant):
        raise SplitBlocked('fee_backfill_permission', '補登原指定費需要「對帳與差額」權限。', 403)
    group, source, bookings = _load(tenant, order_id, reservation_id, campus_ids)
    preview, _, moved, _, _, finances, _, payroll_basis = _plan(
        group, source, bookings, selected_ids, coach_id, allocation if allocation is not None else {},
        include_candidates=True, user=user,
    )
    if preview['can_confirm']:
        preview['preview_token'] = signing.dumps({
            'tenant': tenant.pk, 'user': user.pk, 'order': order_id, 'reservation': source.pk,
            'bookings': [b.pk for b in moved], 'coach': coach_id,
            'allocation': {key: value for key, value in finances.allocation.items()
                           if key != 'coach_fees' or (allocation is not None and key in allocation)},
            'fingerprint': _fingerprint(group, source, preview, payroll_basis),
        }, salt=SALT)
    from .fee_backfill_mask import backfill_scope, can_view_fee_backfill, is_backfilled
    if not can_view_fee_backfill(user, tenant):
        if finances.requirements['unknown_coach_booking_ids']:
            preview['allocation_requirements'] = None
            preview['blockers'] = [row for row in preview['blockers'] if row['code'] != 'coach_fee_source_required']
            preview['blockers'].append({'code': 'coach_fee_source_required',
                                        'message': '原指定費未記錄，請由具「對帳與差額」權限的人員核對。'})
        if is_backfilled(backfill_scope(group), source.pk, [row.pk for row in bookings]):
            preview['original_coach_fees'] = None
            for part in ('before', 'retained', 'moved'):
                if preview[part]['fees']:
                    preview[part]['fees'].update(course_fee=None, coach_fee=None)
            preview['order_totals'].update(course_fee=None, coach_fee=None)
    return preview


def _representative(source, bookings):
    # A missing per-lesson template already falls back to the original
    # representative. Keep that same effective template in both partitions.
    if any(b.course_template_id is None for b in bookings):
        return source.course_template
    from booking.api_views import representative_course_template
    return representative_course_template([b.course_template for b in bookings])


def _first_award_amount(kind, rules):
    if kind == 'specified':
        return next((rule.specified_fee for rule in rules if rule.specified_fee > 0), 0)
    return next((_money(rule.hourly_rate * rule.assistance_hour_factor) for rule in rules
                 if rule.assistance_hour_factor > 0), 0)


def _check_payroll_partition(group, source, retained, moved, finances, new_coach):
    """Keep the charge identities while allowing regular reassignment to the new coach."""
    def block(message):
        raise SplitBlocked('payroll_source_required', message)

    def assistance_rules(rows, coach):
        dated = [(row, assistance_service_date(row.date, slot)) for row in rows]
        try:
            return [rule for (_, day), matched in pay_rules_by_date(dated, coach).items()
                    if (rule := assistance_pay_rule(matched, coach, day)) is not None]
        except ValueError as exc:
            block(str(exc))

    prices = finances.prices
    ordered = sorted(retained + moved, key=lambda row: (row.date, row.start_time, row.pk))
    basis = []
    proposed_rules = {}
    proposed_rows = {}
    for bookings, coach in zip((retained, moved), (source.preferred_coach, new_coach)):
        proposed = copy(source)
        proposed.course_template = _representative(source, bookings)
        proposed.course_type = proposed.course_template.course_type
        proposed.preferred_coach = coach
        for booking in bookings:
            candidate = copy(booking)
            candidate.reservation = proposed
            if payroll_hours(candidate) != payroll_hours(booking):
                block('拆組會改變既有薪資時數，請先在薪資規則核對。')
            if not coach or not any(has_payroll_award(source, kind) for kind in ('specified', 'assistance')):
                continue
            try:
                rule = pay_rule_for(candidate, discipline_for(candidate))
            except ValueError:
                rule = None
            proposed_rules[booking.pk] = rule
            proposed_rows[booking.pk] = candidate
            if rule:
                basis.append((booking.pk, rule.pk, rule.specified_fee, rule.hourly_rate, rule.assistance_hour_factor))

    equipment_booking_id = finances.allocation['equipment_booking_id']
    payroll = split_allocations(seed_allocations(source, ordered, equipment_booking_id=equipment_booking_id))
    compare_awards = (new_coach and source.preferred_coach_id == new_coach.pk and proposed_rules
                      and all(row.one_time_charge_allocations is None for row in ordered))
    slot = source.equipment_assistance_time_slot
    reanchored_assistance = slot and equipment_booking_id not in (None, ordered[0].pk)
    original_assistance_rules = []
    if reanchored_assistance and source.preferred_coach_id:
        original_assistance_rules = assistance_rules(ordered[:1], source.preferred_coach)
    if compare_awards:
        released = lesson_pay_rules(ordered, new_coach)
        if all(rule is not None and not isinstance(rule, ValueError) for rule in released.values()):
            for kind, label in (('specified', '指定費'), ('assistance', '裝備協助')):
                if not has_payroll_award(source, kind) or (kind == 'assistance' and not reanchored_assistance):
                    continue
                candidates = [row for row in ordered if any(
                    entry['kind'] == kind and (kind == 'specified' or 'service' in entry) for entry in payroll[row.pk]
                )]
                if kind == 'specified' and candidates:
                    owner_group = retained if candidates[0] in retained else moved
                    candidates = [row for row in candidates if row in owner_group]
                released_rules = list(released.values())
                rules = [proposed_rules[row.pk] for row in candidates]
                if kind == 'assistance' and slot:
                    released_rules = original_assistance_rules
                    rules = assistance_rules([proposed_rows[row.pk] for row in candidates], new_coach)
                before = _first_award_amount(kind, released_rules)
                if any(rule is None for rule in rules) or before != _first_award_amount(kind, rules):
                    solution = '若跨薪資規則生效日，把協助改掛在改薪前的堂次就能拆。' if kind == 'assistance' else ''
                    block(f'訂單 {group.order_number} 的{label}薪資在拆組前後不一致。請先核對原堂次與薪資規則後再拆組。{solution}')
                basis.append(('released_award', kind, before))
    if group.referral_user_id:
        referrer = Coach.objects.filter(client=group.client, user_id=group.referral_user_id, user__is_active=True).first()
        if not referrer or group.payments.live().filter(DataJSON__has_key='import_source').exists():
            block('介紹人或匯入帳務缺少可核實的薪資來源')
        try:
            firsts = [ordered[0], retained[0], moved[0]]
            rules = [pay_rule_for(row, discipline_for(row), coach=referrer) for row in firsts]
        except ValueError as exc:
            block(str(exc))
        if any(rule is None or not 0 <= rule.referral_percent <= 100 for rule in rules):
            block('介紹人薪資比例不足，無法核對拆組後單次發放')
        before = _money(source.course_fee * rules[0].referral_percent / 100)
        after = sum(_money(part['course_fee'] * rule.referral_percent / 100) for part, rule in zip(prices, rules[1:]))
        if before != after:
            block('拆分會改變介紹費金額或四捨五入結果，需先核對')
        basis.append(('referral', [(rule.pk, rule.referral_percent) for rule in rules], before, after))
    return payroll, basis


@transaction.atomic
def confirm_group_split(*, tenant, user, order_id, token, campus_ids=None):
    try:
        payload = signing.loads(token, salt=SALT, max_age=PREVIEW_SECONDS)
    except (signing.BadSignature, TypeError):
        raise SplitBlocked('stale_preview', '預覽已過期或無效，請手動重新預覽')
    if (payload['tenant'], payload['user'], payload['order']) != (tenant.pk, user.pk, order_id):
        raise SplitBlocked('stale_preview', '預覽不屬於此操作人或訂單，請重新預覽')
    if 'coach_fees' in payload.get('allocation', {}) and not user_has_admin_permission(user, 'order_payments', tenant):
        raise SplitBlocked('fee_backfill_permission', '補登原指定費需要「對帳與差額」權限。', 403)

    group, source, bookings = _load(tenant, order_id, payload['reservation'], campus_ids, lock=True)
    lock_booking_resources(
        template_ids={b.course_template_id or source.course_template_id for b in bookings} - {None},
        coach_ids={source.preferred_coach_id, payload['coach']} - {None},
    )
    try:
        preview, retained, moved, new_coach, origins, finances, payroll, payroll_basis = _plan(
            group, source, bookings, payload['bookings'], payload['coach'], payload.get('allocation', {}),
            include_candidates=False, user=user,
        )
    except SplitBlocked:
        raise SplitBlocked('stale_preview', '堂次已變更，請手動重新預覽')
    if not preview['can_confirm']:
        blocker = preview['blockers'][0]
        raise SplitBlocked(blocker['code'], blocker['message'])
    if payload['fingerprint'] != _fingerprint(group, source, preview, payroll_basis):
        raise SplitBlocked('stale_preview', '訂單或教練已變更，請手動重新預覽')

    before_total = preview['order_totals']
    before_payments = list(group.payments.live().order_by('pk').values())
    retained_template, moved_template = _representative(source, retained), _representative(source, moved)
    old_id = source.preferred_coach_id
    changed = preview['moved']['coach_id'] != old_id
    new_values = dict(
        group=group, resort=source.resort, language=source.language, number_of_people=source.number_of_people,
        billing_resort_id=source.billing_resort_id, billing_resort_fixed=source.billing_resort_fixed,
        course_template=moved_template, course_type=moved_template.course_type,
        max_ability_level=source.max_ability_level, ability_level_counts=source.ability_level_counts,
        preferred_coach=new_coach, is_preferred_coach=source.is_preferred_coach,
        scheduling_locked=source.scheduling_locked,
        status=preview['moved']['status'],
        assignment_unpublished_until=None if changed else source.assignment_unpublished_until,
        **finances.equipment[1],
        **preview['moved']['fees'],
    )
    if origins['restore_id']:
        new = Reservation.all_objects.get(pk=origins['restore_id'], group=group)
        for field, value in new_values.items():
            setattr(new, field, value)
        new.is_deleted = False
        new.deleted_at = None
        new.deleted_by = None
        new.save(recalculate_fees=False)
    else:
        new = Reservation(**new_values)
        new.save(force_insert=True, recalculate_fees=False)
    new.rejected_coaches.set(source.rejected_coaches.all())
    Reservation.objects.filter(pk=source.pk).update(
        course_template=retained_template, course_type=retained_template.course_type,
        **finances.equipment[0], **preview['retained']['fees'],
    )
    moved_ids = [b.pk for b in moved]
    if Booking.objects.live().filter(reservation=source, pk__in=moved_ids).update(reservation=new) != len(moved_ids):
        raise SplitBlocked('stale_preview', '堂次已變更，拆組已回復')
    for booking_id, snapshot in finances.snapshots.items():
        Booking.objects.live().filter(reservation__in=(source, new), pk=booking_id).update(fee_snapshot=snapshot)
    if _order_totals(group) != before_total or list(group.payments.live().order_by('pk').values()) != before_payments:
        raise SplitBlocked('total_mismatch', '拆組前後訂單金額不一致，已回復')

    audit = {'restored_original_group': bool(origins['restore_id']), 'source_reservation_id': source.pk, 'new_reservation_id': new.pk,
             'moved_booking_ids': moved_ids, 'retained_booking_ids': [b.pk for b in retained],
             'old_coach_id': old_id, 'new_coach_id': new.preferred_coach_id}
    audit_message = json.dumps(audit, ensure_ascii=False)
    store_allocations(retained + moved, payroll, record_empty=True)
    metadata = {}
    if any(finances.allocation.values()):
        metadata['split_allocation'] = {key: value for key, value in finances.allocation.items() if key != 'reference'}
    revision = record_order_revision(group, user=user, change_type='modify', previous_total=before_total['payment_amount'],
                          reason=f'{SPLIT_AUDIT_PREFIX}{audit_message}', import_metadata=metadata)
    save_split_origins(origins, source, new, retained, moved, revision)
    LogEntry.objects.create(
        user=user, content_type=ContentType.objects.get_for_model(Reservation), object_id=str(new.pk),
        object_repr=f'訂單 {group.order_number} 預約 {new.pk}', action_flag=CHANGE,
        change_message=f'{SPLIT_AUDIT_PREFIX}{audit_message}'
                       + (f'，核對依據：{finances.allocation["reference"]}' if finances.allocation['reference'] else ''),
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
                                       selected_ids=body.get('booking_ids'), coach_id=body.get('coach_id'),
                                       allocation=body.get('allocation'))
        elif body.get('action') == 'confirm' and body.get('confirmed') is True and isinstance(body.get('preview_token'), str):
            data = confirm_group_split(**kwargs, token=body['preview_token'])
        else:
            raise SplitBlocked('invalid_request', '請先預覽堂次，並明確確認拆組', 400)
    except SplitBlocked as exc:
        return Response({'code': exc.status, 'msg': str(exc), 'reason_code': exc.code}, status=exc.status)
    return Response({'code': 200, 'msg': '已拆組' if body['action'] == 'confirm' else '拆組預覽', 'data': data})
