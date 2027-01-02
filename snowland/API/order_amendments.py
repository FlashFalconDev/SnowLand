"""Read-only order-change quotes. Applying/settling an amendment is a separate workflow."""
import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from types import SimpleNamespace

from django.core import signing
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from Coach.employment import is_employed_on, outside_employment_message
from Coach.models import Coach
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate, DiscountCode, SeasonSetting
from booking.discount_dates import HNY_CODE, HNY_ORDER_DATE_RANGES, any_lesson_date_is_eligible, lesson_dates_are_eligible
from Resorts.models import EquipmentPricingTier, ResortFee
from booking.assessment import UNSUBMITTED_COACH_DRAFT
from booking.capacity import Slot, booking_slot, reschedule_capacity_conflicts
from booking.closures import active_booking_closures, closed_slot_message, matching_booking_closure
from booking.models import Booking, EQUIPMENT_CHOICES, MemberDetail, OrderAmendment, Payment
from booking.course_documents import INSURANCE_RECHECK_STATUSES
from booking.operations import order_snapshot, outstanding_amendments
from booking.lesson_coach_fees import OVERRIDE_MODES as LESSON_FEE_MODES
from booking.split_history import (
    SPLIT_AMENDMENT_MESSAGE, changes_split_purchase, has_paid_assistance, split_family, was_manually_split,
)
from .admin_permissions import can_negotiate_resort_difference
from .manual_notifications import NotificationConflict
from .original_equipment_coverage import COVERAGE, coverage_available, coverage_block_reason, covered_lesson, covered_lessons
from .order_amendment_coach_conflicts import (
    AmendmentCoachConflict, coach_interval_conflicts, course_slot, lesson_conflict,
)
from .order_amendment_breakdown import price_breakdown
from .reconciled_lesson_additions import source_options, validate_lesson_additions
from .order_amendment_resorts import (
    check_destination_slots, choose_move_coach, has_location_addons, move_block_reason,
    move_resorts, move_templates, payment_resort_review, vehicle_review,
)


_SHARED_READS = ContextVar('amendment_shared_reads', default=None)


@contextmanager
def shared_quote_reads():
    """Within one read-only request, repeated quotes read settings, prices and the roster once.

    Only the option-prices endpoint turns this on, inside a single request; nothing is kept afterwards, so no
    other request or tenant can see it. Quotes never write, so what is read stays valid for the whole request.
    """
    if _SHARED_READS.get() is not None:
        yield
        return
    token = _SHARED_READS.set({})
    try:
        yield
    finally:
        _SHARED_READS.reset(token)


def _shared(key, load):
    cache = _SHARED_READS.get()
    if cache is None:
        return load()
    if key not in cache:
        cache[key] = load()
    return cache[key]


class StrictInput(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data,dict) or set(data)-set(self.fields):
            raise serializers.ValidationError({'non_field_errors':['修改資料包含不支援的欄位或格式']})
        return super().to_internal_value(data)


class WholeNumber(serializers.IntegerField):
    def to_internal_value(self,value):
        if type(value) is not int and not (isinstance(value,str) and re.fullmatch(r'\d+',value.strip())):
            self.fail('invalid')
        return super().to_internal_value(value)


class LessonCoachFeeInput(StrictInput):
    mode = serializers.ChoiceField(choices=LESSON_FEE_MODES)
    reason = serializers.CharField(max_length=1000, required=False)

    def validate(self, attrs):
        if attrs['mode'] != 'inherit' and not attrs.get('reason'):
            raise serializers.ValidationError({'reason': '請填寫逐堂指定費調整原因'})
        return attrs


class AmendmentCourseInput(StrictInput):
    booking_id=WholeNumber(min_value=1,required=False,allow_null=True)
    template_id=WholeNumber(min_value=1)
    date=serializers.DateField()
    start_time=serializers.TimeField()
    end_time=serializers.TimeField()
    source_origin_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False)
    coach_fee_override = LessonCoachFeeInput(required=False)


class NegotiatedDifferenceInput(StrictInput):
    amount = serializers.IntegerField(
        min_value=-2147483648, max_value=2147483647,
        error_messages={
            'required': '請填寫協商金額', 'null': '請填寫協商金額',
            'min_value': '協商金額超出可記錄範圍', 'max_value': '協商金額超出可記錄範圍',
        },
    )
    reason = serializers.CharField(
        max_length=1000, trim_whitespace=False,
        error_messages={'required': '請填寫協商原因', 'null': '請填寫協商原因',
                        'max_length': '協商原因須為 1000 字以內'},
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            if 'amount' in data and data['amount'] is not None and type(data['amount']) is not int:
                raise serializers.ValidationError({'amount': '協商金額須為台幣整數'})
            if 'reason' in data and (not isinstance(data['reason'], str) or not data['reason'].strip()):
                raise serializers.ValidationError({'reason': '請填寫協商原因'})
        return super().to_internal_value(data)


class OriginalCoachFeeInput(StrictInput):
    amount = WholeNumber(min_value=0, max_value=2147483647)
    reason = serializers.CharField(max_length=1000)

    def to_internal_value(self, data):
        if isinstance(data, dict) and 'reason' in data and not isinstance(data['reason'], str):
            raise serializers.ValidationError({'reason': '請填寫原單或收款憑據及核對理由'})
        return super().to_internal_value(data)


class OriginalEquipmentCoverageInput(StrictInput):
    booking_id = WholeNumber(min_value=1)
    slot_id = WholeNumber(min_value=1)
    reference = serializers.CharField(max_length=250)
    reason = serializers.CharField(max_length=1000)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            for field in ('reference', 'reason'):
                if field in data and not isinstance(data[field], str):
                    raise serializers.ValidationError({field: '請填寫原單憑據與核對理由'})
        return super().to_internal_value(data)


class AmendmentItemInput(StrictInput):
    reservation_id=WholeNumber(min_value=1)
    resort_id=WholeNumber(min_value=1,required=False)
    reprice_resort=serializers.BooleanField(required=False)
    negotiated_difference = NegotiatedDifferenceInput(required=False, error_messages={'null': '請填寫協商金額與原因'})
    number_of_people=WholeNumber(min_value=1,required=False)
    language=serializers.ChoiceField(choices=['zh','en','yue'],required=False)
    equipment=serializers.ChoiceField(choices=[key for key,_ in EQUIPMENT_CHOICES],allow_null=True,required=False)
    equipment_assistance_time_slot_id=WholeNumber(min_value=1,allow_null=True,required=False)
    is_preferred_coach=serializers.BooleanField(required=False)
    preferred_coach_id=WholeNumber(min_value=1,allow_null=True,required=False)
    replacement_coach_id=WholeNumber(min_value=1,required=False)
    reprice_coach_fee=serializers.BooleanField(required=False)
    charge_original_zero_coach_fee=serializers.BooleanField(required=False)
    original_coach_fee = OriginalCoachFeeInput(required=False)
    original_equipment_coverage = OriginalEquipmentCoverageInput(required=False)
    discount_amount=WholeNumber(min_value=0,required=False)
    retained_member_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False,allow_empty=True)
    ability_level_counts=serializers.DictField(child=WholeNumber(min_value=0),required=False)
    removed_booking_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False,max_length=100)
    lesson_source_token=serializers.CharField(required=False,max_length=4000)
    courses=AmendmentCourseInput(many=True,allow_empty=False,max_length=100)


class AmendmentQuoteInput(StrictInput):
    changes=AmendmentItemInput(many=True,allow_empty=False,max_length=50)


def require_amendment_fee_permissions(request, data):
    changes = data.get('changes') if isinstance(data, dict) else None
    if not isinstance(changes, list):
        return
    if has_lesson_fee_input(changes):
        from .admin_views import _is_headquarters
        if not (_is_headquarters(request) and can_negotiate_resort_difference(request.user, request.tenant)):
            raise PermissionDenied('逐堂指定費須由具「修改與排課」及「對帳與差額」權限的總部人員調整')
    for field, label in (('negotiated_difference', '手動協商差額'), ('original_coach_fee', '補登原指定費'),
                         (COVERAGE, '核對原加購已含裝備協助')):
        if any(isinstance(change, dict) and field in change for change in changes):
            if not can_negotiate_resort_difference(request.user, request.tenant):
                raise PermissionDenied(f'{label}需要「修改與排課」及「對帳與差額」權限')
    if any(isinstance(change, dict) and change.get('charge_original_zero_coach_fee') for change in changes):
        if not can_negotiate_resort_difference(request.user, request.tenant):
            raise PermissionDenied('加收原零元指定費需要「修改與排課」及「對帳與差額」權限')


def has_lesson_fee_input(changes):
    return any(
        isinstance(change, dict) and isinstance(change.get('courses'), list)
        and any(isinstance(course, dict) and 'coach_fee_override' in course for course in change['courses'])
        for change in changes
    )


def _apply_lesson_coach_fee_overrides(group, reservation, actor, courses, templates, existing, *,
                                      imported, coach):
    from booking.lesson_coach_fees import (
        SNAPSHOT_KEY, fee_decision, lesson_coach_fee, policy_for, recorded_lesson_fees,
    )

    if policy_for(group.client) is None:
        _fail('此學校尚未啟用逐堂指定費設定')
    recorded = recorded_lesson_fees(reservation, existing.values(), imported=imported)
    if recorded is None:
        _fail('缺少可核對的逐堂原始費用，請先核對原單')
    total = reservation.coach_fee
    for course, template in zip(courses, templates):
        decision = course.get('coach_fee_override')
        if not decision or decision['mode'] == 'inherit':
            continue
        original = existing[course['booking_id']]
        if not _can_remove_booking(original, timezone.localtime()):
            _fail('已開課、已有評量或薪資紀錄的堂次不能調整指定費')
        mode = decision['mode']
        if mode == 'charge':
            _configured_addons(reservation.resort, coach, template, reservation.number_of_people, None)
        fee = lesson_coach_fee(resort=reservation.resort, template=template, coach=coach, mode=mode)
        snapshot = recorded[original.pk]
        course['fee_snapshot'] = {
            **snapshot, 'coach': fee, 'coach_fee_known': True,
            SNAPSHOT_KEY: fee_decision(mode, source='amendment', actor_id=actor.pk, reason=decision['reason']),
        }
        total += fee - snapshot['coach']
    return {'previous_fee': reservation.coach_fee, 'new_fee': total,
            'difference_amount': total - reservation.coach_fee}


def split_purchase_locked(group):
    return _shared(('manual-split', group.pk), lambda: was_manually_split(group))


def validate_split_amendment(group, changes, reservations):
    if any(COVERAGE in change or changes_split_purchase(change, reservations[change['reservation_id']])
           for change in changes if change['reservation_id'] in reservations
           ) and split_purchase_locked(group):
        raise NotificationConflict(SPLIT_AMENDMENT_MESSAGE)


def _seconds(start,end):
    return (datetime.combine(date.min,end)-datetime.combine(date.min,start)).total_seconds()


def _editor_time(value):
    return value.isoformat(timespec='auto' if value.second or value.microsecond else 'minutes')


def _fail(message):
    raise serializers.ValidationError({'changes':message})


_RESORT_PRESERVE_CONFLICT = '保價換雪場時不可同時變更計價條件。請拆成兩次改單，或勾選「依目標雪場另計差額」。'
_RESORT_NEGOTIATED_CONFLICT = '手動協商差額僅適用單純換雪場，不能同時變更其他課程條件。'


def negotiated_difference_block_reason(group, payment):
    if not payment or payment.status != 'paid':
        return '手動協商差額僅適用已付款訂單。'
    if (group.currency_snapshot or {}).get('currency', 'TWD') != 'TWD':
        return '手動協商差額僅適用台幣訂單。'
    return ''


def _can_remove_booking(booking, now):
    return ((booking.date, booking.start_time) > (now.date(), now.time())
        and not booking.evaluations.exclude(UNSUBMITTED_COACH_DRAFT).exists() and not booking.payroll_lines.exists())


def _configured_addons(resort,coach,template,people,equipment, *, preserve_coach_fee=False):
    from booking.api_views import _resolve_coach_price_level, _resolve_template_coach_price_level
    level=_resolve_coach_price_level(coach,template.course_type) if coach else _resolve_template_coach_price_level(template,template.course_type)
    if level and not preserve_coach_fee:
        fee={'director':'coach_director','Lv2':'coach_lv2'}.get(level,'coach_general')
        if not ResortFee.objects.filter(resort=resort,fee_type=fee,is_active=True).exists():
            _fail('請先在雪場費用設定指定教練費，不能以未設定的預設金額修改訂單')
    if equipment=='purchaseAssistanceTime':
        tier=EquipmentPricingTier.objects.filter(resort=resort,is_active=True,min_people__lte=people,max_people__gte=people).exists()
        legacy='equipment_1to3' if people<=3 else 'equipment_4to6' if people<=6 else ''
        if not tier and not ResortFee.objects.filter(resort=resort,fee_type=legacy,is_active=True).exists():
            _fail('請先設定這個人數的裝備協助費用，不能套用寫死的預設金額')


def _lesson_fee(resort, template, people, day):
    pricing = CoursePricing.objects.filter(resort=resort, templates=template, is_active=True).first()
    if not pricing:
        _fail('找不到這個雪場與課程的有效定價，請先在課程定價設定')
    try:
        return int(pricing.calculate_price(people, SeasonSetting.get_season_type_for_date(day) == 'peak',
                                           billing_mode=template.billing_mode))
    except ValueError as error:
        _fail(str(error))


def _same_template_coach_fee(resort, previous, template, people, *, coach, language):
    from booking.api_views import compute_addon_fees_authoritative

    if previous == template:
        return True
    fees = []
    try:
        for candidate in (previous, template):
            _configured_addons(resort, coach, candidate, people, None)
            coach_fee, _, _ = compute_addon_fees_authoritative(
                resort=resort, coach=coach, course_type=candidate.course_type, language=language,
                equipment_value=None, people_count=people, bookings_count=1, course_template=candidate,
            )
            fees.append(coach_fee)
    except Exception:
        # A failed comparison must not replace the standard quote or its error.
        return False
    return fees[0] == fees[1]


def _price_neutral_template(resort, previous, template, people, day, *, coach, language):
    if previous is None or (previous.duration_hours, previous.billing_mode) != (template.duration_hours, template.billing_mode):
        return False
    try:
        same_lesson_fee = _lesson_fee(resort, previous, people, day) == _lesson_fee(resort, template, people, day)
    except Exception:
        # Let standard repricing report any error that applies to the new template.
        return False
    return same_lesson_fee and _same_template_coach_fee(resort, previous, template, people, coach=coach, language=language)


def booking_schedule_changed(course, booking, reservation_template_id):
    return (course['template_id'], course['date'], course['start_time'], course['end_time']) != (
        booking.course_template_id or reservation_template_id, booking.date, booking.start_time, booking.end_time,
    )


def _historical_lesson_fees(reservation, bookings):
    fees = {pk: row.fee_snapshot for pk, row in bookings.items() if row.fee_snapshot is not None}
    remaining = {key: total - sum(fee[key] for fee in fees.values())
                 for key, total in (('course', reservation.course_fee), ('coach', reservation.coach_fee))}
    unknown = set(bookings) - fees.keys()
    if any(value < 0 for value in remaining.values()) or (not unknown and any(remaining.values())):
        return {}
    if len(unknown) == 1:
        fees[unknown.pop()] = remaining
    return fees


def _amendment_import_flags(group):
    # Include archived receipts. The older list importer stored a source without a fee split or fingerprint.
    fingerprint = Q(DataJSON__has_key='import_fingerprint')
    source = Q(DataJSON__has_key='import_source')
    flags = _shared(('amendment-import-flags', group.pk), lambda: Payment.all_objects.filter(
        fingerprint | source, reservation_group=group,
    ).aggregate(fingerprinted=Count('pk', filter=fingerprint), sourced=Count('pk', filter=source)))
    return bool(flags['fingerprinted']), bool(flags['fingerprinted'] or flags['sourced'])


def _assistance_fee_included(reservation, bookings, imported):
    # Only explicit import evidence counts: the imported order already carries 加購協助時間 (equipment is
    # purchaseAssistanceTime) yet recorded no separate rental fee, so its fee sits in the imported add-on total
    # (addon_fee). addon_fee alone is NOT evidence: the template's 加購金額 also holds photography etc.
    # A cancelled/refunded assistance keeps its fee_snapshot['equipment'] marker, so buying it back is charged.
    return bool(imported and reservation.equipment == 'purchaseAssistanceTime' and reservation.addon_fee
                and not reservation.equipment_rental_fee
                and not any('equipment' in (row.fee_snapshot or {}) for row in bookings))


def _lesson_coach_fee_known(booking, imported):
    return (booking.fee_snapshot or {}).get('coach_fee_known', not imported)


def _coach_fee_known(bookings, imported):
    return all(_lesson_coach_fee_known(booking, imported) for booking in bookings)


# A verified part of the original course fee. Keep the live payroll split until
# staff explicitly reprice the designation. The revision records the original split.
ORIGINAL_COACH_FEE_SHIFT = 'original_coach_fee_shift'


def _original_coach_fee_split(reservation, bookings, amount, *, imported):
    for booking in bookings.values():
        snapshot = booking.fee_snapshot
        if snapshot is not None and (
            not isinstance(snapshot, dict) or any(type(snapshot.get(key)) is not int or snapshot[key] < 0
                                                  for key in ('course', 'coach'))
        ):
            raise ValueError('缺少可核對的逐堂原始費用，請先核對原單')
    historical = _historical_lesson_fees(reservation, bookings)
    if len(historical) != len(bookings) or not historical:
        raise ValueError('缺少可核對的逐堂原始費用，請先核對原單')
    unknown = sorted(pk for pk, booking in bookings.items() if not _lesson_coach_fee_known(booking, imported))
    recorded = sum(snapshot['coach'] + snapshot.get(ORIGINAL_COACH_FEE_SHIFT, 0)
                   for pk, snapshot in historical.items() if pk not in unknown)
    if amount < recorded or amount > reservation.course_fee + reservation.coach_fee:
        raise ValueError('原指定費合計須涵蓋已知堂次，且不可超過原課程費與指定費合計')
    share, remainder = divmod(amount - recorded, len(unknown))
    snapshots = {}
    for index, pk in enumerate(unknown):
        old = historical[pk]
        shift = share + (index < remainder) - old['coach']
        if shift > old['course']:
            raise ValueError('原指定費超過可拆分的單堂原費用，請核對原單')
        snapshots[pk] = {**old, 'coach_fee_known': True, ORIGINAL_COACH_FEE_SHIFT: shift}
    return snapshots


def _recorded_coach_fee(bookings, imported):
    """Designation fees already recorded lesson by lesson."""
    return sum((row.fee_snapshot or {}).get('coach', 0) for row in bookings if _lesson_coach_fee_known(row, imported))


def _preserve_move_fees(reservation, existing, courses):
    historical = _historical_lesson_fees(reservation, existing)
    if len(historical) != len(existing):
        for course in courses:
            old = existing.get(course['booking_id'])
            course['fee_snapshot'] = old.fee_snapshot if old else None
        return
    for course in courses:
        course['fee_snapshot'] = dict(historical.get(course['booking_id'], {'course': 0, 'coach': 0}))
    for key, total in (('course', reservation.course_fee), ('coach', reservation.coach_fee)):
        courses[0]['fee_snapshot'][key] += total - sum(course['fee_snapshot'][key] for course in courses)
    if reservation.addon_fee is not None:
        allocated = sum(course['fee_snapshot'].get('addon') or 0 for course in courses)
        first = courses[0]['fee_snapshot']
        first['addon'] = (first.get('addon') or 0) + reservation.addon_fee - allocated


def _same_resort_templates(reservation, current_templates):
    course_type = reservation.course_type or (reservation.course_template and reservation.course_template.course_type)
    service_types = [course_type.category.service_type] if course_type else CourseTemplate.objects.filter(
        pk__in=current_templates, course_type__category__client_id=reservation.group.client_id,
    ).values_list('course_type__category__service_type', flat=True)
    return CourseTemplate.objects.filter(course_type__category__client_id=reservation.group.client_id,
        course_type__category__service_type__in=service_types,
        shared_class_enabled=False).filter(Q(is_active=True) | Q(pk__in=current_templates)).filter(
        Q(resorts__pk=reservation.resort_id) | Q(resorts__isnull=True),
    ).distinct()


def _coach_availability(reservation, courses, change, course_coach_id, *, language, people, specified):
    from booking.api_views import ABILITY_LEVEL_KEYS, normalize_student_level_counts
    from booking.scheduler import ManualAssignmentReason, check_manual_assignment, manual_assignment_occupancy

    replacement = change.get('replacement_coach_id')
    if not course_coach_id:
        if replacement:
            _fail('尚未排課的課程請使用既有排課流程')
        return {'message': '此組尚未指派教練，請於保存後排課', 'blocked': False, 'candidates': []}

    levels = change.get('ability_level_counts')
    if levels is not None:
        try:
            levels = normalize_student_level_counts({'abilityLevelCounts': levels}, people)
        except ValueError as error:
            _fail(str(error))
    level = max(levels, key=ABILITY_LEVEL_KEYS.index) if levels else reservation.max_ability_level or 'no_exp'
    pool = Coach.objects.filter(client_id=reservation.group.client_id)
    original = pool.filter(pk=course_coach_id).first()
    alternates = pool.filter(coachresort__resort_id=reservation.resort_id).exclude(
        Q(pk=course_coach_id) | Q(availability_status='unavailable'),
    ).distinct()
    coaches = ([original] if original else []) + ([] if reservation.scheduling_locked else list(alternates))
    slots = [course_slot(course) for course in courses]
    busy = manual_assignment_occupancy(
        {coach.pk for coach in coaches}, {slot[0] for slot in slots},
        released_reservations=[reservation.pk], hold_client_id=reservation.group.client_id,
    )
    proposed = SimpleNamespace(pk=reservation.pk, group=reservation.group, resort=reservation.resort,
        resort_id=reservation.resort_id, course_type=reservation.course_type, course_template_id=reservation.course_template_id,
        rejected_coaches=reservation.rejected_coaches, language=language, max_ability_level=level)
    bookings = [SimpleNamespace(course_template_id=course['template_id']) for course in courses]
    checks = check_manual_assignment(proposed, bookings, coaches, busy, slots=slots)
    original_check = next((candidate for candidate in checks if candidate.coach.pk == course_coach_id), None)
    if original_check is not None and not original_check.reason_codes and not replacement:
        return {'message': f'保留教練 {original.name}', 'blocked': False, 'candidates': [],
                'retained_coach_id': original.pk}

    conflict_details = {}
    requested_id = replacement if replacement and not reservation.scheduling_locked else course_coach_id
    requested = next((candidate for candidate in checks if candidate.coach.pk == requested_id), None)
    busy_reasons = {
        ManualAssignmentReason.ON_LEAVE, ManualAssignmentReason.SCHEDULE_CONFLICT, ManualAssignmentReason.STAFF_LINK_HOLD,
    }
    outside = requested.reason_slots.get(ManualAssignmentReason.OUTSIDE_EMPLOYMENT, ()) if requested else ()
    employment_message = outside_employment_message(requested.coach, (slot[0] for slot in outside)) if outside else ''
    if requested and (outside or (specified and busy_reasons.intersection(requested.reason_codes))):
        details = coach_interval_conflicts(
            reservation, courses, busy.get(requested_id, ()),
            on_leave=requested.reason_slots.get(ManualAssignmentReason.ON_LEAVE, ()),
            outside_employment=outside,
        )
        if details:
            conflict_details = {'conflict_coach_id': requested_id, 'coach_conflicts': details}

    if reservation.scheduling_locked:
        locked_message = '此課程已鎖定排課。原教練須可排，更換教練前請先解鎖。'
        return {'message': employment_message + locked_message,
                'blocked': True, 'candidates': [], **conflict_details}

    candidates = [candidate.coach for candidate in checks
                  if not candidate.reason_codes and candidate.coach.pk != course_coach_id]
    chosen = next((coach for coach in candidates if coach.pk == replacement), None)
    if chosen:
        return {'message': f'已選候補教練 {chosen.name}（適用此組所有堂次）',
                'blocked': False, 'candidates': [], 'selected_coach_id': chosen.pk}
    if employment_message:
        message = employment_message
    elif not candidates:
        message = '該時段無教練可排'
    elif replacement:
        message = '所選候補教練已無法接課，請重新選擇'
    elif original_check and busy_reasons.intersection(original_check.reason_codes):
        message = '原教練與其他課程、休假或保留時段衝突，請選擇候補教練或調整時段'
    else:
        message = '原教練不符合新課程條件，請選擇候補教練或調整時段'
    return {'message': message, 'blocked': True,
            'candidates': [{'id': coach.pk, 'name': coach.name} for coach in candidates], **conflict_details}


def _split_sibling_paid_designation(group, reservation):
    """After a split, zero here may only mean the fee was recorded on another group's lesson."""
    if not split_purchase_locked(group):
        return False
    family = split_family(group, reservation.pk)
    if len(family) == 1:
        return False
    records = Booking.objects.live().filter(
        reservation__group=group, reservation__is_deleted=False, reservation__is_preferred_coach=True,
        reservation__coach_fee__gt=0, one_time_charge_allocations__isnull=False,
    ).exclude(reservation=reservation).exclude(reservation__status__in=('cancelled', 'deleted')).values_list(
        'one_time_charge_allocations', flat=True,
    )
    return any(entry['kind'] == 'specified' and not entry.get('inactive') and entry.get('amount', 0) > 0
               and entry['origin'] in family for entries in records for entry in entries)


def _zero_designation_can_charge(reservation, bookings, *, imported, fee_history_imported):
    from booking.lesson_coach_fees import recorded_lesson_fees, snapshot_has_decision

    if not (reservation.is_preferred_coach and reservation.preferred_coach_id is not None
            and reservation.coach_fee == 0
            and not any(snapshot_has_decision(row.fee_snapshot) for row in bookings)):
        return False
    if not fee_history_imported and any(row.fee_snapshot is None for row in bookings):
        # Before snapshots existed, checkout still recorded the designation on the reservation.
        return all(row.fee_snapshot is None or (
            type(row.fee_snapshot.get('coach')) is int and row.fee_snapshot['coach'] == 0
            and row.fee_snapshot.get('coach_fee_known', True) is True
            and row.fee_snapshot.get(ORIGINAL_COACH_FEE_SHIFT, 0) == 0
        ) for row in bookings)
    return recorded_lesson_fees(reservation, bookings, imported=imported, accept_verified_zero=True) is not None


def _quote_item(group, reservation, change, *, actor, imported, fee_history_imported, reconciled_addition=False):
    from booking.lesson_coach_fees import snapshot_has_decision, recorded_lesson_fees
    from booking.api_views import compute_addon_fees_authoritative, representative_course_template, resolve_equipment_assistance_time_slot
    from booking.scheduler import coach_matches_course_template
    if reservation.status in {'completed','cancelled','deleted'} or reservation.shared_course_class_id:
        raise NotificationConflict('完課／取消／刪除課程或跨訂單團體班不能在單一訂單直接改價')
    if not reservation.resort_id or reservation.resort.client_id!=group.client_id:
        _fail('這筆課程缺少可使用的雪場設定')
    resort = reservation.resort
    moving = change.get('resort_id', resort.pk) != resort.pk
    reprice = change.get('reprice_resort', False)
    preserve_resort_price = moving and not reprice
    negotiated = 'negotiated_difference' in change
    if reprice and not moving:
        _fail('另計雪場差額須先選擇不同的目標雪場')
    if moving:
        resort = move_resorts(group, reservation).filter(pk=change['resort_id']).first()
        if resort is None:
            _fail('目標雪場必須屬於同一公司且由原校區開放')
    people=change.get('number_of_people',reservation.number_of_people)
    language=change.get('language',reservation.language)
    equipment=change.get('equipment',reservation.equipment)
    slot_id=change.get('equipment_assistance_time_slot_id',None if moving else reservation.equipment_assistance_time_slot_id)
    old_discount=int(reservation.discount_amount or 0)
    discount=change.get('discount_amount',old_discount)
    if moving and (discount != old_discount or change.get('reprice_coach_fee')):
        _fail('更換雪場須沿用原有折抵，指定費請一併從雪場差額核對')
    specified=change.get('is_preferred_coach',reservation.is_preferred_coach)
    coach_id=change.get('preferred_coach_id',reservation.preferred_coach_id if specified else None)
    old_coach_id=reservation.preferred_coach_id if reservation.is_preferred_coach else None
    coach_changed=(specified,coach_id)!=(reservation.is_preferred_coach,old_coach_id)
    if specified and not coach_id:
        _fail('客人指定教練但沒有選擇教練：請選擇指定教練或改為不指定')
    if bool(coach_id)!=specified:
        _fail('不指定教練時請清除指定教練編號')
    coach=None
    if specified:
        candidates=Coach.objects.filter(pk=coach_id,client=group.client).exclude(availability_status='unavailable')
        if not (reservation.is_preferred_coach and reservation.preferred_coach_id==coach_id):
            candidates=candidates.filter(customer_selectable=True, is_support_coach=False)
        if group.campus_id:candidates=candidates.filter(campuses__id=group.campus_id)
        coach=candidates.filter(coachresort__resort=resort).distinct().first()
        if not coach or language not in coach.languages:
            _fail('這位教練不符合校區、雪場、語言或開放指定條件')
    existing={booking.pk:booking for booking in _shared(('bookings', reservation.pk), lambda: list(reservation.bookings.live().all()))}
    coach_fee_known = _coach_fee_known(existing.values(), imported)
    if moving and (imported and (not coach_fee_known or len(_historical_lesson_fees(reservation, existing)) != len(existing))
                   or has_location_addons(group, existing)):
        _fail('原匯入費用來源不明或有綁定雪場的加購，請先由行政核對原單')
    addon_fee = reservation.addon_fee
    removed_ids=change.get('removed_booking_ids',[])
    ids=[course['booking_id'] for course in change['courses'] if course.get('booking_id') is not None]+removed_ids
    if len(set(ids))!=len(ids) or set(ids)!=set(existing):
        _fail('請明確保留或移除每一堂原有課程，不可混入其他訂單、重複或漏掉課程')
    now=timezone.localtime()
    if any(not _can_remove_booking(existing[pk],now) for pk in removed_ids):
        _fail('已開課、已有評量或已進入薪資紀錄的堂次不能移除')
    same_course_basis = people == reservation.number_of_people and language == reservation.language
    equipment_changed = (equipment, slot_id) != (reservation.equipment, reservation.equipment_assistance_time_slot_id)
    same_price_basis = same_course_basis and not equipment_changed and discount == old_discount
    if preserve_resort_price and (
        not same_price_basis or coach_changed or removed_ids
        or any(course.get('booking_id') is None for course in change['courses'])
        or (slot_id is not None and equipment != 'purchaseAssistanceTime')
    ):
        _fail(_RESORT_NEGOTIATED_CONFLICT if negotiated else _RESORT_PRESERVE_CONFLICT)
    same_slots=not removed_ids
    time_only_change = not moving and same_price_basis and not removed_ids
    template_or_duration_changed = False
    courses=[];templates=[]
    current_templates = {booking.course_template_id or reservation.course_template_id for booking in existing.values()}
    template_source = move_templates(reservation, resort) if moving else _same_resort_templates(reservation, current_templates)
    for item in change['courses']:
        booking=existing.get(item.get('booking_id'))
        def _load_template(template_id=item['template_id']):
            found = template_source.select_related('course_type__category').prefetch_related('resorts','allowed_coaches','sessions').filter(
                pk=template_id,course_type__category__client=group.client).first()
            if not found or (found.resorts.exists() and not found.resorts.filter(pk=resort.pk).exists()):
                return None
            return found
        template=_shared(('template', reservation.pk, resort.pk, moving, item['template_id']), _load_template)
        if template is None:
            _fail('課程模板已停用或不適用此公司、雪場或服務類型')
        if item['end_time']<=item['start_time']:_fail('課程結束時間必須晚於開始時間')
        duration=_seconds(item['start_time'],item['end_time'])
        old_duration=_seconds(booking.start_time,booking.end_time) if booking else None
        unchanged_template=booking is not None and template.pk==(booking.course_template_id or reservation.course_template_id)
        if not template.is_active and not unchanged_template:
            _fail('課程模板已停用，請先確認可使用的課程與定價')
        same_date_and_duration = booking is not None and item['date'] == booking.date and duration == old_duration
        if preserve_resort_price and not same_date_and_duration:
            _fail(_RESORT_NEGOTIATED_CONFLICT if negotiated else _RESORT_PRESERVE_CONFLICT)
        if booking is None and (item['date'],item['start_time'])<=(now.date(),now.time()):
            _fail('新加堂次須安排在未來的上課時段')
        allowed={template.duration_hours*3600,*(_seconds(session.start_time,session.end_time) for session in template.sessions.all() if session.is_active)}
        sessions = list(template.sessions.all())
        if moving and sessions and not any(
            session.is_active and (session.start_time, session.end_time) == (item['start_time'], item['end_time'])
            for session in sessions
        ):
            _fail('請選擇目標雪場模板已開放的堂次時段')
        if duration not in allowed and not (not moving and unchanged_template and duration==old_duration):
            _fail('追加時數須選擇已設定時長與價格的課程模板，不會依時數猜測或免費加時')
        if people>template.max_capacity or (people<template.minimum_group_size and not template.shared_class_enabled):
            _fail('人數不符合課程模板的最低人數或最大容量')
        if template.shared_class_enabled:_fail('跨訂單團體班需使用整班調整流程')
        if template.course_start_date and item['date']<template.course_start_date or template.course_end_date and item['date']>template.course_end_date:
            _fail('修改日期不在課程模板開放的上課期間')
        if coach and moving and (not coach_matches_course_template(coach,template) or template.allowed_coaches.exists() and not template.allowed_coaches.filter(pk=coach.pk).exists()):
            _fail('指定教練不符合這個課程模板的等級或名單')
        if booking is not None:
            template_or_duration_changed |= not unchanged_template or duration != old_duration
            same_course_basis = same_course_basis and unchanged_template and same_date_and_duration
        # Every original lesson must stay on the same date and keep its exact duration.
        # A date-only change reprices because it can cross a season boundary.
        time_only_change = time_only_change and same_date_and_duration
        same_slots=same_slots and booking is not None and (item['start_time'],item['end_time'])==(booking.start_time,booking.end_time)
        templates.append(template);courses.append({**item,'booking_id':booking.pk if booking else None,'template_name':template.name})
    dates_changed=bool(removed_ids) or any(course['booking_id'] is None for course in courses)
    schedule_changed = dates_changed or any(
        booking_schedule_changed(row, old, reservation.course_template_id)
        for row in courses if (old := existing.get(row['booking_id'])) is not None
    )
    if coach and coach_changed and not schedule_changed and not moving:
        outside = [
            (number, course_slot(course))
            for number, course in enumerate(courses, 1) if not is_employed_on(coach, course['date'])
        ]
        if outside:
            raise AmendmentCoachConflict(
                outside_employment_message(coach, (slot[0] for _, slot in outside)), coach.pk,
                [lesson_conflict(number, slot, ['outside_employment']) for number, slot in outside],
            )
    if dates_changed or moving:
        ordered = sorted(enumerate(map(course_slot, courses), 1), key=lambda entry: entry[1])
        latest_end = {}
        overlaps = []
        for number, (day, start, end) in ordered:
            if latest_end.get(day, start) > start:
                overlaps.append((number, (day, start, end)))
            latest_end[day] = max(end, latest_end.get(day, end))
        if overlaps:
            message = '同一組的上課時段不可重疊'
            if specified:
                raise AmendmentCoachConflict(message, coach_id, [
                    lesson_conflict(number, slot, ['overlapping_lessons'])
                    for number, slot in sorted(overlaps)
                ], validation_error=True)
            _fail(message)
    replacement = change.get('replacement_coach_id')
    if replacement and (moving or not schedule_changed):
        _fail('請先修改同一雪場的堂次時段或模板，再選擇候補教練')
    removes_specification = reservation.is_preferred_coach and not specified
    requested_coach_id = coach_id or reservation.preferred_coach_id
    if removes_specification and not template_or_duration_changed:
        requested_coach_id = None
    if schedule_changed and not moving and reservation.scheduling_locked and requested_coach_id != reservation.preferred_coach_id:
        raise NotificationConflict('此課程已鎖定排課，更換教練前請先解鎖')
    availability = None
    if schedule_changed and not moving:
        availability = _coach_availability(
            reservation, courses, change, requested_coach_id, language=language, people=people, specified=specified,
        )
        if availability.get('selected_coach_id'):
            specified, coach_id, coach = False, None, None
            coach_changed = reservation.is_preferred_coach
    elif coach and not moving and any(not coach_matches_course_template(
            coach, template, allowed_coach_ids={row.pk for row in template.allowed_coaches.all()}) or
                       template.allowed_coaches.exists() and not template.allowed_coaches.filter(pk=coach.pk).exists()
                       for template in templates):
        _fail('指定教練不符合這個課程模板的等級或名單')
    if coach and specified and not coach_changed and not schedule_changed and not moving:
        outside = [
            (number, course_slot(course)) for number, course in enumerate(courses, 1)
            if not existing[course['booking_id']].is_scheduled and not is_employed_on(coach, course['date'])
        ]
        if outside:
            message = outside_employment_message(coach, (slot[0] for _, slot in outside))
            if not split_purchase_locked(group):
                message += '也可改為不指定，再重新預覽。'
            availability = {
                'message': message, 'blocked': True, 'candidates': [],
                'conflict_coach_id': coach.pk,
                'coach_conflicts': [lesson_conflict(number, slot, ['outside_employment']) for number, slot in outside],
            }
    representative = representative_course_template(templates)
    course_type = representative.course_type
    time_only_change = time_only_change and not coach_changed
    if time_only_change and template_or_duration_changed:
        previous_templates = [existing[row['booking_id']].course_template or reservation.course_template for row in courses]
        time_only_change = all(
            previous == template or _price_neutral_template(
                resort, previous, template, people, row['date'], coach=coach, language=language,
            )
            for previous, template, row in zip(previous_templates, templates, courses)
        )
        if time_only_change and len(templates) > 1:
            # A template swap can change which template supplies the fee for all lessons.
            time_only_change = _same_template_coach_fee(
                resort, representative_course_template(previous_templates), representative, people,
                coach=coach, language=language,
            )
    same_price_basis = same_price_basis and (same_course_basis or time_only_change)
    supplement = change.get('original_coach_fee')
    has_saved_split = any(ORIGINAL_COACH_FEE_SHIFT in (row.fee_snapshot or {}) for row in existing.values())
    same_day_backfill_coach_change = (
        (supplement is not None or has_saved_split) and coach_changed and same_price_basis and not dates_changed
    )
    preserve_agreed_price = time_only_change or (not moving and same_course_basis and (
        same_day_backfill_coach_change or (same_slots and (same_price_basis or coach_changed or equipment_changed))
    ))
    lesson_override = any(course.get('coach_fee_override', {}).get('mode') in ('charge', 'waive')
                          for course in courses)
    managed_fees = any(snapshot_has_decision(row.fee_snapshot) for row in existing.values())
    from booking.lesson_coach_fees import SNAPSHOT_KEY, fee_decision, policy_for, template_waives

    keep_zero_designation = (
        not moving and specified and not coach_changed and reservation.is_preferred_coach
        and reservation.preferred_coach_id == coach_id and reservation.coach_fee == 0
        and not _split_sibling_paid_designation(group, reservation)
        and not any((row.fee_snapshot or {}).get(ORIGINAL_COACH_FEE_SHIFT) for row in existing.values())
    )
    waiver_decisions = [
        row.fee_snapshot[SNAPSHOT_KEY] for row in existing.values() if snapshot_has_decision(row.fee_snapshot)
    ] if keep_zero_designation and managed_fees else []
    group_waiver = bool(waiver_decisions and all(
        isinstance(decision, dict) and decision.get('mode') == 'waive' for decision in waiver_decisions
    ))
    charge_zero = change.get('charge_original_zero_coach_fee', False)
    if charge_zero and (
        not keep_zero_designation or lesson_override or supplement is not None or change.get('reprice_coach_fee')
        or not _zero_designation_can_charge(
            reservation, existing.values(), imported=imported, fee_history_imported=fee_history_imported)
    ):
        _fail('只有沿用原指定教練、可核對為零元且沒有逐堂指定費決策的組別可加收')
    waiver_policy = policy_for(group.client) if keep_zero_designation else None
    if charge_zero and any(template_waives(waiver_policy, template.pk) for template in templates):
        _fail('這組有模板免收指定費，請沿用原免收設定')
    if lesson_override:
        member_ids = change.get('retained_member_ids')
        levels = change.get('ability_level_counts')
        original_levels = reservation.ability_level_counts or {
            reservation.max_ability_level or 'no_exp': reservation.number_of_people,
        }
        if (not preserve_agreed_price or not same_course_basis or schedule_changed or coach_changed
                or equipment_changed or discount != old_discount or supplement is not None
                or change.get('reprice_coach_fee') or COVERAGE in change
                or (member_ids is not None and sorted(member_ids) != sorted(reservation.members.live().values_list('pk', flat=True)))
                or (levels is not None and {key: value for key, value in levels.items() if value}
                    != {key: value for key, value in original_levels.items() if value})):
            _fail('請沿用原堂次、人員及其他費項，單獨試算逐堂指定費')
    if managed_fees and (change.get('reprice_coach_fee') or moving and reprice
                         or (not moving and not group_waiver and not preserve_agreed_price
                             and (not same_price_basis or coach_changed))):
        _fail('已有逐堂指定費紀錄，請保留原費用或分開處理其他改價')
    if managed_fees and removed_ids:
        if recorded_lesson_fees(reservation, existing.values(), imported=imported) is None:
            _fail('缺少可核對的逐堂原始費用，請先核對原單')
        if old_discount or addon_fee or reservation.equipment_rental_fee or reservation.language_fee:
            _fail('這組仍有折抵或其他費項，請先核對移除堂次的原始費用歸屬')
    supplemented_snapshots = {}
    fee_review_blocker = None
    if supplement is not None:
        if coach_fee_known:
            _fail('這組課程已有原指定費紀錄，不能再補登')
        if not preserve_agreed_price or template_or_duration_changed:
            fee_review_blocker = '請先在同雪場、原堂次與原計價條件下補登，再處理其他改價'
        else:
            try:
                supplemented_snapshots = _original_coach_fee_split(
                    reservation, existing, supplement['amount'], imported=imported,
                )
            except ValueError as error:
                fee_review_blocker = str(error)
    if supplement is None and not coach_fee_known and (
        change.get('reprice_coach_fee') or (coach_changed and not preserve_agreed_price)
    ):
        _fail('原指定費金額未知。請先人工核對原單，或單獨更換教練以保留原議價。')
    previous_snapshots = {pk: supplemented_snapshots.get(pk, booking.fee_snapshot) for pk, booking in existing.items()}
    original_coach_shift = sum((snapshot or {}).get(ORIGINAL_COACH_FEE_SHIFT, 0)
                               for snapshot in previous_snapshots.values())
    has_verified_split = has_saved_split or bool(supplemented_snapshots)
    if has_verified_split and change.get('reprice_coach_fee') and not preserve_agreed_price:
        fee_review_blocker = '請將另計指定費與其他改價分開，依原價試算指定費差額'
    reprice_designation = coach_changed and change.get('reprice_coach_fee') and not fee_review_blocker
    price_mode='standard'
    coach_fee_change=None
    coverage = change.get(COVERAGE)
    covered = covered_lessons(existing.values())
    previous_coverage = covered_lesson(existing.values(), addon_fee)
    anchor = coverage['booking_id'] if coverage else previous_coverage
    service_index = 0
    if coverage:
        if not coverage_available(reservation, imported):
            _fail('只有已記錄原加購金額的匯入訂單可標記。')
        if blocker := coverage_block_reason(group, reservation, existing.values()):
            _fail(blocker)
        if _assistance_fee_included(reservation, existing.values(), imported):
            _fail('原訂單已辨認此服務含在加購金額內。')
        if (moving or discount != old_discount or equipment != 'purchaseAssistanceTime'
                or coverage['slot_id'] != slot_id or anchor not in existing):
            _fail('請選擇此雪場的原堂次及裝備協助時段，並保留原折扣。')
        recorded_addons = {booking.pk for booking in existing.values() if (booking.fee_snapshot or {}).get('addon')}
        if recorded_addons and recorded_addons != {anchor}:
            _fail('原加購已記在其他堂次，請核對原堂次與憑據。')
    if anchor is not None:
        matching = next((index for index, course in enumerate(courses) if course['booking_id'] == anchor), None)
        if matching is None and equipment == 'purchaseAssistanceTime' and not moving:
            _fail('不能直接移除原加購對應的堂次。請先退協助、拿掉那堂、再改標另一堂，分三次儲存。')
        if matching is not None:
            service_index = matching
    automatic_inclusion = not covered and _assistance_fee_included(reservation, existing.values(), imported)
    assistance_included = equipment == 'purchaseAssistanceTime' and (
        coverage is not None or previous_coverage is not None or automatic_inclusion
    )
    addon_already_included = bool(equipment == 'purchaseAssistanceTime' and (automatic_inclusion or coverage))
    priced_equipment = None if assistance_included else equipment
    equipment_slot_id = slot_id
    equipment_slot_label = reservation.equipment_assistance_time_label
    if coverage or not preserve_agreed_price or equipment_changed or schedule_changed:
        try:
            equipment_slot, equipment_slot_label = resolve_equipment_assistance_time_slot(resort,equipment,slot_id,
                duration_hours=templates[service_index].duration_hours,
                session_start_time=courses[service_index]['start_time'],course_template_id=templates[service_index].pk)
            equipment_slot_id = equipment_slot.pk if equipment_slot else None
        except ValueError:_fail('請選擇適用於新課程、雪場與時段的裝備協助時間')
    resort_change = None
    if moving:
        from booking.api_views import ABILITY_LEVEL_KEYS, normalize_student_level_counts
        levels = change.get('ability_level_counts')
        if levels is not None:
            try:
                levels = normalize_student_level_counts({'abilityLevelCounts': levels}, people)
            except ValueError as error:
                _fail(str(error))
        level = max(levels,key=ABILITY_LEVEL_KEYS.index) if levels else reservation.max_ability_level or 'no_exp'
        check_destination_slots(group, [
            Slot(template, course['date'], course['start_time'], course['end_time'], resort.pk)
            for template, course in zip(templates, courses)
        ])
        assigned_coach = choose_move_coach(
            group, reservation, resort, templates, courses, specified_coach=coach, language=language, required_level=level,
        )
        _configured_addons(resort, coach, representative, people, priced_equipment)
        standard_coach, standard_language, standard_equipment = compute_addon_fees_authoritative(
            resort=resort, coach=coach, course_type=course_type, language=language,
            equipment_value=priced_equipment, people_count=people, bookings_count=len(courses), course_template=representative,
        )
        if assistance_included:
            standard_equipment = 0
        lesson_fees = [_lesson_fee(resort, template, people, row['date']) for template,row in zip(templates,courses)]
        target_standard = sum(lesson_fees) + standard_coach + standard_language + standard_equipment + (addon_fee or 0)
        resort_change = {
            'previous_id': reservation.resort_id, 'previous_name': reservation.resort.display_name,
            'new_id': resort.pk, 'new_name': resort.display_name, 'reprice': reprice,
            'standard_amount': target_standard, 'standard_difference': target_standard - discount - reservation.payment_amount,
            'coach_id': assigned_coach.pk if assigned_coach else None, 'coach_name': assigned_coach.name if assigned_coach else '',
            'vehicle': vehicle_review(group, reservation, resort, existing.values(), courses, will_be_scheduled=bool(assigned_coach)),
        }
        if reprice:
            course_fee, coach_fee, language_fee, equipment_fee = sum(lesson_fees), standard_coach, standard_language, standard_equipment
            if imported and not coach_changed:
                historical = _historical_lesson_fees(reservation, existing)
                coach_fee = reservation.coach_fee - sum(historical[pk]['coach'] for pk in removed_ids)
            per_lesson, remainder = divmod(coach_fee, len(courses))
            for index, (course, fee) in enumerate(zip(courses, lesson_fees)):
                course['fee_snapshot'] = {'course': fee, 'coach': per_lesson + (index < remainder)}
        else:
            price_mode = 'preserve'
            course_fee, coach_fee, language_fee, equipment_fee = (
                reservation.course_fee, reservation.coach_fee, reservation.language_fee, reservation.equipment_rental_fee,
            )
            _preserve_move_fees(reservation, existing, courses)
    elif preserve_agreed_price:
        course_fee,coach_fee,language_fee,equipment_fee=reservation.course_fee,reservation.coach_fee,reservation.language_fee,reservation.equipment_rental_fee
        price_mode = 'addon_fees' if equipment_changed or discount != old_discount else 'preserve'
        if reprice_designation:
            if price_mode == 'preserve':
                price_mode = 'coach_fee'
            _configured_addons(reservation.resort,coach,representative,people,None)
            coach_fee,_,_=compute_addon_fees_authoritative(resort=reservation.resort,coach=coach,course_type=course_type,
                language=language,equipment_value=None,people_count=people,bookings_count=len(courses),course_template=representative)
            previous_coach_fee = reservation.coach_fee + original_coach_shift
            course_fee -= original_coach_shift
            if course_fee < 0 or previous_coach_fee < 0:
                _fail('原指定費拆分已無法對應目前的課程費，請先核對原單')
            coach_fee_change = {'previous_fee': previous_coach_fee, 'new_fee': coach_fee,
                                'difference_amount': coach_fee - previous_coach_fee}
        purchased = equipment == 'purchaseAssistanceTime'
        if assistance_included:
            pass  # Imported total already includes the assistance fee (addon_fee); do not charge it twice.
        elif purchased and (reservation.equipment != 'purchaseAssistanceTime' or covered):
            _configured_addons(resort, None, templates[service_index], people, equipment, preserve_coach_fee=True)
            equipment_fee = int(ResortFee.get_equipment_fee(resort, people))
        elif not purchased and reservation.equipment == 'purchaseAssistanceTime':
            equipment_fee = 0
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, course in enumerate(courses):
            snapshot = previous_snapshots[course['booking_id']]
            if coach_fee_change and snapshot is not None:
                snapshot = {**snapshot, 'coach': per_lesson + (index < remainder)}
                if ORIGINAL_COACH_FEE_SHIFT in snapshot:
                    snapshot['course'] -= snapshot.pop(ORIGINAL_COACH_FEE_SHIFT)
            course['fee_snapshot']=snapshot
        if lesson_override:
            coach_fee_change = _apply_lesson_coach_fee_overrides(
                group, reservation, actor, courses, templates, existing, imported=imported, coach=coach,
            )
            if reservation.total_fee + coach_fee_change['difference_amount'] < 0:
                _fail('原始總額無法對應逐堂指定費，請先核對原單')
            coach_fee = coach_fee_change['new_fee']
            price_mode = 'coach_fee'
    elif same_price_basis and not coach_changed:
        course_fee,coach_fee,language_fee,equipment_fee=reservation.course_fee,reservation.coach_fee,reservation.language_fee,reservation.equipment_rental_fee
        historical = _historical_lesson_fees(reservation, existing)
        if any(pk not in historical for pk in removed_ids):
            _fail('這筆舊訂單缺少要移除堂次的原始價格，請先人工核對；系統不會以現行價格代算退款')
        for pk in removed_ids:
            course_fee -= historical[pk]['course']
            coach_fee -= historical[pk]['coach']
        for course, template in zip(courses, templates):
            if course['booking_id'] is not None:
                course['fee_snapshot'] = historical.get(course['booking_id'])
                continue
            if not template.is_active:
                _fail('課程模板已停用，請先確認可使用的課程與定價')
            lesson_fee = _lesson_fee(reservation.resort, template, people, course['date'])
            lesson_coach_fee = 0
            if not keep_zero_designation:
                _configured_addons(reservation.resort, coach, template, people, None)
                lesson_coach_fee, _, _ = compute_addon_fees_authoritative(
                    resort=reservation.resort, coach=coach, course_type=template.course_type, language=language,
                    equipment_value=None, people_count=people, bookings_count=1, course_template=template)
            course['fee_snapshot'] = {'course': lesson_fee, 'coach': lesson_coach_fee}
            if imported:
                course['fee_snapshot']['coach_fee_known'] = True
            course_fee += lesson_fee
            coach_fee += lesson_coach_fee
    else:
        if any(not template.is_active for template in templates):_fail('課程模板已停用，請先確認可使用的課程與定價')
        preserve_imported_coach_fee = (imported and not coach_changed) or bool(fee_review_blocker or has_verified_split)
        _configured_addons(reservation.resort,coach,representative,people,priced_equipment,
                           preserve_coach_fee=preserve_imported_coach_fee or keep_zero_designation)
        coach_fee,language_fee,equipment_fee=compute_addon_fees_authoritative(resort=reservation.resort,coach=coach,course_type=course_type,
            language=language,equipment_value=priced_equipment,people_count=people,bookings_count=len(courses),course_template=representative)
        if assistance_included:
            equipment_fee = 0
        if preserve_imported_coach_fee:
            historical = _historical_lesson_fees(reservation, existing)
            if any(pk not in historical for pk in removed_ids):
                _fail('這筆舊訂單缺少要移除堂次的原始指定費，請先人工核對。')
            coach_fee = reservation.coach_fee - sum(historical[pk]['coach'] for pk in removed_ids)
        if keep_zero_designation:
            coach_fee = 0
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, (course, template) in enumerate(zip(courses, templates)):
            course['fee_snapshot'] = {'course': _lesson_fee(reservation.resort, template, people, course['date']),
                                      'coach': per_lesson + (index < remainder)}
        course_fee = sum(course['fee_snapshot']['course'] for course in courses)
    if charge_zero:
        _configured_addons(resort, coach, representative, people, None)
        coach_fee, _, _ = compute_addon_fees_authoritative(
            resort=resort, coach=coach, course_type=course_type, language=language,
            equipment_value=None, people_count=people, bookings_count=len(courses),
            course_template=representative,
        )
        if coach_fee <= 0:
            _fail('目前沒有可加收的指定費')
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, course in enumerate(courses):
            if course['fee_snapshot'] is None:
                # The charge is recorded on the group. Do not invent a historical course split.
                continue
            course['fee_snapshot'] = {**course['fee_snapshot'], 'coach': per_lesson + (index < remainder)}
            course['fee_snapshot'].pop(ORIGINAL_COACH_FEE_SHIFT, None)
        coach_fee_change = {'previous_fee': 0, 'new_fee': coach_fee, 'difference_amount': coach_fee}
        if price_mode == 'preserve':
            price_mode = 'coach_fee'
    elif keep_zero_designation and not lesson_override:
        for course, template in zip(courses, templates):
            old = existing.get(course['booking_id'])
            original = (previous_snapshots[old.pk] or {}) if old else {}
            decision = original.get(SNAPSHOT_KEY)
            if not old:
                if template_waives(waiver_policy, template.pk):
                    decision = fee_decision('waive', source='template')
                elif group_waiver:
                    decision = fee_decision('waive', source='amendment',
                                            actor_id=actor.pk if actor else None, reason='沿用原組免收指定費')
            if decision and course['fee_snapshot'] is not None:
                course['fee_snapshot'] = {**course['fee_snapshot'], SNAPSHOT_KEY: decision, 'coach_fee_known': True}
            elif old and course['fee_snapshot'] is not None and (
                original.get('coach_fee_known', not imported) is not True
                or (type(original.get('coach')) is not int and (old.fee_snapshot is not None or fee_history_imported))
            ):
                course['fee_snapshot'] = {**course['fee_snapshot'], 'coach_fee_known': False}
    if price_mode == 'standard' and (imported or addon_fee is not None or has_verified_split):
        snapshots = []
        for course in courses:
            if course['fee_snapshot'] is None:
                continue
            previous = existing.get(course['booking_id'])
            old_snapshot = (previous.fee_snapshot or {}) if previous else {}
            snapshot = dict(course['fee_snapshot'])
            if imported:
                snapshot.setdefault('coach_fee_known', old_snapshot.get('coach_fee_known', coach_fee_known))
            snapshot['addon'] = old_snapshot.get('addon')
            if 'equipment' in old_snapshot:
                snapshot.setdefault('equipment', old_snapshot['equipment'])
            course['fee_snapshot'] = snapshot
            snapshots.append(snapshot)
        if addon_fee is not None and snapshots:
            # Keep the add-on total even when its original lesson is removed.
            allocated = sum(snapshot['addon'] or 0 for snapshot in snapshots)
            if allocated != addon_fee or all(snapshot['addon'] is None for snapshot in snapshots):
                snapshots[0]['addon'] = (snapshots[0]['addon'] or 0) + addon_fee - allocated
        if snapshots and not any('equipment' in snapshot for snapshot in snapshots) and any(
                'equipment' in (row.fee_snapshot or {}) for row in existing.values()):
            # The equipment marker may sit on a removed/replaced lesson; keep it so a later re-purchase still charges.
            marker = next((row.fee_snapshot['equipment'] for row in existing.values()
                           if 'equipment' in (row.fee_snapshot or {})), None)
            snapshots[0]['equipment'] = marker
    subtotal=course_fee+coach_fee+language_fee+equipment_fee+(addon_fee or 0)
    new_amount=subtotal-discount
    if moving and price_mode == 'preserve':
        new_amount = reservation.payment_amount
    elif preserve_agreed_price:
        new_amount = (reservation.payment_amount + (coach_fee_change['difference_amount'] if coach_fee_change else 0)
                      + (equipment_fee - reservation.equipment_rental_fee) - (discount - old_discount))
    if price_mode!='preserve' and (new_amount < 0 or (not preserve_agreed_price and discount > subtotal)):
        _fail('原折抵金額超過修改後總價，請先核對並調整折抵金額')
    changed_documents=not reconciled_addition and (moving or dates_changed or any(course['date']!=existing[course['booking_id']].date or course['template_id']!=(existing[course['booking_id']].course_template_id or reservation.course_template_id) for course in courses))
    retained=change.get('retained_member_ids')
    reviewed_members=[member for member in reservation.members.live().all() if retained is None or member.pk in retained] if changed_documents else []
    return {'reservation_id':reservation.pk,'number_of_people':people,'language':language,'equipment':equipment,
        'resort_id':resort.pk,'resort_change':resort_change,'equipment_assistance_time_slot_id':equipment_slot_id,
        'is_preferred_coach':specified,'preferred_coach_id':coach_id,'courses':courses,'removed_booking_ids':removed_ids,
        'representative_template_id': representative.pk, 'course_type_id': course_type.pk,
        'coach_availability': availability,
        'course_documents_changed':changed_documents,'course_fee':course_fee,'coach_fee':coach_fee,'addon_fee':addon_fee,
        **({'reconciled_addition': True} if reconciled_addition else {}),
        'language_fee':language_fee,'equipment_fee':equipment_fee,'discount_amount':discount,'previous_amount':reservation.payment_amount,
        'new_amount':new_amount,'price_basis_changed':moving or dates_changed or not same_price_basis or (coach_changed and not preserve_agreed_price),
        'price_mode':price_mode,'coach_fee_change':coach_fee_change,'addon_already_included':addon_already_included,
        **({COVERAGE: {**coverage, 'reservation_id': reservation.pk, 'addon_fee': addon_fee}} if coverage else {}),
        **({'charge_original_zero_coach_fee': True} if charge_zero else {}),
        # Inputs of the itemised breakdown. previous_fees is the recorded split a repriced designation starts from.
        'previous_fees': {
            'course': reservation.course_fee - original_coach_shift,
            'coach': reservation.coach_fee + original_coach_shift,
            'addon': reservation.addon_fee, 'equipment': reservation.equipment_rental_fee,
            'language': reservation.language_fee, 'discount': old_discount},
        # The verified original designation fee still sits in the live course fee until a repricing replaces it.
        # Taken from the lessons that are saved, so a removed lesson's share is not shown as kept.
        'kept_coach_shift': 0 if reprice_designation else sum(
            (course.get('fee_snapshot') or {}).get(ORIGINAL_COACH_FEE_SHIFT, 0) for course in courses),
        'photography': course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO,
        'coach_fee_known': coach_fee_known or bool(supplemented_snapshots),
        'previous_known_coach_fee': _recorded_coach_fee(existing.values(), imported),
        'known_coach_fee': sum((course.get('fee_snapshot') or {}).get('coach', 0) for course in courses
                               if (course.get('fee_snapshot') or {}).get('coach_fee_known', not imported)),
        **({'lesson_coach_fee_adjusted': True} if lesson_override or (managed_fees and removed_ids) else {}),
        **({'lesson_coach_fee_only': True} if lesson_override else {}),
        **({'fee_review_blocker': fee_review_blocker} if fee_review_blocker else {}),
        **({'original_coach_fee': {
            **supplement, 'reservation_id': reservation.pk, 'coach_id': old_coach_id,
            'previous_payable': reservation.payment_amount,
            'course_fee': reservation.course_fee - original_coach_shift,
            'lessons': [{
                'booking_id': pk, 'course_fee': snapshot['course'] - snapshot[ORIGINAL_COACH_FEE_SHIFT],
                'coach_fee': snapshot['coach'] + snapshot[ORIGINAL_COACH_FEE_SHIFT],
            } for pk, snapshot in supplemented_snapshots.items()],
        }} if supplemented_snapshots else {}),
        **({'equipment_assistance_time_label': equipment_slot_label} if price_mode == 'addon_fees' else {}),
        'participant_review_required':people!=reservation.number_of_people,
        'discount_changed':discount!=old_discount,'ability_level_counts':change.get('ability_level_counts'),
        'retained_member_ids':change.get('retained_member_ids'),
        'waiver_resign_count':sum(bool(member.waiver_signature or member.waiver_completed_at) for member in reviewed_members),
        'insurance_recheck_count':sum(member.insurance_processing_status in INSURANCE_RECHECK_STATUSES for member in reviewed_members)}


def amendment_digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()


def _editor_resort_settings(group, reservation, resort, templates):
    from Resorts.models import EquipmentAssistanceTimeSlot
    coaches = Coach.objects.filter(client=group.client, coachresort__resort=resort).exclude(availability_status='unavailable')
    if group.campus_id:
        coaches = coaches.filter(campuses=group.campus)
    coaches = coaches.filter(Q(customer_selectable=True, is_support_coach=False) | Q(pk=reservation.preferred_coach_id)).distinct()
    return {
        'templates': [
            {'id':template.pk,'name':template.name,'is_active':template.is_active,'duration_hours':template.duration_hours,
             'course_type_id':template.course_type_id,'course_type_name':template.course_type.name,
             'course_category_id':template.course_type.category_id,'course_category_name':template.course_type.category.name,
             'minimum_group_size':template.minimum_group_size,'max_capacity':template.max_capacity,
             'sessions':[{'start_time':_editor_time(session.start_time),'end_time':_editor_time(session.end_time)}
                         for session in template.sessions.all() if session.is_active]}
            for template in templates
        ],
        'coaches': [{
            'id': coach.pk, 'name': coach.name, 'customer_selectable': coach.customer_selectable,
            'employment_start': coach.employment_start, 'employment_end': coach.employment_end,
        } for coach in coaches],
        'equipment_slots': [
            {'id':slot.pk,'name':slot.display_label()} for slot in EquipmentAssistanceTimeSlot.objects.filter(
                resort=resort,is_active=True,equipment_option='purchaseAssistanceTime',
            )
        ],
    }


def amendment_editor_options(group, actor=None, *, show_lesson_fees=False):
    from booking.lesson_coach_fees import SNAPSHOT_KEY, policy_for, recorded_lesson_fees, template_waives
    result=[]
    split = was_manually_split(group)
    imported, fee_history_imported = _amendment_import_flags(group)
    waiver_policy = policy_for(group.client)
    can_charge_zero = not split and actor is not None and can_negotiate_resort_difference(actor, group.client)
    can_mark_coverage = can_charge_zero and imported
    now=timezone.localtime()
    blocked_move = move_block_reason(group)
    for reservation in group.reservations.live().select_related(
        'group', 'resort', 'course_type__category', 'course_template__course_type__category',
    ).prefetch_related('members'):
        bookings = list(reservation.bookings.live().select_related('course_template__course_type__category'))
        current_templates={booking.course_template_id or reservation.course_template_id for booking in bookings}
        templates = _same_resort_templates(reservation, current_templates).select_related('course_type__category').prefetch_related('sessions')
        blocked='此課程已結束或取消，不能直接修改' if reservation.status in {'completed','cancelled','deleted'} else '跨訂單團體班請使用整班調整' if reservation.shared_course_class_id else ''
        targets = []
        if not (blocked or blocked_move) and reservation.resort_id and reservation.resort.client_id == group.client_id:
            for resort in move_resorts(group, reservation).order_by('display_name', 'pk'):
                candidates = list(move_templates(reservation, resort).select_related('course_type__category').prefetch_related('sessions'))
                if candidates:
                    targets.append({'id':resort.pk,'name':resort.display_name,
                                    **_editor_resort_settings(group, reservation, resort, candidates)})
        courses = []
        recorded = recorded_lesson_fees(reservation, bookings, imported=imported) if show_lesson_fees else None
        coverage_option = {}
        if can_mark_coverage and not blocked and coverage_available(reservation, imported):
            coverage_blocked = coverage_block_reason(group, reservation, bookings)
            if coverage_blocked or not _assistance_fee_included(reservation, bookings, imported):
                coverage_option['original_equipment_coverage_option'] = {'blocked_reason': coverage_blocked}
        for booking in bookings:
            template = booking.course_template or reservation.course_template
            category = template.course_type.category if template else None
            courses.append({
                'booking_id': booking.pk, 'can_remove': _can_remove_booking(booking, now),
                **({'recorded_coach_fee': recorded[booking.pk]['coach'] if recorded else None,
                    'coach_fee_decision': (booking.fee_snapshot or {}).get(SNAPSHOT_KEY)}
                   if show_lesson_fees else {}),
                'template_id': booking.course_template_id or reservation.course_template_id,
                'template_name': template.name if template else '',
                'template_duration_hours': template.duration_hours if template else None,
                'course_category_id': category.pk if category else None,
                'course_category_name': category.name if category else '',
                'date': str(booking.date), 'start_time': _editor_time(booking.start_time), 'end_time': _editor_time(booking.end_time),
            })
        result.append({'reservation_id':reservation.pk,'resort':reservation.resort.display_name if reservation.resort else '',
            'resort_id':reservation.resort_id,'resort_options':targets,'resort_blocked_reason':blocked_move,
            'course_type_id':reservation.course_type_id,
            'course_type':reservation.course_type.name if reservation.course_type else '', 'blocked_reason':blocked,
            'number_of_people':reservation.number_of_people,'language':reservation.language,'equipment':reservation.equipment,
            'equipment_assistance_time_slot_id':reservation.equipment_assistance_time_slot_id,
            **({'equipment_purchase_locked':has_paid_assistance(reservation)} if split else {}),
            'is_preferred_coach':reservation.is_preferred_coach,'preferred_coach_id':reservation.preferred_coach_id if reservation.is_preferred_coach else None,
            'coach_fee_known':_coach_fee_known(bookings, imported),'addon_fee':reservation.addon_fee,
            'can_charge_original_zero_coach_fee': (
                can_charge_zero and _zero_designation_can_charge(reservation, bookings, imported=imported, fee_history_imported=fee_history_imported)
            ),
            'waived_coach_fee_template_ids': [row.pk for row in templates if template_waives(waiver_policy, row.pk)],
            'discount_amount':reservation.discount_amount,'ability_level_counts':reservation.ability_level_counts or {reservation.max_ability_level or 'no_exp':reservation.number_of_people},
            'members':[{'id':member.pk,'name':member.display_name} for member in reservation.members.live().all()],
            'courses': courses,
            **coverage_option,
            **source_options(group, reservation, actor),
            **_editor_resort_settings(group, reservation, reservation.resort, templates)})
    return {'items':result, **({'split_purchase_blocked_reason': SPLIT_AMENDMENT_MESSAGE} if split else {})}


def amendment_state(group):
    # Evaluation-only display changes must not invalidate an order amendment preview.
    member_fields = [field.attname for field in MemberDetail._meta.concrete_fields if field.name != 'evaluation_display_name']
    from booking.lesson_member_origins import current_origins
    from booking.models import LearnerProfile
    origins = list(current_origins().filter(
        booking__reservation__group=group, booking__is_deleted=False,
    ).order_by('pk').values('pk', 'booking_id', 'logical_member_id', 'original_member_id',
                            'original_reservation_id', 'revision_id', 'revision__version',
                            'revision__is_deleted', 'evidence_kind'))
    source_members = MemberDetail.all_objects.filter(reservation__group=group).order_by('pk')
    source_state = {
        'origins': origins,
        'members': list(source_members.values(*member_fields)),
        'profiles': list(LearnerProfile.objects.filter(
            pk__in=source_members.values('learner_id'),
        ).order_by('pk').values()),
    } if origins else {}
    return amendment_digest({'order':order_snapshot(group),
        'members':list(MemberDetail.objects.live().filter(reservation__group=group).order_by('pk').values(*member_fields)),
        'payments':list(group.payments.live().order_by('pk').values('pk','status','updated_at')),
        'amendments':list(group.amendments.order_by('pk').values('pk','status','balance_amount','updated_at')),
        **({'lesson_sources': source_state} if origins else {})})


def amendment_closure_warnings(group, items):
    courses = [course for item in items for course in item['courses']]
    days = [course['date'] for course in courses]
    if not days:
        return []
    closures = active_booking_closures(group.client, min(days), max(days))
    if not closures:
        return []
    existing = {
        pk: (template or fallback, day, start, end)
        for pk, template, fallback, day, start, end in Booking.objects.live().filter(
            reservation__group=group, pk__in=[course['booking_id'] for course in courses],
        ).values_list('pk', 'course_template_id', 'reservation__course_template_id', 'date', 'start_time', 'end_time')
    }
    warnings = []
    for item in items:
        if item['resort_change']:  # A move must pass the target closure checks.
            continue
        for course in item['courses']:
            template, day, start, end = (course[key] for key in ('template_id', 'date', 'start_time', 'end_time'))
            if existing.get(course['booking_id']) == (template, day, start, end):
                continue
            if matching_booking_closure(
                closures, day=day, resort_id=item['resort_id'], template_id=template,
                start_time=start, end_time=end,
            ):
                warnings.append(f"{course['template_name']}：{closed_slot_message(day)}（{start:%H:%M}–{end:%H:%M}）")
    return list(dict.fromkeys(warnings))


def hny_amendment_loses_eligibility(group, items, ranges):
    reservations = group.reservations.live().exclude(status__in=('cancelled', 'deleted'))
    discounted_ski = [
        pk for pk, codes in reservations.values_list('pk', 'discount_code')
        if HNY_CODE in codes.upper().split(', ')
    ]
    dates_after_edit = {
        item['reservation_id']: [course['date'] for course in item['courses']]
        for item in items if item['reservation_id'] in discounted_ski
    }
    old_dates = []
    revised_dates = [day for days in dates_after_edit.values() for day in days]
    for pk, day in Booking.objects.live().filter(reservation_id__in=discounted_ski).values_list('reservation_id', 'date'):
        old_dates.append(day)
        if pk not in dates_after_edit:
            revised_dates.append(day)
    return any_lesson_date_is_eligible(ranges, old_dates) and not any_lesson_date_is_eligible(ranges, revised_dates)


def amendment_discount_date_warnings(group, items):
    from django.db.models.functions import Upper
    from booking.models import OrderLoyalty

    discounted = {
        pk: (code, name, amount) for pk, code, name, amount in group.reservations.live().filter(
            pk__in=[item['reservation_id'] for item in items],
        ).exclude(discount_code='').values_list('pk', 'discount_code', 'discount_name', 'discount_amount')
    }
    if not discounted:
        return []

    codes_by_item = {
        pk: [code.strip() for code in stored_codes.upper().split(', ')]
        for pk, (stored_codes, _, _) in discounted.items()
    }
    codes = {code for item_codes in codes_by_item.values() for code in item_codes}
    rules = dict(DiscountCode.objects.filter(client=group.client, lesson_date_ranges__isnull=False)
                 .annotate(normalized_code=Upper('code')).filter(normalized_code__in=codes)
                 .values_list('normalized_code', 'lesson_date_ranges'))
    # Only orders that actually used the new policy carry its original date ranges.
    hny_ranges = (group.booking_contact or {}).get(HNY_ORDER_DATE_RANGES)
    if not any(rules.values()) and not hny_ranges:
        return []
    hny_lost = hny_ranges and HNY_CODE in codes and hny_amendment_loses_eligibility(group, items, hny_ranges)

    original_dates = dict(Booking.objects.live().filter(reservation_id__in=discounted).values_list('pk', 'date'))
    warnings = []
    single_code_warnings = []
    for item in items:
        pk = item['reservation_id']
        changed_dates = {
            course['date'] for course in item['courses'] if course['date'] != original_dates.get(course['booking_id'])
        }
        affected_codes = []
        for code in codes_by_item.get(pk, []):
            if code == HNY_CODE and hny_ranges:
                if hny_lost:
                    affected_codes.append(code)
            elif not lesson_dates_are_eligible(rules.get(code), changed_dates):
                affected_codes.append(code)
        if affected_codes:
            _, name, amount = discounted[pk]
            warning = {
                'reservation_id': pk, 'codes': affected_codes,
                'discount_amount': amount, 'code_discount_amount': None,
            }
            warnings.append(warning)
            if len(codes_by_item[pk]) == 1:
                single_code_warnings.append((warning, '會員紅利／推薦折抵' in name))

    # A course group with one code has an attributable amount unless earlier edits may
    # have combined or changed it. Loyalty is recorded at order level.
    if single_code_warnings and not group.revisions.live().filter(change_type__in=('add', 'modify', 'reduce')).exists():
        reward_amount = OrderLoyalty.objects.live().filter(group=group).values_list('discount_floor', flat=True).first() or 0
        if reward_amount and group.reservations.live().count() != 1:
            return warnings
        for warning, has_reward_name in single_code_warnings:
            if (reward_amount or not has_reward_name) and warning['discount_amount'] >= reward_amount:
                warning['code_discount_amount'] = warning['discount_amount'] - reward_amount
    return warnings


def check_amendment_capacity(group, reservations, items):
    templates = CourseTemplate.objects.in_bulk({course['template_id'] for item in items for course in item['courses']})
    before = {}
    after = {}
    required = set()
    for item in items:
        pk = item['reservation_id']
        before[pk] = {booking_slot(row) for row in reservations[pk].bookings.live()}
        after[pk] = {
            Slot(templates[course['template_id']], course['date'], course['start_time'], course['end_time'], item['resort_id'])
            for course in item['courses']
        }
        if item['resort_change']:
            required.update(after[pk])
    conflicts = reschedule_capacity_conflicts(group.client, before, after, required_slots=required, include_support=True)
    if conflicts:
        raise NotificationConflict(conflicts[0].message_zh)


_ADDON_NOTE = re.compile(r'^第 \d+ 列隨單加購，待後台補記（(.+?)）(?:。[^\n]*)?$', re.MULTILINE)


def _photo_recorded_bookings(group):
    """Lessons with a photography record. Neither import kind stores that item's own amount."""
    recorded, labelled = set(), {}
    for data in Payment.all_objects.filter(reservation_group=group).values_list('DataJSON', flat=True):
        data = data or {}
        recorded.update(row.get('booking_id') for row in data.get('import_photo_addons', []))
        for booking_id, notes in (data.get('import_lesson_notes') or {}).items():
            for label in _ADDON_NOTE.findall(notes if isinstance(notes, str) else ''):
                labelled.setdefault(label, set()).add(int(booking_id))
    if labelled:
        photo_names = set(CourseTemplate.objects.filter(
            course_type__category__client_id=group.client_id,
            course_type__category__service_type=CourseCategory.SERVICE_TYPE_PHOTO,
        ).values_list('name', flat=True))
        for label, booking_ids in labelled.items():
            if '攝影' in label or label in photo_names:
                recorded.update(booking_ids)
    return recorded


def settle_amendment(group, quote, payment, pending):
    """Balance and status a confirmed amendment is saved with. Preview and confirmation both use this.

    pending are the group's outstanding amendments, merged into the balance. Raises ValueError when they cannot be.
    """
    from Client.tenant_settings import order_refund_charge_enabled
    from booking.amendment_workflow import can_rehearse
    from booking.currency import amendment_settlement

    paid = bool((payment and payment.status == 'paid') or (
        can_rehearse(group, payment) and order_refund_charge_enabled(group.client)))
    balance = quote.get('balance_amount', quote['difference_amount']) + sum(row.balance_amount for row in pending) if paid else 0
    status = ('topup_due' if balance > 0 else 'refund_account_due' if balance < 0 else 'no_difference') if paid else 'included_in_order'
    settlement = amendment_settlement(group, quote['previous_total'], quote['new_total'], pending=pending)
    if settlement:
        if paid:
            native = settlement['balance_amount']
            status = 'topup_due' if native > 0 else 'refund_account_due' if native < 0 else 'no_difference'
        else:
            settlement['balance_amount'] = 0
    return {'paid': paid, 'balance': balance, 'status': status, 'settlement': settlement,
            'includes_prior': bool(pending)}


def _check_backfilled_refund(group, items, settlement, difference):
    """An order with protected fee history needs a confirmed receipt for pending refunds."""
    from booking.amendment_workflow import available_refund, cash_amount
    from booking.lesson_coach_fees import order_has_lesson_fee_history
    from booking.models import OrderAmendment

    payment = group.latest_live_payment()
    if not payment or payment.status != 'paid':
        return
    currency, refund = (settlement['currency'], -settlement['difference_amount']) if settlement else ('TWD', -difference)
    # The new row absorbs the open balances, so the refund it will owe is this change plus every open one.
    for row in outstanding_amendments(group):
        row_currency, amount = cash_amount(row)
        if row_currency == currency and type(amount) is int:
            refund -= amount
    if refund <= 0:
        return
    lesson_adjustment = (any(item.get('lesson_coach_fee_adjusted') for item in items)
                         or order_has_lesson_fee_history(group))
    if not (lesson_adjustment or any('original_coach_fee' in item for item in items)
            or OrderAmendment.has_fee_backfill(group)):
        return
    # This includes open refunds absorbed by the new adjustment, even when today's change is a price increase.
    if refund > available_refund(group, payment, currency, require_receipt=True):
        if lesson_adjustment:
            _fail('逐堂調整後待退款不可超過可確認的實收餘額，請先核對原收款及已結清差額。')
        _fail('補登原指定費的訂單，待退款（含本次改單後仍待退的金額）不能超過可確認的實收餘額。'
              '請先核對原收款及已結清差額，或先處理現有待退款，再改單。')


def quote_order_amendment(group,data,actor, *, signed=True):
    if _shared(('cancelled', group.pk), lambda: group.cancellation_requests.filter(
            status__in=['requested','approved','refunded']).exists()):
        raise NotificationConflict('訂單已有取消或退款流程，請先處理完成再修改')
    reservations=dict(_shared(('reservations', group.pk), lambda: {reservation.pk:reservation for reservation in group.reservations.live().select_related(
        'group', 'resort', 'course_type__category', 'course_template__course_type__category',
    )}))
    ids=[change['reservation_id'] for change in data['changes']]
    if len(set(ids))!=len(ids) or any(pk not in reservations for pk in ids):
        _fail('預約必須屬於這張訂單，且不可重複')
    validate_split_amendment(group, data['changes'], reservations)
    moving = any(change.get('resort_id', reservations[change['reservation_id']].resort_id)
                 != reservations[change['reservation_id']].resort_id for change in data['changes'])
    negotiated = next((change['negotiated_difference'] for change in data['changes']
                       if 'negotiated_difference' in change), None)
    if negotiated is not None:
        if not moving or len(ids) != 1:
            _fail('手動協商差額僅適用單一課程組更換雪場。')
        change = data['changes'][0]
        if change.get('reprice_resort'):
            _fail('手動協商差額與依目標雪場另計差額只能選一種。')
    if moving:
        blocked_move = move_block_reason(group)
        if blocked_move:
            raise NotificationConflict(blocked_move)
    if negotiated is not None:
        payment = group.latest_live_payment()
        if reason := negotiated_difference_block_reason(group, payment):
            _fail(reason)
        if negotiated['amount'] < 0:
            from booking.amendment_workflow import available_refund
            if -negotiated['amount'] > available_refund(group, payment, 'TWD', require_receipt=True):
                _fail('協商退款超過可確認的實收餘額，請先核對原收款及已結清差額。')
        reservation = reservations[ids[0]]
        member_ids = change.get('retained_member_ids')
        levels = change.get('ability_level_counts')
        original_levels = reservation.ability_level_counts or {
            reservation.max_ability_level or 'no_exp': reservation.number_of_people,
        }
        if (member_ids is not None and sorted(member_ids) != sorted(reservation.members.live().values_list('pk', flat=True))
                or levels is not None and {key: value for key, value in levels.items() if value}
                != {key: value for key, value in original_levels.items() if value}):
            _fail(_RESORT_NEGOTIATED_CONFLICT)
    imported, fee_history_imported = _amendment_import_flags(group)
    items=[]
    for change in data['changes']:
        reservation = reservations[change['reservation_id']]
        reconciled_addition = validate_lesson_additions(group, reservation, change, actor)
        items.append(_quote_item(group, reservation, change, actor=actor, imported=imported,
                                 fee_history_imported=fee_history_imported,
                                 reconciled_addition=reconciled_addition))
    from booking.models import OrderLoyalty
    locked_discount = _shared(('loyalty', group.pk), lambda: OrderLoyalty.objects.filter(
        group=group).values_list('discount_floor', flat=True).first() or 0)
    revised_discounts = {item['reservation_id']: item['discount_amount'] for item in items}
    if locked_discount > sum(revised_discounts.get(reservation.pk, reservation.discount_amount or 0)
                             for reservation in reservations.values() if reservation.status not in ('deleted', 'cancelled')):
        _fail('已使用的會員紅利及推薦折抵須保留；請確認修改後的折抵金額')
    previous=sum(reservation.payment_amount for reservation in reservations.values() if reservation.status not in {'deleted','cancelled'})
    difference=sum(item['new_amount']-item['previous_amount'] for item in items)
    result={'previous_total':previous,'new_total':previous+difference,'difference_amount':difference,'items':items,
        'status':'preview_only','notice':'只預覽價格；尚未修改訂單、重排教練、寄信、收款或退款。原折抵金額保留，不會重新兌換優惠碼。'}
    if moving:
        check_amendment_capacity(group, reservations, items)
        locations = {item['reservation_id']: item['resort_id'] for item in items}
        resort_ids = [locations.get(pk, row.resort_id) for pk, row in reservations.items()
                      if row.status not in {'cancelled','deleted'}]
        result['payment_review_required'] = payment_resort_review(group, resort_ids)
    from booking.currency import amendment_settlement, foreign_currency
    if negotiated is not None:
        result['negotiated_difference'] = {'system_amount': difference, 'amount': negotiated['amount']}
        result['balance_amount'] = negotiated['amount']
    elif difference==0 and all(item['price_mode']!='standard' for item in items):
        result['preserved_balances']=[]
        for row in _shared(('outstanding-pk', group.pk), lambda: list(outstanding_amendments(group).order_by('pk'))):
            currency=row.currency_snapshot.get('currency')
            if foreign_currency(currency) and 'balance_amount' in row.currency_snapshot:
                result['preserved_balances'].append({'amount':row.currency_snapshot['balance_amount'],'currency':currency})
            else:
                result['preserved_balances'].append({'amount':row.balance_amount,'currency':'TWD'})
    elif _shared(('outstanding-negotiated', group.pk), lambda: outstanding_amendments(group).filter(
        revision__snapshot__adjustment_details__kind=OrderAmendment.NEGOTIATED_RESORT_DIFFERENCE,
    ).exists()):
        raise NotificationConflict('請先結清原有協商差額，再進行會合併待結差額的修改。')
    try:settlement=amendment_settlement(group,previous,previous+difference)
    except ValueError as error:_fail(str(error))
    if settlement:result['settlement']=settlement
    # Every change is checked, not only refunds: a price rise or a zero-difference backfill still stores the
    # pending refund it absorbs, and that must not exceed the confirmable receipt.
    if negotiated is None:
        _check_backfilled_refund(group, items, settlement, difference)
    else:
        _check_backfilled_refund(group, items, None, negotiated['amount'])
    payment = group.latest_live_payment()
    photo_bookings = _shared(('photo', group.pk), lambda: _photo_recorded_bookings(group))
    for item in items:
        # Includes removed lessons: their record still explains the original add-on amount.
        item['photo_recorded'] = not photo_bookings.isdisjoint(
            [course['booking_id'] for course in item['courses']] + item['removed_booking_ids'])
    pending = [] if 'preserved_balances' in result else list(
        _shared(('outstanding', group.pk), lambda: list(outstanding_amendments(group))))
    try:
        outcome = settle_amendment(group, result, payment, pending)
    except ValueError as error:
        _fail(str(error))
    result['breakdown'] = price_breakdown(
        items, previous_total=previous, new_total=previous + difference, settlement=settlement, outcome=outcome,
    )
    if any(item.get('fee_review_blocker') for item in items):
        return {**result, 'quote_token': None}
    if not signed:
        return result
    result['quote_token']=signing.dumps({'actor':actor.pk,'group':group.pk,'state':amendment_state(group),
        'quote':amendment_digest(result),'draft':amendment_digest(data),
        'move_coaches':sorted({item['resort_change']['coach_id'] for item in items
                              if item['resort_change'] and item['resort_change']['coach_id']})},
        salt='snowland.order-amendment',compress=True)
    return result
