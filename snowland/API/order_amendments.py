"""Read-only order-change quotes. Applying/settling an amendment is a separate workflow."""
import copy
import hashlib
import json
import re
from datetime import date, datetime
from types import SimpleNamespace

from django.core import signing
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from Coach.models import Coach
from Control.tenant_memberships import staff_profile
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate, SeasonSetting
from Resorts.models import Campus, EquipmentPricingTier, ResortFee, Resorts
from booking.assessment import UNSUBMITTED_COACH_DRAFT
from booking.capacity import Slot, booking_slot, reschedule_capacity_conflicts
from booking.closures import active_booking_closures, closed_slot_message, matching_booking_closure
from booking.models import Booking, EQUIPMENT_CHOICES, MemberDetail, OrderAmendment, Payment
from booking.course_documents import INSURANCE_RECHECK_STATUSES
from booking.lesson_campus import lesson_campus_id
from booking.operations import order_snapshot, outstanding_amendments
from .admin_permissions import can_negotiate_resort_difference
from .manual_notifications import NotificationConflict
from .order_amendment_breakdown import price_breakdown
from .order_amendment_campus import (
    BOOKING_CAMPUSES, PRICE_MODES, booking_campus_target, check_remaining_groups, check_target_collection,
    cross_campus_targets, ledger_group, resolve_cross_target,
)
from .order_amendment_resorts import (
    check_destination_slots, choose_move_coach, has_location_addons, move_block_reason,
    move_resorts, move_templates, payment_resort_review, vehicle_review,
)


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


class AmendmentCourseInput(StrictInput):
    booking_id=WholeNumber(min_value=1,required=False,allow_null=True)
    template_id=WholeNumber(min_value=1)
    date=serializers.DateField()
    start_time=serializers.TimeField()
    end_time=serializers.TimeField()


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
    amount = serializers.IntegerField(
        min_value=0, max_value=2147483647,
        error_messages={'required': '請填寫原指定費', 'null': '請填寫原指定費',
                        'min_value': '原指定費不可為負數', 'max_value': '原指定費超出可記錄範圍'},
    )
    reason = serializers.CharField(
        max_length=1000,
        error_messages={'required': '請填寫補登理由', 'null': '請填寫補登理由',
                        'blank': '請填寫補登理由', 'max_length': '補登理由須為 1000 字以內'},
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            if data.get('amount') is not None and type(data['amount']) is not int:
                raise serializers.ValidationError({'amount': '原指定費須為台幣整數'})
            if 'reason' in data and not isinstance(data['reason'], str):
                raise serializers.ValidationError({'reason': '請填寫補登理由'})
        return super().to_internal_value(data)


class CrossCampusInput(StrictInput):
    campus_id = WholeNumber(min_value=1, error_messages={'required': '請選擇目標校區'})
    price_mode = serializers.ChoiceField(choices=PRICE_MODES, error_messages={'required': '請選擇價格方式'})
    booking_campus = serializers.ChoiceField(choices=BOOKING_CAMPUSES, error_messages={'required': '請選擇記帳方式'})
    manual_amount = serializers.IntegerField(
        min_value=0, max_value=2147483647, required=False,
        error_messages={'min_value': '手動金額不可為負數', 'max_value': '手動金額超出可記錄範圍'},
    )
    manual_reason = serializers.CharField(
        max_length=1000, required=False,
        error_messages={'blank': '請填寫手動金額理由', 'null': '請填寫手動金額理由',
                        'max_length': '手動金額理由須為 1000 字以內'},
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            if 'manual_amount' in data and type(data['manual_amount']) is not int:
                raise serializers.ValidationError({'manual_amount': '手動金額須為台幣整數'})
            if 'manual_reason' in data and not isinstance(data['manual_reason'], str):
                raise serializers.ValidationError({'manual_reason': '請填寫手動金額理由'})
        return super().to_internal_value(data)

    def validate(self, attrs):
        manual = attrs['price_mode'] == 'manual'
        if manual and ('manual_amount' not in attrs or 'manual_reason' not in attrs):
            raise serializers.ValidationError('手動輸入價格須填寫金額與理由')
        if not manual and ('manual_amount' in attrs or 'manual_reason' in attrs):
            raise serializers.ValidationError('只有手動輸入價格可以填寫金額與理由')
        return attrs


class AmendmentItemInput(StrictInput):
    reservation_id=WholeNumber(min_value=1)
    resort_id=WholeNumber(min_value=1,required=False)
    reprice_resort=serializers.BooleanField(required=False)
    cross_campus = CrossCampusInput(required=False, error_messages={'null': '請選擇價格方式與記帳方式'})
    negotiated_difference = NegotiatedDifferenceInput(required=False, error_messages={'null': '請填寫協商金額與原因'})
    number_of_people=WholeNumber(min_value=1,required=False)
    language=serializers.ChoiceField(choices=['zh','en','yue'],required=False)
    equipment=serializers.ChoiceField(choices=[key for key,_ in EQUIPMENT_CHOICES],allow_null=True,required=False)
    equipment_assistance_time_slot_id=WholeNumber(min_value=1,allow_null=True,required=False)
    is_preferred_coach=serializers.BooleanField(required=False)
    preferred_coach_id=WholeNumber(min_value=1,allow_null=True,required=False)
    replacement_coach_id=WholeNumber(min_value=1,required=False)
    reprice_coach_fee=serializers.BooleanField(required=False)
    original_coach_fee = OriginalCoachFeeInput(required=False, error_messages={'null': '請填寫原指定費與補登理由'})
    discount_amount=WholeNumber(min_value=0,required=False)
    retained_member_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False,allow_empty=True)
    ability_level_counts=serializers.DictField(child=WholeNumber(min_value=0),required=False)
    removed_booking_ids=serializers.ListField(child=WholeNumber(min_value=1),required=False,max_length=100)
    courses=AmendmentCourseInput(many=True,allow_empty=False,max_length=100)


class AmendmentQuoteInput(StrictInput):
    changes=AmendmentItemInput(many=True,allow_empty=False,max_length=50)


def require_negotiated_difference_permission(request, data):
    changes = data.get('changes') if isinstance(data, dict) else None
    if isinstance(changes, list) and any(isinstance(change, dict) and 'negotiated_difference' in change for change in changes):
        if not can_negotiate_resort_difference(request.user, request.tenant):
            raise PermissionDenied('手動協商差額需要「修改與排課」及「對帳與差額」權限')


def require_original_coach_fee_permission(request, data):
    changes = data.get('changes') if isinstance(data, dict) else None
    if isinstance(changes, list) and any(isinstance(change, dict) and 'original_coach_fee' in change for change in changes):
        if not can_record_original_coach_fee(request.user, request.tenant):
            raise PermissionDenied('補登原指定費需要「修改與排課」及「對帳與差額」權限')


def can_record_original_coach_fee(user, tenant):
    # The finance-level gate of manual resort differences, and never someone who also coaches.
    return (can_negotiate_resort_difference(user, tenant)
            and not getattr(staff_profile(user, tenant), 'is_coach', False))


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


def _was_imported(group):
    # The original receipt may have been archived after a later payment.
    return Payment.all_objects.filter(reservation_group=group, DataJSON__has_key='import_fingerprint').exists()


def _coach_fee_known(bookings, imported):
    return all(_lesson_coach_fee_known(booking, imported) for booking in bookings)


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


def _lesson_coach_fee_known(booking, imported):
    return (booking.fee_snapshot or {}).get('coach_fee_known', not imported)


def _recorded_coach_fee(bookings, imported):
    """Designation fees already recorded lesson by lesson. A supplement never changes them."""
    return sum((row.fee_snapshot or {}).get('coach', 0) for row in bookings if _lesson_coach_fee_known(row, imported))


def _supplement_split(reservation, bookings, amount, *, imported):
    """Split the agreed course+designation fees for a supplement; the group total stays the same.

    `amount` is the group total. Only lessons without a recorded fee receive a share.
    Returns the audit rows and, per lesson, the amount the split moves out of the course fee.
    """
    historical = _historical_lesson_fees(reservation, bookings)
    if len(bookings) == 1:
        historical = {pk: {'course': reservation.course_fee, 'coach': reservation.coach_fee} for pk in bookings}
    if len(historical) != len(bookings):
        _fail('這筆舊訂單缺少逐堂原始費用，無法補登原指定費，請先人工核對原單。')
    if amount > reservation.course_fee + reservation.coach_fee:
        _fail('原指定費不可超過原課程費與指定費合計')
    unknown = sorted(pk for pk, row in bookings.items() if not _lesson_coach_fee_known(row, imported))
    recorded = sum(historical[pk]['coach'] for pk in bookings if pk not in unknown)
    if amount < recorded:
        _fail(f'本組已有堂次記錄指定費合計 {recorded} 元，原指定費合計不可低於此金額')
    per_lesson, remainder = divmod(amount - recorded, len(unknown))
    lessons = []
    moved = {}
    for index, pk in enumerate(unknown):
        share = per_lesson + (index < remainder)
        lesson_course = historical[pk]['course'] + historical[pk]['coach'] - share
        if lesson_course < 0:
            _fail('原指定費超過單堂可拆分的原費用，請先人工核對原單。')
        lessons.append({'booking_id': pk, 'course_fee': lesson_course, 'coach_fee': share})
        moved[pk] = share - historical[pk]['coach']
    return lessons, moved


# Lesson fee_snapshot keys describing a supplemented split. At most one is set on a lesson.
# DEFERRED: the original fee is on record, but course/coach fees (and so payroll) are unchanged.
# APPLIED: course/coach fees carry the split; members keep seeing the amounts from before it.
DEFERRED_COACH_FEE = 'deferred_coach_fee'
APPLIED_COACH_FEE = 'supplement_shift'


def _pure_supplement(reservation, existing, change):
    """Whether the draft changes nothing the customer booked, so only fees get recorded."""
    specified = change.get('is_preferred_coach', reservation.is_preferred_coach)
    old_coach_id = reservation.preferred_coach_id if reservation.is_preferred_coach else None
    return (
        'original_coach_fee' in change
        and change.get('resort_id', reservation.resort_id) == reservation.resort_id
        and (specified, change.get('preferred_coach_id', old_coach_id if specified else None))
        == (reservation.is_preferred_coach, old_coach_id)
        and not change.get('replacement_coach_id') and not change.get('removed_booking_ids')
        and change.get('number_of_people', reservation.number_of_people) == reservation.number_of_people
        and change.get('language', reservation.language) == reservation.language
        and change.get('equipment', reservation.equipment) == reservation.equipment
        and change.get('equipment_assistance_time_slot_id', reservation.equipment_assistance_time_slot_id)
        == reservation.equipment_assistance_time_slot_id
        and change.get('discount_amount', int(reservation.discount_amount or 0))
        == int(reservation.discount_amount or 0)
        and sorted(row.get('booking_id') or 0 for row in change['courses']) == sorted(existing)
        and not any(booking_schedule_changed(row, existing[row['booking_id']], reservation.course_template_id)
                    for row in change['courses'])
        and _same_participants(reservation, change)
    )


def _designation_fee(resort, coach, representative, people, language, lessons):
    from booking.api_views import compute_addon_fees_authoritative

    _configured_addons(resort, coach, representative, people, None)
    coach_fee, _, _ = compute_addon_fees_authoritative(
        resort=resort, coach=coach, course_type=representative.course_type, language=language,
        equipment_value=None, people_count=people, bookings_count=lessons, course_template=representative,
    )
    return coach_fee


def _price_note(*, moving, preserve_agreed_price, price_mode, schedule_changed, coach_changed, coach_fee_known,
                keeps_history, cross_campus=False):
    if cross_campus:
        return {
            'preserve': (True, '跨校區沿用原價'),
            'manual': (False, '跨校區手動輸入新的課程應收'),
        }.get(price_mode, (False, '跨校區依新雪場價格重算'))
    if moving:
        if price_mode == 'preserve':
            return True, '換雪場未勾選另計差額'
        return False, '換雪場依目標雪場牌價另計'
    if preserve_agreed_price:
        if price_mode == 'coach_fee':
            return True, '只更換指定教練，另計指定費差額，其他費用不變'
        if price_mode == 'addon_fees':
            return True, '課程條件未變，只計指定費、裝備費或折抵的變動'
        if schedule_changed:
            return True, '只調整上課時間或換同價模板（日期、時長、人數與計價條件不變）'
        if coach_changed:
            return True, ('原指定費未記錄，單改教練保留原議價' if not coach_fee_known
                          else '單改教練未勾選「另計指定教練費差額」，保留原議價')
        return True, '計價條件未變'
    if keeps_history:
        return False, '原有堂次沿用原費用，只加減新增或移除的堂次'
    return False, '課程計價條件已變更，依現行牌價重新計算'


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


def _coach_availability(reservation, courses, change, course_coach_id, *, language, people):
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
    slots = [(course['date'], course['start_time'], course['end_time']) for course in courses]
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

    if reservation.scheduling_locked:
        return {'message': '此課程已鎖定排課。原教練須可排，更換教練前請先解鎖。',
                'blocked': True, 'candidates': []}

    candidates = [candidate.coach for candidate in checks
                  if not candidate.reason_codes and candidate.coach.pk != course_coach_id]
    chosen = next((coach for coach in candidates if coach.pk == replacement), None)
    if chosen:
        return {'message': f'已選候補教練 {chosen.name}（適用此組所有堂次）',
                'blocked': False, 'candidates': [], 'selected_coach_id': chosen.pk}
    if not candidates:
        message = '該時段無教練可排'
    elif replacement:
        message = '所選候補教練已無法接課，請重新選擇'
    elif original_check and set(original_check.reason_codes) & {
        ManualAssignmentReason.ON_LEAVE, ManualAssignmentReason.SCHEDULE_CONFLICT, ManualAssignmentReason.STAFF_LINK_HOLD,
    }:
        message = '原教練與其他課程、休假或保留時段衝突，請選擇候補教練或調整時段'
    else:
        message = '原教練不符合新課程條件，請選擇候補教練或調整時段'
    return {'message': message, 'blocked': True,
            'candidates': [{'id': coach.pk, 'name': coach.name} for coach in candidates]}


def _same_participants(reservation, change):
    """Whether the draft keeps the saved members and ability counts."""
    member_ids = change.get('retained_member_ids')
    levels = change.get('ability_level_counts')
    original = reservation.ability_level_counts or {reservation.max_ability_level or 'no_exp': reservation.number_of_people}
    return ((member_ids is None or sorted(member_ids) == sorted(reservation.members.live().values_list('pk', flat=True)))
            and (levels is None or {key: value for key, value in levels.items() if value}
                 == {key: value for key, value in original.items() if value}))


def _quote_item(group,reservation,change, *, actor, imported=False):
    from booking.api_views import compute_addon_fees_authoritative, representative_course_template, resolve_equipment_assistance_time_slot
    from booking.scheduler import coach_matches_course_template
    if reservation.status in {'completed','cancelled','deleted'} or reservation.shared_course_class_id:
        raise NotificationConflict('完課／取消／刪除課程或跨訂單團體班不能在單一訂單直接改價')
    if not reservation.resort_id or reservation.resort.client_id!=group.client_id:
        _fail('這筆課程缺少可使用的雪場設定')
    resort = reservation.resort
    moving = change.get('resort_id', resort.pk) != resort.pk
    reprice = change.get('reprice_resort', False)
    negotiated = 'negotiated_difference' in change
    cross = change.get('cross_campus')
    target_campus = None
    if reprice and not moving:
        _fail('另計雪場差額須先選擇不同的目標雪場')
    if cross and not moving:
        _fail('跨校區選項須先選擇其他校區的雪場')
    if moving:
        resort = move_resorts(group, reservation).filter(pk=change['resort_id']).first()
        if resort is not None and cross:
            _fail('原校區已開放這個雪場，不需要跨校區選項')
        if resort is None:
            if not Resorts.objects.filter(pk=change['resort_id'], client_id=group.client_id).exists():
                _fail('目標雪場必須屬於同一公司')
            target_campus, resort = resolve_cross_target(group, change, actor)
            if negotiated or 'reprice_resort' in change:
                _fail('跨校區換場請只用價格方式選擇重算、沿用原價或手動輸入')
            reprice = cross['price_mode'] == 'recalculate'
    manual_price = bool(target_campus and cross['price_mode'] == 'manual')
    preserve_resort_price = moving and not reprice and not manual_price
    teaching_campus_id = (target_campus.pk if target_campus
                          else group.campus_id if moving else lesson_campus_id(group, resort.pk))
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
    if bool(coach_id)!=specified:
        _fail('指定教練時須選擇教練；不指定時請清除指定教練編號')
    existing={booking.pk:booking for booking in reservation.bookings.live().all()}
    # A pure supplement keeps the saved schedule, so the coach's current availability is irrelevant.
    supplement_only = _pure_supplement(reservation, existing, change)
    coach=None
    if specified and supplement_only:
        coach = Coach.objects.filter(pk=coach_id, client=group.client).first()
    elif specified:
        candidates=Coach.objects.filter(pk=coach_id,client=group.client).exclude(availability_status='unavailable')
        if not (reservation.is_preferred_coach and reservation.preferred_coach_id==coach_id):
            candidates=candidates.filter(customer_selectable=True)
        if teaching_campus_id:candidates=candidates.filter(campuses__id=teaching_campus_id)
        coach=candidates.filter(coachresort__resort=resort).distinct().first()
        if not coach or language not in coach.languages:
            _fail('這位教練不符合校區、雪場、語言或開放指定條件')
    coach_fee_known = _coach_fee_known(existing.values(), imported)
    supplement = change.get('original_coach_fee')
    supplemented_lessons, supplemented_moves = [], {}
    if supplement:
        if coach_fee_known:
            _fail('這組課程已有原指定費紀錄，不能再補登')
        if moving:
            _fail('更換雪場時不能同時補登原指定費，請分開處理')
        supplemented_lessons, supplemented_moves = _supplement_split(
            reservation, existing, supplement['amount'], imported=imported,
        )
        coach_fee_known = True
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
        # A designated coach who cannot follow to another campus must not force a recalculation.
        not same_price_basis or (coach_changed and not target_campus) or removed_ids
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
        template=template_source.select_related('course_type__category').prefetch_related('resorts','allowed_coaches','sessions').filter(
            pk=item['template_id'],course_type__category__client=group.client).first()
        if not template or (template.resorts.exists() and not template.resorts.filter(pk=resort.pk).exists()):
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
    if dates_changed or moving:
        ordered=sorted((course['date'],course['start_time'],course['end_time']) for course in courses)
        if any(left[0]==right[0] and left[2]>right[1] for left,right in zip(ordered,ordered[1:])):
            _fail('同一組的上課時段不可重疊')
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
        availability = _coach_availability(reservation, courses, change, requested_coach_id, language=language, people=people)
        if availability.get('selected_coach_id'):
            specified, coach_id, coach = False, None, None
            coach_changed = reservation.is_preferred_coach
    elif coach and not moving and not supplement_only and any(not coach_matches_course_template(coach, template) or
                       template.allowed_coaches.exists() and not template.allowed_coaches.filter(pk=coach.pk).exists()
                       for template in templates):
        _fail('指定教練不符合這個課程模板的等級或名單')
    representative = representative_course_template(templates)
    course_type = representative.course_type
    # A simultaneous coach change continues to use the existing pricing rules.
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
    preserve_agreed_price = time_only_change or (not moving and same_course_basis and same_slots
                             and (same_price_basis or coach_changed or equipment_changed))
    if not coach_fee_known and (change.get('reprice_coach_fee') or (coach_changed and not preserve_agreed_price)):
        _fail('原指定費金額未知。請先人工核對原單，或單獨更換教練以保留原議價。')
    price_mode='standard'
    coach_fee_change=None
    # The recorded fees stay the pricing basis. A supplement reaches them only in the preserved branch,
    # so a recalculation never carries the supplemented figure into the new price.
    previous_course_fee, previous_coach_fee = reservation.course_fee, reservation.coach_fee
    equipment_slot_id = slot_id
    equipment_slot_label = reservation.equipment_assistance_time_label
    if not preserve_agreed_price or equipment_changed or schedule_changed:
        try:
            equipment_slot, equipment_slot_label = resolve_equipment_assistance_time_slot(resort,equipment,slot_id,
                duration_hours=templates[0].duration_hours,session_start_time=courses[0]['start_time'],course_template_id=templates[0].pk)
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
            campus_id=teaching_campus_id,
        )
        _configured_addons(resort, coach, representative, people, equipment)
        standard_coach, standard_language, standard_equipment = compute_addon_fees_authoritative(
            resort=resort, coach=coach, course_type=course_type, language=language,
            equipment_value=equipment, people_count=people, bookings_count=len(courses), course_template=representative,
        )
        lesson_fees = [_lesson_fee(resort, template, people, row['date']) for template,row in zip(templates,courses)]
        target_standard = sum(lesson_fees) + standard_coach + standard_language + standard_equipment + (addon_fee or 0)
        resort_change = {
            'previous_id': reservation.resort_id, 'previous_name': reservation.resort.display_name,
            'new_id': resort.pk, 'new_name': resort.display_name, 'reprice': reprice,
            'standard_amount': target_standard, 'standard_difference': target_standard - discount - reservation.payment_amount,
            'coach_id': assigned_coach.pk if assigned_coach else None, 'coach_name': assigned_coach.name if assigned_coach else '',
            'vehicle': vehicle_review(
                group, reservation, resort, existing.values(), courses, will_be_scheduled=bool(assigned_coach),
                target_campus_id=target_campus.pk if target_campus else None,
            ),
        }
        if target_campus:
            designated = reservation.preferred_coach if reservation.is_preferred_coach else None
            resort_change.update({
                'previous_campus_name': group.campus.name, 'new_campus_name': target_campus.name,
                'dropped_designated_coach': designated.name if designated and not designated.campuses.filter(
                    pk=target_campus.pk).exists() else '',
                'cross_campus': {
                    'source_campus_id': group.campus_id, 'source_campus_name': group.campus.name,
                    'target_campus_id': target_campus.pk, 'target_campus_name': target_campus.name,
                    'price_mode': cross['price_mode'], 'booking_campus': cross['booking_campus'],
                    'manual_amount': cross.get('manual_amount'),
                },
            })
        if manual_price:
            price_mode = 'manual'
            # The agreed amount replaces the total. Fee fields stay consistent so a later save keeps it.
            coach_fee = standard_coach if coach_changed else reservation.coach_fee
            language_fee = standard_language if language != reservation.language else reservation.language_fee
            equipment_fee = (standard_equipment if equipment != reservation.equipment
                             else reservation.equipment_rental_fee)
            other_fees = coach_fee + language_fee + equipment_fee + (addon_fee or 0)
            course_fee = cross['manual_amount'] + discount - other_fees
            if course_fee < 0:
                _fail(f'手動金額不可低於 {other_fees - discount} 元（指定費、語言、裝備與加購合計扣除原折抵）')
            for index, course in enumerate(courses):
                course['fee_snapshot'] = {
                    key: total // len(courses) + (index < total % len(courses))
                    for key, total in (('course', course_fee), ('coach', coach_fee))
                }
        elif reprice:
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
        moved = {pk: (row.fee_snapshot or {}).get(DEFERRED_COACH_FEE) or 0 for pk, row in existing.items()}
        for pk, amount in supplemented_moves.items():
            moved[pk] += amount
        reprice_coach = coach_changed and change.get('reprice_coach_fee')
        # An unspecified order keeps its recorded fees: payroll reads a positive coach fee as a designation.
        apply_split = bool(reprice_coach or (supplement and specified))
        if apply_split:
            previous_course_fee -= sum(moved.values())
            previous_coach_fee += sum(moved.values())
            course_fee, coach_fee = previous_course_fee, previous_coach_fee
        if reprice_coach:
            if price_mode == 'preserve':
                price_mode = 'coach_fee'
            coach_fee = _designation_fee(reservation.resort, coach, representative, people, language, len(courses))
            coach_fee_change={'previous_fee':previous_coach_fee,'new_fee':coach_fee,'difference_amount':coach_fee-previous_coach_fee}
        purchased = equipment == 'purchaseAssistanceTime'
        if purchased and reservation.equipment != 'purchaseAssistanceTime':
            _configured_addons(resort, None, templates[0], people, equipment, preserve_coach_fee=True)
            equipment_fee = int(ResortFee.get_equipment_fee(resort, people))
        elif not purchased and reservation.equipment == 'purchaseAssistanceTime':
            equipment_fee = 0
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, course in enumerate(courses):
            pk=course['booking_id']
            snapshot=existing[pk].fee_snapshot
            if pk in supplemented_moves:
                # A single legacy lesson may have no snapshot of its own yet.
                row = next(row for row in supplemented_lessons if row['booking_id'] == pk)
                snapshot={**(snapshot or {}), 'course': row['course_fee'] + supplemented_moves[pk],
                          'coach': row['coach_fee'] - supplemented_moves[pk], 'coach_fee_known': True}
            if snapshot is not None and apply_split and moved.get(pk):
                snapshot={**snapshot, 'course': snapshot['course'] - moved[pk], 'coach': snapshot['coach'] + moved[pk]}
                snapshot.pop(DEFERRED_COACH_FEE, None)
                if coach_fee_change is None:
                    snapshot[APPLIED_COACH_FEE] = moved[pk]
            elif pk in supplemented_moves:
                snapshot[DEFERRED_COACH_FEE] = moved[pk]
            if coach_fee_change and snapshot is not None:
                snapshot={**snapshot,'coach':per_lesson + (index < remainder)}
                snapshot.pop(APPLIED_COACH_FEE, None)
            course['fee_snapshot']=snapshot
    elif same_price_basis and not coach_changed:
        course_fee,coach_fee,language_fee,equipment_fee=reservation.course_fee,reservation.coach_fee,reservation.language_fee,reservation.equipment_rental_fee
        historical = _historical_lesson_fees(reservation, existing)
        if any(pk not in historical for pk in removed_ids):
            _fail('這筆舊訂單缺少要移除堂次的原始價格，請先人工核對；系統不會以現行價格代算退款')
        for pk in removed_ids:
            course_fee -= historical[pk]['course']
            coach_fee -= historical[pk]['coach']
        for course, template in zip(courses, templates):
            pk = course['booking_id']
            if pk is not None:
                course['fee_snapshot'] = historical.get(pk)
                if pk in supplemented_moves:
                    snapshot = historical.get(pk) or existing[pk].fee_snapshot or {}
                    course['fee_snapshot'] = {**snapshot, 'coach_fee_known': True,
                                              DEFERRED_COACH_FEE: supplemented_moves[pk]}
                continue
            if not template.is_active:
                _fail('課程模板已停用，請先確認可使用的課程與定價')
            _configured_addons(reservation.resort, coach, template, people, None)
            lesson_fee = _lesson_fee(reservation.resort, template, people, course['date'])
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
        preserve_imported_coach_fee = imported and not coach_changed
        _configured_addons(reservation.resort,coach,representative,people,equipment,
                           preserve_coach_fee=preserve_imported_coach_fee)
        coach_fee,language_fee,equipment_fee=compute_addon_fees_authoritative(resort=reservation.resort,coach=coach,course_type=course_type,
            language=language,equipment_value=equipment,people_count=people,bookings_count=len(courses),course_template=representative)
        if preserve_imported_coach_fee:
            historical = _historical_lesson_fees(reservation, existing)
            if any(pk not in historical for pk in removed_ids):
                _fail('這筆舊訂單缺少要移除堂次的原始指定費，請先人工核對。')
            coach_fee = reservation.coach_fee - sum(historical[pk]['coach'] for pk in removed_ids)
        per_lesson, remainder = divmod(coach_fee, len(courses))
        for index, (course, template) in enumerate(zip(courses, templates)):
            course['fee_snapshot'] = {'course': _lesson_fee(reservation.resort, template, people, course['date']),
                                      'coach': per_lesson + (index < remainder)}
        course_fee = sum(course['fee_snapshot']['course'] for course in courses)
    if price_mode in ('standard', 'manual') and (imported or addon_fee is not None):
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
            if supplement:
                snapshot['coach_fee_known'] = True
            # An imported designation fee carried into the new price still shows to members as before.
            if not coach_changed and old_snapshot.get(APPLIED_COACH_FEE):
                snapshot[APPLIED_COACH_FEE] = old_snapshot[APPLIED_COACH_FEE]
            course['fee_snapshot'] = snapshot
            snapshots.append(snapshot)
        if addon_fee is not None and snapshots:
            # Keep the add-on total even when its original lesson is removed.
            allocated = sum(snapshot['addon'] or 0 for snapshot in snapshots)
            if allocated != addon_fee or all(snapshot['addon'] is None for snapshot in snapshots):
                snapshots[0]['addon'] = (snapshots[0]['addon'] or 0) + addon_fee - allocated
    subtotal=course_fee+coach_fee+language_fee+equipment_fee+(addon_fee or 0)
    new_amount=subtotal-discount
    if moving and price_mode == 'preserve':
        new_amount = reservation.payment_amount
    elif preserve_agreed_price:
        new_amount = (reservation.payment_amount + (coach_fee - previous_coach_fee)
                      + (equipment_fee - reservation.equipment_rental_fee) - (discount - old_discount))
    if price_mode!='preserve' and (new_amount < 0 or (not preserve_agreed_price and discount > subtotal)):
        _fail('原折抵金額超過修改後總價，請先核對並調整折抵金額')
    kept, note = _price_note(
        moving=moving, preserve_agreed_price=preserve_agreed_price, price_mode=price_mode,
        schedule_changed=schedule_changed, coach_changed=coach_changed, coach_fee_known=coach_fee_known,
        keeps_history=same_price_basis and not coach_changed, cross_campus=bool(target_campus),
    )
    if supplement and not preserve_agreed_price:
        note += '；補登的原指定費只留紀錄，不計入新價格'
    elif supplement and coach_fee_change is None:
        note += '；原指定費僅補登拆分，不計指定費收退'
    # Lesson by lesson: recorded designation fees stay designation fees even while others are unknown.
    previous_known = _recorded_coach_fee(existing.values(), imported)
    known = (_recorded_coach_fee([existing[row['booking_id']] for row in courses if row['booking_id']], imported)
             + sum((row.get('fee_snapshot') or {}).get('coach', 0) for row in courses if not row['booking_id']))
    changed_documents=moving or dates_changed or any(course['date']!=existing[course['booking_id']].date or course['template_id']!=(existing[course['booking_id']].course_template_id or reservation.course_template_id) for course in courses)
    retained=change.get('retained_member_ids')
    reviewed_members=[member for member in reservation.members.live().all() if retained is None or member.pk in retained] if changed_documents else []
    return {'reservation_id':reservation.pk,'number_of_people':people,'language':language,'equipment':equipment,
        'resort_id':resort.pk,'resort_change':resort_change,'equipment_assistance_time_slot_id':equipment_slot_id,
        'is_preferred_coach':specified,'preferred_coach_id':coach_id,'courses':courses,'removed_booking_ids':removed_ids,
        'representative_template_id': representative.pk, 'course_type_id': course_type.pk,
        'coach_availability': availability,
        'course_documents_changed':changed_documents,'course_fee':course_fee,'coach_fee':coach_fee,'addon_fee':addon_fee,
        'language_fee':language_fee,'equipment_fee':equipment_fee,'discount_amount':discount,'previous_amount':reservation.payment_amount,
        'new_amount':new_amount,'price_basis_changed':moving or dates_changed or not same_price_basis or (coach_changed and not preserve_agreed_price),
        'price_mode':price_mode,'coach_fee_change':coach_fee_change,
        'previous_fees': {'course': previous_course_fee, 'coach': previous_coach_fee, 'addon': reservation.addon_fee,
                          'equipment': reservation.equipment_rental_fee, 'language': reservation.language_fee,
                          'discount': old_discount},
        'photography': course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO,
        'coach_fee_known': coach_fee_known, 'keeps_agreed_price': kept, 'price_note': note,
        'previous_known_coach_fee': previous_known, 'known_coach_fee': known, 'supplement_only': supplement_only,
        **({'original_coach_fee': {'amount': supplement['amount'], 'recorded_course_fee': reservation.course_fee,
                                   'recorded_coach_fee': reservation.coach_fee, 'lessons': supplemented_lessons}}
           if supplement else {}),
        **({'equipment_assistance_time_label': equipment_slot_label} if price_mode == 'addon_fees' else {}),
        'participant_review_required':people!=reservation.number_of_people,
        'discount_changed':discount!=old_discount,'ability_level_counts':change.get('ability_level_counts'),
        'retained_member_ids':change.get('retained_member_ids'),
        'waiver_resign_count':sum(bool(member.waiver_signature or member.waiver_completed_at) for member in reviewed_members),
        'insurance_recheck_count':sum(member.insurance_processing_status in INSURANCE_RECHECK_STATUSES for member in reviewed_members)}


def amendment_digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()


def _editor_resort_settings(group, reservation, resort, templates, *, campus_id=None, keep_coach=False):
    from Resorts.models import EquipmentAssistanceTimeSlot
    coaches = Coach.objects.filter(client=group.client, coachresort__resort=resort).exclude(availability_status='unavailable')
    campus_id = campus_id or lesson_campus_id(group, resort.pk if resort else None)
    if campus_id:
        coaches = coaches.filter(campuses=campus_id)
    coaches = list(coaches.filter(Q(customer_selectable=True) | Q(pk=reservation.preferred_coach_id)).distinct())
    rows = [{'id':coach.pk,'name':coach.name,'customer_selectable':coach.customer_selectable} for coach in coaches]
    # The saved designation stays visible after the coach stops being available, so a record-only edit keeps it.
    if (keep_coach and reservation.is_preferred_coach and reservation.preferred_coach_id
            and reservation.preferred_coach_id not in {coach.pk for coach in coaches}):
        saved = Coach.objects.filter(client=group.client, pk=reservation.preferred_coach_id).first()
        if saved:
            rows.append({'id':saved.pk,'name':saved.name,'customer_selectable':saved.customer_selectable,
                         'unavailable':True})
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
        'coaches': rows,
        'equipment_slots': [
            {'id':slot.pk,'name':slot.display_label()} for slot in EquipmentAssistanceTimeSlot.objects.filter(
                resort=resort,is_active=True,equipment_option='purchaseAssistanceTime',
            )
        ],
    }


def amendment_editor_options(group, actor):
    result=[]
    imported = _was_imported(group)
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
        cross_targets = []
        if not (blocked or blocked_move) and reservation.resort_id and reservation.resort.client_id == group.client_id:
            for campus, resort in [
                *((None, resort) for resort in move_resorts(group, reservation).order_by('display_name', 'pk')),
                *cross_campus_targets(group, reservation, actor),
            ]:
                candidates = list(move_templates(reservation, resort).select_related('course_type__category').prefetch_related('sessions'))
                if not candidates:
                    continue
                option = {'id':resort.pk,'name':resort.display_name, **_editor_resort_settings(
                    group, reservation, resort, candidates, campus_id=campus.pk if campus else group.campus_id)}
                if campus:
                    cross_targets.append({**option, 'campus_id': campus.pk, 'campus_name': campus.name})
                else:
                    targets.append(option)
        courses = []
        for booking in bookings:
            template = booking.course_template or reservation.course_template
            category = template.course_type.category if template else None
            courses.append({
                'booking_id': booking.pk, 'can_remove': _can_remove_booking(booking, now),
                'template_id': booking.course_template_id or reservation.course_template_id,
                'template_name': template.name if template else '',
                'template_duration_hours': template.duration_hours if template else None,
                'course_category_id': category.pk if category else None,
                'course_category_name': category.name if category else '',
                'date': str(booking.date), 'start_time': _editor_time(booking.start_time), 'end_time': _editor_time(booking.end_time),
            })
        result.append({'reservation_id':reservation.pk,'resort':reservation.resort.display_name if reservation.resort else '',
            'resort_id':reservation.resort_id,'resort_options':targets,'cross_campus_options':cross_targets,
            'campus_name':group.campus.name if group.campus_id else '','resort_blocked_reason':blocked_move,
            'course_type_id':reservation.course_type_id,
            'course_type':reservation.course_type.name if reservation.course_type else '', 'blocked_reason':blocked,
            'number_of_people':reservation.number_of_people,'language':reservation.language,'equipment':reservation.equipment,
            'equipment_assistance_time_slot_id':reservation.equipment_assistance_time_slot_id,
            'is_preferred_coach':reservation.is_preferred_coach,'preferred_coach_id':reservation.preferred_coach_id if reservation.is_preferred_coach else None,
            'coach_fee_known':_coach_fee_known(bookings, imported),'addon_fee':reservation.addon_fee,
            'recorded_course_and_coach_fee': reservation.course_fee + reservation.coach_fee,
            'recorded_lesson_coach_fee': _recorded_coach_fee(bookings, imported),
            'discount_amount':reservation.discount_amount,'ability_level_counts':reservation.ability_level_counts or {reservation.max_ability_level or 'no_exp':reservation.number_of_people},
            'members':[{'id':member.pk,'name':member.display_name} for member in reservation.members.live().all()],
            'courses': courses,
            **_editor_resort_settings(group, reservation, reservation.resort, templates, keep_coach=True)})
    return {'items':result}


def amendment_state(group):
    # Evaluation-only display changes must not invalidate an order amendment preview.
    member_fields = [field.attname for field in MemberDetail._meta.concrete_fields if field.name != 'evaluation_display_name']
    return amendment_digest({'order':order_snapshot(group),
        'members':list(MemberDetail.objects.live().filter(reservation__group=group).order_by('pk').values(*member_fields)),
        'payments':list(group.payments.live().order_by('pk').values('pk','status','updated_at')),
        'amendments':list(group.amendments.order_by('pk').values('pk','status','balance_amount','updated_at'))})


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
    conflicts = reschedule_capacity_conflicts(group.client, before, after, required_slots=required)
    if conflicts:
        raise NotificationConflict(conflicts[0].message_zh)


def _check_supplement_refund(group, payment, previous, difference):
    """A refund after a supplemented fee, merged with open balances, stays within the confirmable receipt."""
    from booking.amendment_workflow import available_refund
    from booking.currency import amendment_settlement

    pending = list(outstanding_amendments(group))
    try:
        merged = amendment_settlement(group, previous, previous + difference, pending=pending)
    except ValueError as error:
        _fail(str(error))
    currency, balance = ((merged['currency'], merged['balance_amount']) if merged
                         else ('TWD', difference + sum(row.balance_amount for row in pending)))
    if balance < 0 and -balance > available_refund(group, payment, currency, require_receipt=True):
        _fail('補登指定費後的待退款（含原有未結差額）超過可確認的實收餘額，請先核對原收款及已結清差額。')


def _check_preserved_refunds(group, payment):
    """A supplement leaving older refunds open must not leave them above the confirmable receipt."""
    from booking.amendment_workflow import available_refund, cash_amount, payment_allows_workflow
    from booking.currency import format_payment_amount

    if not payment_allows_workflow(group, payment):
        return
    due = {}
    for row in outstanding_amendments(group):
        currency, amount = cash_amount(row)
        if amount < 0:
            due[currency] = due.get(currency, 0) - amount
    for currency, total in due.items():
        available = available_refund(group, payment, currency, require_receipt=True)
        if total > available:
            _fail(f'原有待退款 {currency} {format_payment_amount(total, currency)} 超過可確認的實收餘額 '
                  f'{currency} {format_payment_amount(available, currency)}，不能補登。'
                  '請先到「對帳與差額」核對原收款及原有待退款。')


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


def quote_order_amendment(group,data,actor, *, signed=True):
    if group.cancellation_requests.filter(status__in=['requested','approved','refunded']).exists():
        raise NotificationConflict('訂單已有取消或退款流程，請先處理完成再修改')
    reservations={reservation.pk:reservation for reservation in group.reservations.live().select_related(
        'group', 'resort', 'course_type__category', 'course_template__course_type__category',
    )}
    ids=[change['reservation_id'] for change in data['changes']]
    if len(set(ids))!=len(ids) or any(pk not in reservations for pk in ids):
        _fail('預約必須屬於這張訂單，且不可重複')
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
        if not _same_participants(reservations[ids[0]], change):
            _fail(_RESORT_NEGOTIATED_CONFLICT)
    imported = _was_imported(group)
    items=[_quote_item(group,reservations[change['reservation_id']],change,actor=actor,imported=imported)
           for change in data['changes']]
    from booking.models import OrderLoyalty
    locked_discount = OrderLoyalty.objects.filter(group=group).values_list('discount_floor', flat=True).first() or 0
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
        ledger_campus = booking_campus_target(items)
        if ledger_campus:
            check_remaining_groups(ledger_campus, reservations, locations)
        for item in items:
            if cross := item['resort_change'] and item['resort_change'].get('cross_campus'):
                check_target_collection(group, Campus.objects.get(pk=cross['target_campus_id']),
                                        Resorts.objects.get(pk=item['resort_id']))
        result['payment_review_required'] = payment_resort_review(
            group, resort_ids, destination=ledger_group(group, ledger_campus) if ledger_campus else None)
    from booking.currency import amendment_settlement, foreign_currency
    if negotiated is not None:
        result['negotiated_difference'] = {'system_amount': difference, 'amount': negotiated['amount']}
        result['balance_amount'] = negotiated['amount']
    elif difference==0 and all(item['price_mode']!='standard' for item in items):
        result['preserved_balances']=[]
        for row in outstanding_amendments(group).order_by('pk'):
            currency=row.currency_snapshot.get('currency')
            if foreign_currency(currency) and 'balance_amount' in row.currency_snapshot:
                result['preserved_balances'].append({'amount':row.currency_snapshot['balance_amount'],'currency':currency})
            else:
                result['preserved_balances'].append({'amount':row.balance_amount,'currency':'TWD'})
    elif outstanding_amendments(group).filter(
        revision__snapshot__adjustment_details__kind=OrderAmendment.NEGOTIATED_RESORT_DIFFERENCE,
    ).exists():
        raise NotificationConflict('請先結清原有協商差額，再進行會合併待結差額的修改。')
    try:settlement=amendment_settlement(group,previous,previous+difference)
    except ValueError as error:_fail(str(error))
    if settlement:result['settlement']=settlement
    payment = group.latest_live_payment()
    paid = bool(payment and payment.status == 'paid')
    photo_bookings = _photo_recorded_bookings(group)
    for item in items:
        # Includes removed lessons: their record still explains the original add-on amount.
        item['photo_recorded'] = not photo_bookings.isdisjoint(
            [course['booking_id'] for course in item['courses']] + item['removed_booking_ids'])
    result['breakdown'] = price_breakdown(
        items, previous_total=previous, new_total=previous + difference, settlement=settlement, paid=paid,
    )
    supplementing = any('original_coach_fee' in item for item in items)
    if 'preserved_balances' in result:
        if supplementing:
            _check_preserved_refunds(group, payment)
    elif paid and (supplementing or OrderAmendment.has_fee_supplement(group)):
        _check_supplement_refund(group, payment, previous, difference)
    if not signed:
        return result
    result['quote_token']=signing.dumps({'actor':actor.pk,'group':group.pk,'state':amendment_state(group),
        'quote':amendment_digest(result),'draft':amendment_digest(data),
        'move_coaches':sorted({item['resort_change']['coach_id'] for item in items
                              if item['resort_change'] and item['resort_change']['coach_id']})},
        salt='snowland.order-amendment',compress=True)
    return result
