from .tenant_scope import require_open_booking_resorts, resort_for_course, selected_coach_for_school
from Client.tenant_settings import (
    booking_discount_settings, gateway_settings, google_client_id, minor_insurance_first_lesson_date, module_enabled,
)
from Control.tenant_memberships import staff_profile
from Client.memberships import member_profile as school_member_profile
"""
重構後的 API Views - RESTful 架構

從原本的 API(request, tunnel) 拆分成獨立的 ViewSet
"""
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework import status
from django.shortcuts import get_object_or_404
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator
from django.db import connection, transaction
from django.db.utils import OperationalError, ProgrammingError
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.contrib.auth import authenticate, login
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import validate_email
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from collections import deque
from datetime import datetime, time as dt_time, timedelta
import logging
import json
import re
from hashlib import sha256
from pathlib import Path
from traceback import extract_tb
from uuid import UUID

from Client.models import Client, SiteContent
from Client.outbound_email import record_email_failure, send_tenant_email
from Client.coach_profiles import read_coach_profile
from Client.coach_reviews import public_coach_reviews
from Coach.employment import (
    COACH_UNAVAILABLE_MESSAGE, CoachOutsideEmployment, is_employed_on, require_coach_employment,
)
from Coach.models import (
    Coach, CoachResort, CoachCourseLevel, CoachLeaveRequest,
    ABILITY_LEVEL_CHOICES, normalize_ability_level, normalize_ability_levels,
)
from Resorts.models import Resorts, ResortFee, EquipmentAssistanceTimeSlot, Campus
from Coursekit.models import CourseType, CourseTemplate, SeasonSetting, CourseCategory, CourseSession, CoursePricing, DiscountCode
from .models import (
    Booking, CheckoutSubmission, CourseEvaluation, CourseMedia, MemberDetail, MemberProfile, Payment, Reservation,
    ReservationGroup, SharedCourseClass, StaffBookingLink, ParticipantInvitation, NotificationDelivery,
)
from Control.views import login_required_control
from .funcNewebpay import neweb_pay_request
from .legal_documents import INSURANCE_NOTICE_LOCATION_KEY, get_current_insurance_notice, get_current_waiver, course_waiver_revision
from .pre_course_questions import required_answers_complete, saved_section_answers, section_questions, validate_answers
from .assessment import RUBRIC_LOCATION, has_coach_draft, learning_reports, public_coach_assessment
from .course_timing import course_timezone, ended_sessions, lesson_ends_at
from .coach_pre_course_summary import COACH_SUMMARY_LOCATION, experience_assessment_enabled
from .capacity import (
    PAYMENT_CAPACITY_CODE, Slot, capacity_payment_hold, cart_booking_slots, checkout_booking_conflicts,
    coach_leave_dates, customer_coach_occupancy, PrivateCoachAvailability, party_limit_message, parse_booking_time, shared_class_unavailable,
    slot_conflict_response, slot_reason, slot_unavailable_reasons, template_open_on,
)
from .closures import active_booking_closures
from .checkout_policies import checkout_policy_payload, accepted_checkout_policies
from .designated_coach_transfer import (
    CoachTransferPlanner, TRANSFER_UNAVAILABLE, apply_coach_transfers, lock_and_plan_transfers,
)
from .discount_usage import rebuild_discount_usage, record_checkout_discount_usage
from .discount_dates import (
    HNY_BOOKING_DEADLINE, HNY_ORDER_DATE_RANGES, any_lesson_date_is_eligible, discount_date_error,
    hny_order_date_notice, lesson_dates_are_eligible, uses_hny_order_lesson_dates,
)
from .media_files import course_media_url, private_file_response
from .insurance_identity import (
    ID_CONFLICT, ID_LOCKED, ID_REQUIRED, ID_TYPES, identity_changes_locked, identity_deductions,
    identity_version, infer_insurance_id_type, inferred_identity_fields_for_save, insurance_id_ready,
    insurance_id_type_for_display, insurance_id_type_missing, insurance_id_valid, mask_id_number,
    normalize_id_number, stored_identity_fields,
)
from .insurance_cutoff import (
    INSURANCE_CUTOFF_MESSAGE, INSURANCE_ONLY_FIELDS, changes_insurance_fields, insurance_cutoff_date,
    insurance_intake_closed, preserve_insurance_intake, record_insurance_processing, with_insurance_history,
)
from .lesson_member_origins import evidence_bookings, evidence_dates, evidence_members, live_origins, prefetch_member_origins
from .participant_forms import GUARDIAN_AGE_LIMIT, insurance_details_complete, participant_age, signer_details_complete
from .insurance_order_sync import (
    FORM_VERSION_KEY, PENDING_KEY, SHARED_FIELDS, STALE_FORM, form_version, lock_order,
    selected_places, sync_order_insurance,
)
from .insurance_eligibility import (
    RESIDENCY_CHOICES, RESIDENCY_KEY, has_protected_insurance, insurance_operation_block,
    insurance_submission_locked, member_insurance_eligibility,
)
from .participant_invitations import InvitationError, accept_invitation, binding_status, check_invitation, issue_invitation
from .payment_access import can_access_payment, payment_url_for_group
from .staff_link_snapshot import public_staff_cart_snapshot, staff_cart_course_names
from .lesson_coach_fees import STAFF_FEE_KEY, cart_lesson_fees, policy_for, template_waives
from .staff_link_holds import release_holds, transfer_hold_requirement
from .newebpay_settings import order_card_allowed, order_gateway
from .password_reset_email import build_password_reset_message
from .scheduling_metrics import Source as SchedulingSource, collect_scheduling_metrics, measure_scheduling
from .trails import trail_names_as_list
from snowland.settings import RUN_HOST


logger = logging.getLogger(__name__)


class PriceCalculationError(Exception):
    """價格計算失敗（缺設定、人數超過上限、找不到雪場/模板等）"""
    pass


class TenantResolutionError(Exception):
    """租戶解析失敗:URL 沒給 client_code 且系統內有 0 或多於 1 個 active client"""
    pass


PENDING_COACH_CONFIRMATION_MESSAGE = '訂單已建立，但部分課程需要教練確認接課，確認前暫不開放付款。'
SCHEDULING_FAILED_PAYMENT_MESSAGE = '訂單已建立但自動排課失敗，確認排課前暫不開放付款。'


SUPPORT_CONFIRMATION_CODE = 'awaiting_support_confirmation'
UNASSIGNED_STATUSES = ('created', 'manual_assignment_needed')


def support_confirmation_message(tenant):
    """Customer wording: LINE only when the tenant published a LINE link."""
    from Client.site_footer import tenant_has_line_contact

    contact = '請聯繫 LINE 客服' if tenant_has_line_contact(tenant) else '請聯繫客服'
    return f'此訂單需由客服確認後才成立，確認前暫不開放付款，{contact}。'


def group_awaiting_support_confirmation(group):
    """Flagged lessons stay locked until staff assign a coach (any assignment moves the status)."""
    # Locked while unassigned: either the status is still an unassigned one, or no coach is set yet
    # (so a stray status change from another flow cannot unlock payment early). Cancelled/deleted never lock.
    return group.reservations.live().filter(requires_support_confirmation=True).exclude(
        status__in=('cancelled', 'deleted'),
    ).filter(
        Q(status__in=UNASSIGNED_STATUSES) | Q(preferred_coach__isnull=True),
    ).exists()


def has_pending_coach_confirmation(reservations):
    return any(
        getattr(reservation, 'status', None) == 'pending_coach_confirmation'
        for reservation in reservations
    )


def group_has_pending_coach_confirmation(group):
    return group.reservations.live().filter(status='pending_coach_confirmation').exists()


def support_confirmation_slots(tenant, cart, conflicts, **kwargs):
    """Slots that are full only for our own coaches while a support coach is free.

    None when anything else blocks the order (closed, started, busy, party too large, or no support
    coach either), so the caller keeps rejecting it. The recheck runs on the server; the browser flag is never trusted.
    """
    if not conflicts or any(reason.code != 'full' for reason in conflicts):
        return None
    if checkout_slot_conflicts(tenant, cart, count_support=True, **kwargs):
        return None
    return {
        (reason.template_id, reason.resort_id, reason.date, reason.start_time, reason.end_time)
        for reason in conflicts
    }


def cart_item_needs_support(item, support_slots, resort_ids=None):
    resort_id = (resort_ids or {}).get(item.get('resort'))
    for course in item.get('courses') or []:
        try:
            key = (
                int(course.get('courseTemplateId')), resort_id,
                datetime.strptime(course['date'], '%Y-%m-%d').date().isoformat(),
                parse_booking_time(course['timeSlotStart']).strftime('%H:%M'),
                parse_booking_time(course['timeSlotEnd']).strftime('%H:%M'),
            )
        except (TypeError, ValueError, KeyError):
            continue
        if key in support_slots:
            return True
    return False


def get_group_payment_hold(group, *, check_capacity=False):
    if group.is_test:
        return '測試訂單不開放付款或匯款回報', 'test_order'
    if group.reservations.live().filter(shared_course_class__status='collecting').exists():
        return '團體班尚未成班，滿人後才會開放付款', 'collecting_class'
    if group.reservations.live().filter(status='pending_coach_confirmation').exists():
        return PENDING_COACH_CONFIRMATION_MESSAGE, 'pending_coach_approval'
    if group.reservations.live().filter(status='auto_assignment_failed').exists():
        return SCHEDULING_FAILED_PAYMENT_MESSAGE, 'scheduling_failed'
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if (payment is None or payment.status == 'unpaid') and group_awaiting_support_confirmation(group):
        return support_confirmation_message(group.client), SUPPORT_CONFIRMATION_CODE
    if payment and payment.status == 'unpaid' and group.payments.live().exclude(pk=payment.pk).filter(status__in=['paid','pending','refunded']).exists():
        return '此訂單有既有收款或退款紀錄，請先聯絡客服核對；請勿再次付款', 'payment_records_review'
    if payment and payment.status == 'expired':
        return '付款期限已結束，請聯絡客服改期或取消', 'expired'
    if payment and payment.status == 'unpaid' and payment.expires_at and payment.expires_at <= timezone.now():
        # A read must not expire only the payment: the job must still see the
        # unpaid candidate and atomically release its reservations as well.
        return '付款保留期已結束，請聯絡客服改期或取消', 'expired'
    if check_capacity:
        return capacity_payment_hold(group, payment)
    return None, None


def payment_hold_response(message, hold_status):
    data = {'error': message, 'payment_status': hold_status, 'requires_payment': False}
    if hold_status == PAYMENT_CAPACITY_CODE:
        return Response({**data, 'code': hold_status, 'message': message}, status=409)
    return Response(data, status=400)


def checkout_slot_conflicts(tenant, cart, *, split_reservations=False, exclude_staff_link_id=None, staff_campus_id=None,
                            count_support=False, coach_transfers=()):
    """staff_campus_id: the open staff link's campus. Support coaches count only when every
    cart resort belongs to that campus. count_support: also count support coaches (used to find
    orders that can only be fulfilled by one, which staff must confirm before payment)."""
    include_support = count_support
    if exclude_staff_link_id is not None and staff_campus_id is not None:
        names = {item.get('resort') for item in cart}
        include_support = include_support or bool(names) and not (names - set(
            Resorts.objects.filter(client=tenant, campuses__pk=staff_campus_id, name__in=names).values_list('name', flat=True),
        ))
    return checkout_booking_conflicts(
        tenant, cart_booking_slots(tenant, cart, split_reservations=split_reservations),
        exclude_staff_link_id=exclude_staff_link_id, validate_sessions=True,
        include_support=include_support,
        coach_assignments={transfer.reservation.pk: transfer.coach_id for transfer in coach_transfers},
        check_capacity=True if coach_transfers else None,
    )


def model_table_has_column(model, column_name):
    try:
        with connection.cursor() as cursor:
            columns = connection.introspection.get_table_description(cursor, model._meta.db_table)
        return any(column.name == column_name for column in columns)
    except (OperationalError, ProgrammingError):
        return False


def infer_legacy_category_service_type(category_name):
    name = f"{category_name or ''}".lower()
    if any(keyword in name for keyword in ['攝影', '旅拍', 'photography', 'photo']):
        return 'photo'
    return 'ski'


def parse_people_count(item):
    """A missing peopleCount means one person; 0, null, empty or non-numeric values are rejected."""
    if 'peopleCount' not in item:
        return 1
    value = item['peopleCount']
    if isinstance(value, bool) or (isinstance(value, str) and not value.strip().isdecimal()):
        raise ValueError('人數必須是 1 以上的整數')
    try:
        people = int(value)
    except (TypeError, ValueError):
        raise ValueError('人數必須是 1 以上的整數')
    if people < 1 or (isinstance(value, float) and value != people):
        raise ValueError('人數必須是 1 以上的整數')
    return people


PHOTO_SERVICE_KEYWORDS = ('攝影', '旅拍', 'photography', 'photo')


def looks_like_photo_service(*values):
    text = ' '.join(str(value or '') for value in values).lower()
    return any(keyword.lower() in text for keyword in PHOTO_SERVICE_KEYWORDS)


def infer_cart_item_service_type(course_type, template_names):
    category = course_type.category
    # Catalog names still identify photography in older categories.
    if category.service_type == 'photo' or looks_like_photo_service(category.name, course_type.name, *template_names):
        return 'photo'
    return 'ski'


def resolve_tenant_client(client_code):
    """
    解析下單請求所屬的 Client。永不回 None — 解析失敗會 raise,避免訂單被 silent 寫成
    client=NULL 之後在後台消失。

    規則:
    1. 有 client_code:嚴格用它查;查不到 → 報錯(不要 silent pass)
    2. 沒 client_code:若 DB 只有 1 個 active client → 自動綁(單客戶情境的便利)
                      若有 0 或多於 1 個 → 報錯要求帶 client_code(防止未來多客戶時綁錯)

    Why: 原本若沒帶 client_code 或抓不到 client,tenant_client 會是 None,
         ReservationGroup.client 寫成 NULL,後台用 filter(client=tenant) 撈不到 → 訂單消失。
    """
    from Client.models import Client

    if client_code:
        try:
            return Client.objects.get(internal_code=client_code, is_active=True)
        except Client.DoesNotExist:
            raise TenantResolutionError(f'找不到客戶代碼:{client_code}(或該客戶已停用)')

    active_clients = list(Client.objects.filter(is_active=True))
    if len(active_clients) == 1:
        return active_clients[0]
    if len(active_clients) == 0:
        raise TenantResolutionError('系統內沒有任何 active client,無法建立訂單')
    raise TenantResolutionError(
        f'URL 未指定 client_code,但系統內有 {len(active_clients)} 個 active client,'
        f'無法自動判斷;請確認前端有帶 client_code'
    )


def compute_course_price_authoritative(*, template_id, resort_name, people_count, course_date, client=None):
    """
    後端權威算價:絕對不接受前端傳來的 price / totalPrice,一律用模板+雪場+日期+人數
    在後端重算,避免使用者竄改 payload 用 1 元下單。

    Why: 前端送來的價只能拿來「對帳顯示」,寫入訂單的價必須由後端決定。
    """
    if not template_id or not resort_name or not course_date or not people_count:
        raise PriceCalculationError('算價參數不足:需要 template_id / resort / date / people_count')

    try:
        template = CourseTemplate.objects.get(id=template_id)
    except CourseTemplate.DoesNotExist:
        raise PriceCalculationError(f'找不到課程模板: {template_id}')

    try:
        resort = resort_for_course(resort_name,template_id=template_id,client=client)
    except Resorts.DoesNotExist:
        raise PriceCalculationError(f'找不到雪場: {resort_name}')

    people_count = int(people_count)
    if template.shared_class_enabled and not settings.SHARED_CLASS_FEATURE_ENABLED:
        raise PriceCalculationError('團體湊班尚未開放，請選其他課程')
    if people_count < template.minimum_group_size and not template.shared_class_enabled:
        raise PriceCalculationError(f'此課程每筆預約至少 {template.minimum_group_size} 人')
    if party_limit_message(template, people_count):
        raise PriceCalculationError(party_limit_message(template, people_count))

    pricing = CoursePricing.objects.filter(
        templates=template,
        resort=resort,
        is_active=True,
    ).first()
    if not pricing:
        raise PriceCalculationError(
            f'找不到對應的價格設定(template={template_id}, resort={resort_name})'
        )

    if isinstance(course_date, str):
        course_date = datetime.strptime(course_date, '%Y-%m-%d').date()

    season_type = SeasonSetting.get_season_type_for_date(course_date)
    is_peak_season = (season_type == 'peak')

    try:
        price = pricing.calculate_price(
            people_count,
            is_peak_season,
            billing_mode=template.billing_mode,
        )
    except ValueError as e:
        raise PriceCalculationError(str(e))

    return int(price)


def _resolve_coach_price_level(coach, course_type):
    """
    從教練在「該課程類型」的 CoachCourseLevel 取出 price_level。
    沒設定就回 'general'(對應 ResortFee 預設一般教練費)。
    """
    if not coach or not course_type:
        return 'general'
    level_obj = CoachCourseLevel.objects.filter(coach=coach, course_type=course_type).first()
    if not level_obj:
        return 'general'
    return _normalize_coach_fee_price_level(level_obj.price_level)


def _normalize_coach_fee_price_level(price_level):
    # ResortFee.get_coach_fee 只認 director / Lv2,其餘走 general
    return price_level if price_level in ('director', 'Lv2') else 'general'


def _resolve_template_coach_price_level(course_template, course_type):
    """
    課程模板若限制教練等級或設定限定教練，即使客人選「不指定教練」也要收對應費用。
    實際教練仍由排課系統從符合等級、雪場、語言與能力條件的教練中安排。
    """
    if not course_template:
        return None

    minimum_level = getattr(course_template, 'minimum_coach_price_level', '') or ''
    if minimum_level:
        return _normalize_coach_fee_price_level(minimum_level)

    allowed_manager = getattr(course_template, 'allowed_coaches', None)
    if not allowed_manager or not allowed_manager.exists():
        return None

    allowed_levels = CoachCourseLevel.objects.filter(
        coach__in=allowed_manager.all(),
        course_type=course_type,
    ).values_list('price_level', flat=True)
    fee_levels = [_normalize_coach_fee_price_level(level) for level in allowed_levels]

    for level in ('general', 'Lv2', 'director'):
        if level in fee_levels:
            return level
    return 'general'


def compute_addon_fees_authoritative(*, resort, coach, course_type, language, equipment_value,
                                     people_count, bookings_count, course_template=None):
    """
    後端權威計算「附加費」(教練指定 / 語言篩選 / 裝備),回 (coach_fee, language_fee, equipment_fee)。
    規則沿用舊版 booking/views.py:
      - 教練費:指定教練時依該教練等級收;若模板有限制教練等級/名單,即使選不指定也收模板限制費
      - 語言只作為教練篩選條件,不另外收費;英文/粵語由前端要求必須指定教練
      - 裝備費:只有 equipment='purchaseAssistanceTime'(加購協助時間)才收;依人數查 ResortFee,整組課程只收一次
    """
    bookings_count = max(int(bookings_count or 1), 1)

    # 教練指定費
    coach_fee = 0
    if coach is not None:
        price_level = _resolve_coach_price_level(coach, course_type)
    else:
        price_level = _resolve_template_coach_price_level(course_template, course_type)

    if price_level:
        coach_fee = int(ResortFee.get_coach_fee(resort, price_level)) * bookings_count

    # 語言只作為篩選條件,不另外收費
    language_fee = 0

    # 裝備費(只在「加購協助時間」收)
    equipment_fee = 0
    if equipment_value == 'purchaseAssistanceTime':
        equipment_fee = int(ResortFee.get_equipment_fee(resort, int(people_count or 1)))

    return coach_fee, language_fee, equipment_fee


EQUIPMENT_OPTION_MAP = {
    'self_rent': 'rentWithoutyourself',
    'own_equipment': 'ownWithoutAssistance',
    'class_time_help': 'assistDuringCourse',
    'extra_time_help': 'purchaseAssistanceTime',
}


COACH_PRICE_LEVEL_RANK = {
    'Lv1': 1,
    'Lv2': 2,
    'Lv3': 3,
    'director': 4,
}


def _coach_price_level_rank(value):
    return COACH_PRICE_LEVEL_RANK.get(value or '', 0)


def select_cart_group_course_template(courses, course_type, resort):
    """
    同一組預約可以包含 1-1、1-2 這種不同模板/時段。
    Reservation 只能存一個 course_template，因此用整組中「教練門檻最高」的模板代表排課條件。
    """
    templates = []
    for course in courses or []:
        template_id = course.get('courseTemplateId')
        course_template = CourseTemplate.objects.select_related('course_type').prefetch_related(
            'resorts',
            'allowed_coaches',
        ).filter(id=template_id).first()
        if not course_template:
            raise ValueError(f"找不到課程模板: {template_id}")
        if course_template.course_type_id != course_type.id:
            raise ValueError('同一組預約內的課程模板與課程類型不一致，請分成不同組別')
        if course_template.resorts.exists() and not course_template.resorts.filter(id=resort.id).exists():
            raise ValueError('此課程模板不適用於選擇的雪場')
        templates.append(course_template)

    if not templates:
        raise ValueError('此組預約沒有課程模板')

    return representative_course_template(templates)


def representative_course_template(templates):
    return max(
        templates,
        key=lambda template: (
            _coach_price_level_rank(template.minimum_coach_price_level),
            int(getattr(template, 'duration_hours', 0) or 0),
            template.id,
        ),
    )


def normalize_discount_code(value):
    return (value or '').strip().upper()


ABILITY_LEVEL_KEYS = [level for level, _ in ABILITY_LEVEL_CHOICES]


def normalize_student_level_counts(item, people_count):
    raw_counts = item.get('abilityLevelCounts')
    if raw_counts is None or raw_counts == {}:
        level = normalize_ability_level(item.get('abilityLevel') or 'no_exp')
        if level not in ABILITY_LEVEL_KEYS:
            raise ValueError('學員等級不正確')
        return {level: people_count}
    if not isinstance(raw_counts, dict):
        raise ValueError('學員等級人數格式不正確')
    counts = {}
    for raw_level, count in raw_counts.items():
        level = normalize_ability_level(raw_level)
        if level not in ABILITY_LEVEL_KEYS or type(count) is not int or count < 0:
            raise ValueError('學員等級人數格式不正確')
        counts[level] = counts.get(level, 0) + count
    counts = {level: count for level, count in counts.items() if count > 0}
    if sum(counts.values()) != people_count:
        raise ValueError('各等級學員人數總和須等於預約人數')
    return counts


def validate_unique_cart_lessons(courses):
    seen = set()
    for course in courses:
        start, end = course.get('timeSlotStart'), course.get('timeSlotEnd')
        if start and end:
            slot = (parse_booking_time(start), parse_booking_time(end))
        elif course.get('timeSlotId'):
            slot = (int(course['timeSlotId']),)
        else:
            continue
        date = course['date']
        if isinstance(date, str):
            date = datetime.strptime(date, '%Y-%m-%d').date()
        lesson = (int(course['courseTemplateId']), date, slot)
        if lesson in seen:
            raise ValueError(f'同組已有相同課程（{date}），請移除同日期、同時段的重複堂次。')
        seen.add(lesson)


def compute_cart_item_pricing_authoritative(item, *, trusted_staff=False, tenant=None):
    courses = item.get('courses') or []
    if not courses:
        raise ValueError('購物車項目缺少課程')

    try:
        resort = resort_for_course(item['resort'],course_type_id=courses[0].get('courseTypeId'))
    except Resorts.DoesNotExist:
        raise ValueError(f"找不到雪場 {item.get('resort')}")

    if tenant is not None and resort.client_id != tenant.pk:
        raise ValueError('選課雪場不屬於此學校')
    first_course = courses[0]
    try:
        course_type = CourseType.objects.select_related('category').get(id=first_course['courseTypeId'])
    except CourseType.DoesNotExist:
        raise ValueError(f"找不到課程類型 {first_course.get('courseTypeId')}")

    coach_instance = selected_coach_for_school(item.get('coach'), course_type.category.client_id)

    people_count = parse_people_count(item)
    ability_level_counts = normalize_student_level_counts(item, people_count)
    course_fees = []
    template_names = []
    lesson_templates = []
    duration_hours_total = 0
    group_course_template = select_cart_group_course_template(courses, course_type, resort)
    validate_unique_cart_lessons(courses)
    if coach_instance:
        require_coach_employment(
            coach_instance, (datetime.strptime(course['date'], '%Y-%m-%d').date() for course in courses),
        )
    for course in courses:
        course_fees.append(compute_course_price_authoritative(
            template_id=course.get('courseTemplateId'),
            resort_name=item['resort'],
            people_count=people_count,
            course_date=course['date'],
        ))
        template = CourseTemplate.objects.filter(id=course.get('courseTemplateId')).first()
        lesson_templates.append(template)
        if template:
            template_names.append(template.name)
        if template and template.minimum_student_level:
            required_rank = ABILITY_LEVEL_KEYS.index(template.minimum_student_level) if template.minimum_student_level in ABILITY_LEVEL_KEYS else 0
            if any(ABILITY_LEVEL_KEYS.index(level) < required_rank for level in ability_level_counts):
                raise ValueError(f'「{template.name}」只開放等級 {required_rank} 以上學員')
        duration_hours_total += int(getattr(template, 'duration_hours', 0) or course.get('durationHours') or 0)

    equipment_value = EQUIPMENT_OPTION_MAP.get(item.get('equipmentOption'))
    language_value = item.get('language', 'zh') or 'zh'
    coach_fee, language_fee, equipment_fee = compute_addon_fees_authoritative(
        resort=resort,
        coach=coach_instance,
        course_type=course_type,
        language=language_value,
        equipment_value=equipment_value,
        people_count=people_count,
        bookings_count=len(courses),
        course_template=group_course_template,
    )

    lesson_fees = cart_lesson_fees(
        item, resort, coach_instance, lesson_templates, coach_fee // len(courses), trusted_staff=trusted_staff,
    )
    if lesson_fees is not None:
        coach_fee = sum(fee['coach'] for fee in lesson_fees)
    service_type = infer_cart_item_service_type(course_type, template_names)
    course_fee = sum(course_fees)
    subtotal = course_fee + coach_fee + language_fee + equipment_fee

    return {
        'resort': resort,
        'course_type': course_type,
        'service_type': service_type,
        'course_fee': int(course_fee),
        'course_fees': course_fees,
        'lesson_coach_fees': lesson_fees,
        'coach_fee': int(coach_fee),
        'language_fee': int(language_fee),
        'equipment_fee': int(equipment_fee),
        'subtotal': int(subtotal),
        'course_count': len(courses),
        'lesson_dates': [course['date'] for course in courses],
        'duration_hours_total': duration_hours_total,
    }


def is_new_customer_for_discount(tenant_client, user, contact_info):
    from .order_testing import exclude_test_orders

    phone = (contact_info or {}).get('phone') or ''
    groups = exclude_test_orders(ReservationGroup.objects.live()).filter(client=tenant_client)

    if user and groups.filter(user=user).exists():
        return False

    if phone:
        try:
            payments = Payment.objects.live().filter(
                reservation_group__client=tenant_client,
                DataJSON__contact__phone=phone,
            )
            if exclude_test_orders(payments, 'reservation_group').exists():
                return False
        except Exception:
            pass

    return True


def discount_rule_is_active(rule, now):
    if not rule.is_active:
        return False, '折扣碼已停用'
    if rule.start_at and now < rule.start_at:
        return False, '折扣尚未開始'
    if rule.end_at and now > rule.end_at:
        return False, '折扣已過期'
    if rule.usage_limit is not None and rule.used_count >= rule.usage_limit:
        return False, '折扣碼使用次數已滿'
    return True, ''


def get_discount_eligible_indices(rule, cart_items, has_qualifying_course_discount):
    service_types = {item['service_type'] for item in cart_items}
    has_ski = 'ski' in service_types
    has_photo = 'photo' in service_types

    if rule.apply_scope == DiscountCode.APPLY_SCOPE_SKI:
        return [index for index, item in enumerate(cart_items) if item['service_type'] == 'ski'], ''
    if rule.apply_scope == DiscountCode.APPLY_SCOPE_PHOTO:
        return [index for index, item in enumerate(cart_items) if item['service_type'] == 'photo'], ''
    if rule.apply_scope == DiscountCode.APPLY_SCOPE_BUNDLE:
        if not (has_ski and has_photo):
            return [], '此優惠需同時購買滑雪課程與攝影服務'
        if not has_qualifying_course_discount:
            return [], '此攝影組合優惠需搭配已套用的合格課程折扣'
        return [index for index, item in enumerate(cart_items) if item['service_type'] == 'photo'], ''
    return list(range(len(cart_items))), ''


def get_discount_unit_count(rule, cart_items, eligible_indices):
    mode = getattr(rule, 'amount_apply_mode', DiscountCode.AMOUNT_APPLY_MODE_ORDER)
    if mode == DiscountCode.AMOUNT_APPLY_MODE_ITEM:
        return len(eligible_indices)
    if mode == DiscountCode.AMOUNT_APPLY_MODE_COURSE:
        return sum(cart_items[index].get('course_count', 0) for index in eligible_indices)
    if mode == DiscountCode.AMOUNT_APPLY_MODE_HOUR:
        return sum(cart_items[index].get('duration_hours_total', 0) for index in eligible_indices)
    return 1


def calculate_discount_amount(rule, base_amount, unit_count=1):
    if base_amount <= 0:
        return 0
    if rule.discount_type == DiscountCode.DISCOUNT_TYPE_PERCENT:
        amount = (base_amount * int(rule.discount_value or 0)) // 100
        if rule.max_discount_amount:
            amount = min(amount, int(rule.max_discount_amount))
        return min(amount, base_amount)
    amount = int(rule.discount_value or 0) * max(int(unit_count or 1), 1)
    return min(amount, base_amount)


def allocate_discount_amount(amount, eligible_indices, remaining_by_index, *, fill_remainder=False):
    allocations = {}
    eligible = [(index, remaining_by_index.get(index, 0)) for index in eligible_indices]
    eligible = [(index, remaining) for index, remaining in eligible if remaining > 0]
    total_remaining = sum(remaining for _, remaining in eligible)
    if amount <= 0 or total_remaining <= 0:
        return allocations

    amount_left = min(amount, total_remaining)
    for position, (index, remaining) in enumerate(eligible):
        if position == len(eligible) - 1:
            share = min(remaining, amount_left)
        else:
            share = min(remaining, (amount * remaining) // total_remaining)
            share = min(share, amount_left)
        if share > 0:
            allocations[index] = share
            amount_left -= share
    if fill_remainder and amount_left:
        for index, remaining in reversed(eligible):
            share = min(remaining - allocations.get(index, 0), amount_left)
            if share > 0:
                allocations[index] = allocations.get(index, 0) + share
                amount_left -= share
            if amount_left == 0:
                break
    return allocations


def evaluate_discount_rule(
    rule, cart_items, remaining_by_index, subtotal, is_new_customer, *,
    has_qualifying_course_discount, remaining_course_fees=None, locale=None, hny_order_dates=False,
):
    now = timezone.now()
    is_active, reason = discount_rule_is_active(rule, now)
    if not is_active:
        return None, reason
    if hny_order_dates and now >= HNY_BOOKING_DEADLINE:
        return None, '折扣已過期'

    if rule.min_order_amount and subtotal < rule.min_order_amount:
        return None, f'訂單需滿 NT$ {rule.min_order_amount}'

    if getattr(rule, 'new_customer_only', False) and not is_new_customer:
        return None, '此折扣僅限新客使用'

    total_course_count = sum(item['course_count'] for item in cart_items)
    if rule.require_multiple_items and len(cart_items) < 2 and total_course_count < 2:
        return None, '此優惠需搭配多項課程或服務'

    eligible_indices, scope_reason = get_discount_eligible_indices(rule, cart_items, has_qualifying_course_discount)
    if not eligible_indices:
        return None, scope_reason or '此折扣不適用於目前購物車'

    ranges = rule.lesson_date_ranges
    notice = ''
    if hny_order_dates:
        if not ranges:
            return None, {  # Missing ranges must not make an enabled campaign unrestricted.
                'en': 'Eligible lesson dates are unavailable for this offer.',
                'ja': 'この特典の対象日を確認できません。',
            }.get(locale, '目前無法確認此優惠的上課日期')
        # Each cart item creates its own payable order, including in advanced scheduling.
        matching_indices = [
            index for index in eligible_indices
            if any_lesson_date_is_eligible(ranges, cart_items[index]['lesson_dates'])
        ]
        if not matching_indices:
            return None, discount_date_error(ranges, locale, any_order_lesson=True)
        if len(matching_indices) != len(eligible_indices):
            notice = hny_order_date_notice(locale)
        eligible_indices = matching_indices
    elif not lesson_dates_are_eligible(ranges, (
        day for index in eligible_indices for day in cart_items[index]['lesson_dates']
    )):
        return None, discount_date_error(ranges, locale)

    course_fee_only = remaining_course_fees is not None
    discount_basis = remaining_course_fees if course_fee_only else remaining_by_index
    eligible_base = sum(discount_basis[index] for index in eligible_indices)
    unit_count = get_discount_unit_count(rule, cart_items, eligible_indices)
    amount = calculate_discount_amount(rule, eligible_base, unit_count)
    if amount <= 0:
        return None, '目前沒有可折抵金額'

    if course_fee_only:
        # A whole-order discount can reduce the payable balance independently of the course basis.
        remaining_by_index = {
            index: min(remaining_course_fees[index], remaining_by_index[index]) for index in eligible_indices
        }
    if hny_order_dates:
        # Round per payable order and retain the existing cap across the checkout.
        remaining_by_index = {
            index: min(remaining_by_index[index], calculate_discount_amount(rule, discount_basis[index]))
            for index in eligible_indices
        }
    allocations = allocate_discount_amount(amount, eligible_indices, remaining_by_index, fill_remainder=course_fee_only)
    allocated_amount = sum(allocations.values())
    if allocated_amount <= 0:
        return None, '目前沒有可折抵金額'

    return {
        'id': rule.id,
        'code': rule.code,
        'name': rule.name or rule.code,
        'amount': allocated_amount,
        'is_auto_apply': getattr(rule, 'is_auto_apply', False),
        'new_customer_only': getattr(rule, 'new_customer_only', False),
        'apply_scope': rule.apply_scope,
        'amount_apply_mode': getattr(rule, 'amount_apply_mode', DiscountCode.AMOUNT_APPLY_MODE_ORDER),
        'can_combine': rule.can_combine,
        'allocations': allocations,
        **({HNY_ORDER_DATE_RANGES: ranges, 'order_date_notice': notice} if hny_order_dates else {}),
    }, ''


def discount_rule_can_stack(rule, applied_discounts):
    if not applied_discounts:
        return True
    if not rule.can_combine:
        return False

    # A combinable bundle is a separate photography incentive and can apply once.
    if rule.apply_scope == DiscountCode.APPLY_SCOPE_BUNDLE:
        return not any(
            discount.get('apply_scope') == DiscountCode.APPLY_SCOPE_BUNDLE
            for discount in applied_discounts
        )

    return all(discount['can_combine'] for discount in applied_discounts)


def calculate_cart_discount_summary(
    cart_data, tenant_client, user=None, contact_info=None, discount_code='', *,
    assume_returning_customer=False, trusted_staff=False, locale=None,
):
    cart_items = []
    for item in cart_data:
        cart_items.append(compute_cart_item_pricing_authoritative(item, trusted_staff=trusted_staff, tenant=tenant_client))

    subtotal = sum(item['subtotal'] for item in cart_items)
    remaining_by_index = {index: item['subtotal'] for index, item in enumerate(cart_items)}
    remaining_course_fees = {index: item['course_fee'] for index, item in enumerate(cart_items)}
    item_course_discounts = [0 for _ in cart_items]
    item_discount_amounts = [0 for _ in cart_items]
    applied_discounts = []
    manual_error = ''
    is_new_customer = not assume_returning_customer and is_new_customer_for_discount(tenant_client, user, contact_info)
    manual_code = normalize_discount_code(discount_code)
    discount_settings = booking_discount_settings(tenant_client)
    has_qualifying_course_discount = False

    rules = deque()
    manual_rule_id = None
    if manual_code:
        manual_rule = DiscountCode.objects.filter(
            client=tenant_client,
            code__iexact=manual_code,
        ).order_by('-is_active', '-created_at', 'id').first()
        if manual_rule:
            manual_rule_id = manual_rule.pk
            rules.append(manual_rule)
        else:
            manual_error = '找不到此折扣碼'

    auto_rules = DiscountCode.objects.filter(
        client=tenant_client,
        is_auto_apply=True,
    ).order_by('id')
    if manual_code:
        auto_rules = auto_rules.exclude(code__iexact=manual_code)
    rules.extend(auto_rules)

    # Preserve rule priority where possible. A bundle can wait for its prerequisite.
    deferred_bundles = []
    defer_bundles = True
    while rules or deferred_bundles:
        if not rules:
            rules.extend(deferred_bundles)
            deferred_bundles.clear()
            defer_bundles = False
        rule = rules.popleft()
        if defer_bundles and not has_qualifying_course_discount and rule.apply_scope == DiscountCode.APPLY_SCOPE_BUNDLE:
            deferred_bundles.append(rule)
            continue
        # The database can match equivalent spellings that Python compares as different strings.
        is_manual_rule = rule.pk == manual_rule_id
        if not discount_rule_can_stack(rule, applied_discounts):
            if is_manual_rule:
                manual_error = '此折扣無法與已套用的優惠併用'
            continue

        is_course_scope = rule.apply_scope == DiscountCode.APPLY_SCOPE_SKI
        hny_order_dates = uses_hny_order_lesson_dates(rule, discount_settings.hny_order_lesson_dates)
        course_fee_only = is_course_scope and (hny_order_dates or discount_settings.course_basis == 'course_fee_only')
        result, reason = evaluate_discount_rule(
            rule,
            cart_items,
            remaining_by_index,
            subtotal,
            is_new_customer,
            has_qualifying_course_discount=has_qualifying_course_discount,
            remaining_course_fees=remaining_course_fees if course_fee_only else None,
            locale=locale,
            hny_order_dates=hny_order_dates,
        )
        if not result:
            if is_manual_rule:
                manual_error = reason
            continue

        for index, amount in result['allocations'].items():
            remaining_by_index[index] = max(remaining_by_index.get(index, 0) - amount, 0)
            item_discount_amounts[index] += amount
            if is_course_scope:
                course_amount = min(remaining_course_fees[index], amount)
                remaining_course_fees[index] -= course_amount
                if course_amount and normalize_discount_code(rule.code) in discount_settings.photo_bundle_codes:
                    has_qualifying_course_discount = True
                if course_fee_only:
                    item_course_discounts[index] += course_amount
        applied_discounts.append(result)
        if has_qualifying_course_discount and deferred_bundles:
            rules.extendleft(reversed(deferred_bundles))
            deferred_bundles.clear()

    discount_total = sum(item_discount_amounts)
    public_discounts = []
    for discount in applied_discounts:
        public_discounts.append({
            'id': discount['id'],
            'code': discount['code'],
            'name': discount['name'],
            'amount': discount['amount'],
            'is_auto_apply': discount['is_auto_apply'],
            'new_customer_only': discount['new_customer_only'],
            'apply_scope': discount['apply_scope'],
            'amount_apply_mode': discount['amount_apply_mode'],
        })

    return {
        'subtotal': subtotal,
        'discount_total': discount_total,
        'total': max(subtotal - discount_total, 0),
        'item_subtotals': [item['subtotal'] for item in cart_items],
        'item_discount_amounts': item_discount_amounts,
        'item_course_discounts': item_course_discounts,
        'item_pricing': cart_items,
        'applied_discounts': public_discounts,
        'applied_discount_details': applied_discounts,
        'discount_code_error': manual_error,
        'order_date_notice': next((result['order_date_notice'] for result in applied_discounts if result.get('order_date_notice')), ''),
        'is_new_customer': is_new_customer,
    }


def parse_time_value(value):
    if not value:
        return None
    if hasattr(value, 'hour'):
        return value
    for fmt in ('%H:%M:%S', '%H:%M'):
        try:
            return datetime.strptime(str(value), fmt).time()
        except ValueError:
            continue
    return None


def resolve_equipment_assistance_time_slot(
    resort,
    equipment_value,
    slot_id,
    duration_hours=None,
    session_start_time=None,
    course_template_id=None,
):
    if equipment_value != 'purchaseAssistanceTime':
        return None, ''

    if not slot_id:
        raise ValueError('equipmentAssistanceTimeSlotId is required for purchaseAssistanceTime')

    try:
        slot_id = int(slot_id)
    except (TypeError, ValueError):
        raise ValueError('equipmentAssistanceTimeSlotId must be a number')

    try:
        slot = EquipmentAssistanceTimeSlot.objects.get(
            id=slot_id,
            resort=resort,
            is_active=True,
        )
    except EquipmentAssistanceTimeSlot.DoesNotExist:
        raise ValueError('Selected equipment assistance time slot is not available')

    if slot.equipment_option != equipment_value:
        raise ValueError('Selected equipment assistance time slot does not match equipment option')

    parsed_start_time = parse_time_value(session_start_time)
    if not slot.matches_course(
        duration_hours=duration_hours,
        session_start_time=parsed_start_time,
        course_template_id=course_template_id,
    ):
        raise ValueError('Selected equipment assistance time slot does not match selected course time')

    return slot, slot.display_label()


def get_request_user_or_none(request):
    return request.user if getattr(request, 'user', None) and request.user.is_authenticated else None


def normalize_contact_info(request):
    contact = request.data.get('contact') or {}
    if not isinstance(contact, dict):
        contact = {}

    user = get_request_user_or_none(request)
    name = (contact.get('name') or '').strip()
    email = (contact.get('email') or '').strip()
    phone = (contact.get('phone') or '').strip()
    messenger_type = (
        contact.get('messengerType') or
        contact.get('messenger_type') or
        contact.get('communication_type') or
        ''
    ).strip()
    messenger_id = (
        contact.get('messengerId') or
        contact.get('messenger_id') or
        contact.get('communication_id') or
        ''
    ).strip()
    referral_source = (
        contact.get('referralSource') or
        contact.get('referral_source') or
        contact.get('referrer') or
        ''
    ).strip()
    referral_source_detail = (
        contact.get('referralSourceDetail') or contact.get('referral_source_detail') or ''
    ).strip()
    metadata = getattr(request, 'META', {}) or {}
    forwarded_for = metadata.get('HTTP_X_FORWARDED_FOR', '')
    source_ip = (forwarded_for.split(',')[0].strip() if forwarded_for else metadata.get('REMOTE_ADDR')) or None
    source_country = (metadata.get('HTTP_CF_IPCOUNTRY') or metadata.get('HTTP_X_COUNTRY_CODE') or '').strip().upper()[:2]

    if user:
        name = name or user.get_full_name() or user.username
        email = email or user.email

    return {
        'name': name,
        'email': email,
        'phone': phone,
        'messenger_type': messenger_type,
        'messenger_id': messenger_id,
        'referral_source': referral_source,
        'referral_source_detail': referral_source_detail,
        'source_ip': source_ip,
        'source_country': source_country,
    }


class CheckoutPoliciesAPI(APIView):
    permission_classes = []

    def get(self, request, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
            payload = checkout_policy_payload(tenant)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=503)
        get_token(request._request)
        response = Response(payload)
        response['Cache-Control'] = 'no-store'
        return response


class SiteContentListAPI(APIView):
    """
    GET /booking/<client_code>/api/site-content/

    官網公開內容清單。預設只回傳狀態為進行中、且在顯示期間內的內容。
    """
    permission_classes = []

    def get(self, request, client_code=None):
        unique_preview = 'gtm_preview' in request.GET
        if unique_preview:
            required = {
                'gtm_preview': 'unique-v1', 'location_key': 'site.tracking',
                'content_type': 'setting', 'limit': '1',
                'locale': request.GET.get('locale'),
                'gtm_nonce': request.GET.get('gtm_nonce'),
            }
            if (client_code != 'snowland' or not re.fullmatch(r'[A-Za-z0-9-]{8,64}', required['gtm_nonce'] or '') or required['locale'] not in ('zh-Hant', 'en', 'ja')
                    or set(request.GET) != set(required)
                    or any(request.GET.getlist(key) != [value] for key, value in required.items())):
                response = Response({'error': 'Invalid SnowLand preview scope'}, status=status.HTTP_400_BAD_REQUEST)
                response['Cache-Control'] = 'no-store'
                return response
        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            response = Response({'error': str(exc)}, status=status.HTTP_404_NOT_FOUND)
            if unique_preview:
                response['Cache-Control'] = 'no-store'
            return response

        if unique_preview and client.internal_code != 'snowland':
            response = Response({'error': 'Invalid SnowLand preview tenant'}, status=status.HTTP_404_NOT_FOUND)
            response['Cache-Control'] = 'no-store'
            return response

        qs = SiteContent.objects.filter(client=client).exclude(
            location_key__in=(RUBRIC_LOCATION, COACH_SUMMARY_LOCATION, INSURANCE_NOTICE_LOCATION_KEY),
        )
        content_type = (request.GET.get('content_type') or '').strip()
        location_key = (request.GET.get('location_key') or '').strip()
        tag = (request.GET.get('tag') or '').strip()
        view = (request.GET.get('view') or '').strip()
        if view not in ('','cards') or view == 'cards' and location_key != 'guides.articles':
            return Response({'error':'文章顯示方式不正確'},status=status.HTTP_400_BAD_REQUEST)

        if content_type:
            qs = qs.filter(content_type=content_type)
        if location_key == 'homepage.reviews':
            qs = qs.filter(content_type='review').filter(
                Q(metadata__show_on_homepage=True)
                | (Q(location_key=location_key) & ~Q(metadata__has_key='show_on_homepage'))
            )
        elif location_key:
            qs = qs.filter(location_key=location_key)
        if tag:
            qs = qs.filter(tags__contains=[tag])

        content_id = request.GET.get('content_id')
        if content_id:
            try:
                content_id = int(content_id)
                if content_id <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return Response({'error': '文章代號格式不正確'}, status=status.HTTP_400_BAD_REQUEST)
            qs = qs.filter(pk=content_id)

        now = timezone.now()
        include_ended = str(request.GET.get('include_ended') or '').lower() in ('1', 'true', 'yes')
        if include_ended:
            qs = qs.exclude(status__in=['draft', 'hidden']).filter(
                Q(start_at__isnull=True) | Q(start_at__lte=now) | Q(status='ended'),
            )
        else:
            qs = qs.filter(status='active').filter(
                Q(start_at__isnull=True) | Q(start_at__lte=now),
            ).filter(
                Q(end_at__isnull=True) | Q(end_at__gte=now),
            )

        if unique_preview:
            # One bounded read of the effective tenant scope, before public pagination.
            # Never choose a winner by pinning, order or a separate count query.
            qs = list(qs.order_by()[:2])
            if len(qs) != 1 or (
                qs[0].location_key != 'site.tracking' or qs[0].content_type != 'setting'
                or qs[0].status != 'active' or (qs[0].end_at and qs[0].end_at <= now)
            ):
                qs = []
        else:
            qs = qs.order_by('content_type', 'location_key', '-is_pinned', 'display_order', '-created_at')
            limit = request.GET.get('limit')
            if limit:
                try:
                    maximum = 500 if location_key == 'guides.articles' else 100
                    qs = qs[:max(1, min(int(limit), maximum))]
                except (TypeError, ValueError):
                    pass

        data = [
            {
                'id': item.id,
                'content_type': item.content_type,
                'location_key': item.location_key,
                'title': item.title,
                'subtitle': item.subtitle,
                'summary': item.summary,
                'body': item.body,
                'image_url': item.image_url,
                'link_url': item.link_url,
                'source': item.source,
                'external_id': item.external_id,
                'tags': item.tags if isinstance(item.tags, list) else [],
                'metadata': item.metadata if isinstance(item.metadata, dict) else {},
                'status': item.computed_status,
                'start_at': item.start_at.isoformat() if item.start_at else None,
                'end_at': item.end_at.isoformat() if item.end_at else None,
                'display_order': item.display_order,
                'is_pinned': item.is_pinned,
                'created_at': item.created_at.isoformat() if item.created_at else None,
                'updated_at': item.updated_at.isoformat() if item.updated_at else None,
            }
            for item in qs
        ]

        locale = request.GET.get('locale')
        if locale:
            from Client.site_translations import localize_content_rows
            data = localize_content_rows(data, client, locale, include_body=view != 'cards')

        if location_key in ('guides.articles','guides.article-pages'):
            if view == 'cards':
                for row in data:
                    metadata = row['metadata']
                    mode = metadata.get('article_mode') or ('external' if row['link_url'] and not row['body'] else 'internal')
                    row['metadata'] = {key:value for key,value in metadata.items() if key not in ('article','blocks','guide_blocks','guide_interactive_blocks','page')}
                    row['metadata']['article_mode'] = mode
                    row['body'] = ''
            elif any(isinstance(row['metadata'].get('article'),dict) for row in data):
                from Client.guide_links import guide_link_index, rewrite_guide_links, resolve_guide_link
                index = guide_link_index(client)
                for row in data:
                    article = row['metadata'].get('article')
                    if isinstance(article,dict) and isinstance(article.get('html'),str):
                        updated_article = {**article,'html':rewrite_guide_links(article['html'],index)}
                        if isinstance(article.get('relatedLinks'),list):
                            updated_article['relatedLinks'] = [
                                {**link,'url':resolve_guide_link(link['url'],index,link.get('title',''))} if isinstance(link,dict) and isinstance(link.get('url'),str) else link
                                for link in article['relatedLinks']]
                        row['metadata'] = {**row['metadata'],'article':updated_article}

        if unique_preview and data:
            row = data[0]
            row['gtm_preview_proof'] = {
                'source': 'snowland-site-tracking-unique-v1',
                'tenant': 'snowland', 'cardinality': 1, 'locale': locale,
                'checked_at': now.isoformat(), 'nonce': request.GET['gtm_nonce'],
                **{key: row[key] for key in ('id', 'updated_at', 'start_at', 'end_at')},
            }
        response = Response(data, status=status.HTTP_200_OK)
        if locale:
            response['Cache-Control'] = 'no-store'
        return response


class PublicSlotAvailability:
    def __init__(self, tenant, params, dates):
        self.tenant = tenant
        self.dates = dates
        self.now = timezone.localtime()
        self.closures = active_booking_closures(tenant, min(dates), max(dates)) if dates else ()
        self.resort = Resorts.objects.filter(client=tenant, name=params.get('resort')).first()
        self.campus_id = params.get('campus_id')
        self.ability_level = params.get('ability_level')
        self.language = params.get('language') or 'zh'
        people = params.get('people_count') or ''
        self.people_count = max(1, int(people)) if people.isdecimal() else 1
        token = params.get('staff_link')
        self.staff_link_id = None
        self.staff_link = None
        # Staff links count support coaches (is_support_coach); public visitors do not.
        self.include_support = False
        if token:
            try:
                link = StaffBookingLink.objects.select_related('campus').filter(
                    client=tenant, token=UUID(token),
                ).first()
            except ValueError:
                raise ValueError('代客訂課連結格式錯誤')
            if link:
                self.staff_link_id = link.pk
                # Only an open link (active, unused, unexpired, active campus of this tenant)
                # for a resort that belongs to the link's campus counts support coaches.
                self.include_support = bool(
                    link.is_open and self.resort
                    and self.resort.campuses.filter(pk=link.campus_id).exists(),
                )
                if self.include_support:
                    self.staff_link = link

    def support_available(self, slot, reasons):
        """A full private slot where a qualified support coach is free: still not bookable online."""
        if self.include_support or slot.template.shared_class_enabled or not any(r.code == 'full' for r in reasons):
            return False
        if any(r.code != 'full' for r in reasons):
            return False
        return self.free_coaches(slot, include_support=True) >= 1

    def free_coaches(self, slot, *, include_support=False):
        planner = getattr(self, '_transfer_planner', None)
        if planner is not None:
            return planner.availability.free(slot, self.resort, planner.busy, include_support=include_support)
        resort_id = slot.resort_id if slot.resort_id is not None else (self.resort.pk if self.resort else None)
        cache = self.__dict__.setdefault('_coach_pools', {})
        key = (slot.template.pk, resort_id, include_support)
        if key not in cache:
            cache[key] = PrivateCoachAvailability(
                slot.template, self.dates, resort_id, exclude_staff_link_id=self.staff_link_id, include_support=include_support,
            )
        return cache[key].free(slot.date, slot.start_time, slot.end_time)

    def support_contact(self):
        # Cached: one footer lookup per request, not one per slot.
        if '_support_contact' not in self.__dict__:
            from Client.site_footer import tenant_has_line_contact

            self.__dict__['_support_contact'] = 'line' if tenant_has_line_contact(self.tenant) else 'service'
        return self.__dict__['_support_contact']

    def classes(self, template):
        if not template.shared_class_enabled or not self.ability_level:
            return {}
        if not self.resort:
            if self.campus_id:
                raise ValueError('校區或雪場設定無效')
            return {}
        campuses = self.resort.campuses.filter(client=self.tenant, is_active=True)
        try:
            if self.campus_id:
                campuses = campuses.filter(pk=self.campus_id)
            campus_ids = list(campuses.values_list('pk', flat=True)[:2])
        except ValueError:
            campus_ids = []
        if len(campus_ids) != 1:
            raise ValueError('校區或雪場設定無效')
        if not template.resorts.filter(pk=self.resort.pk).exists():
            raise ValueError('課程不適用於此雪場')
        classes = SharedCourseClass.all_objects.filter(
            client=self.tenant, campus_id=campus_ids[0], resort=self.resort, template=template,
            date__in=self.dates, ability_level=self.ability_level, language=self.language,
        )
        if template.shared_class_fixed_dates:
            classes = classes.filter(opening_mode='school')
        return {(row.date, row.start_time, row.end_time): row for row in classes}

    def coach_busy(self, coach_ids):
        if coach_ids and self.resort and self.resort.auto_scheduling_enabled:
            self._transfer_planner = CoachTransferPlanner(
                self.tenant, exclude_staff_link_id=self.staff_link_id, preview=True,
            )
            self._transfer_planner.load_conflicts(coach_ids, self.dates)
            self._pledged_transfer, self._pledged_transfer_active = transfer_hold_requirement(self.staff_link)
            return self._transfer_planner.availability.coach_busy(coach_ids, self.dates)
        busy = customer_coach_occupancy(
            self.tenant, coach_ids, self.dates, exclude_staff_link_id=self.staff_link_id,
        )
        for coach_id in coach_ids:
            for day in coach_leave_dates(coach_id, self.dates):
                busy.setdefault(coach_id, []).append((day, dt_time.min, dt_time.max))
        return busy

    def can_transfer_for(self, slots, coach_id):
        if not self.resort or not self.resort.auto_scheduling_enabled or any(
            slot.template.shared_class_enabled for slot in slots
        ):
            return False
        if not getattr(self, '_pledged_transfer_active', False):
            return False
        requests = [(slot, self.resort.name, coach_id) for slot in slots]
        return bool(self._transfer_planner.plan(requests, required=self._pledged_transfer, include_support=self.include_support))

    def reasons(self, slot, *, shared_class=None, coach=None, coach_busy=(), free_coaches=None):
        if coach and not is_employed_on(coach, slot.date):
            return [slot_reason(slot, 'closed', COACH_UNAVAILABLE_MESSAGE)]
        coach_id = coach.pk if coach else None
        if free_coaches is None and not slot.template.shared_class_enabled:
            free_coaches = self.free_coaches(slot, include_support=self.include_support)
        reasons = slot_unavailable_reasons(
            slot, closures=self.closures, resort_id=self.resort.pk if self.resort else None,
            exclude_staff_link_id=self.staff_link_id, now=self.now,
            shared_class=shared_class, requested_students=self.people_count,
            coach_id=coach_id, coach_busy=coach_busy, free_coaches=free_coaches,
            include_support=self.include_support,
        )
        if (coach_id and any(reason.code == 'coach_occupied' for reason in reasons)
                and all(reason.code in ('coach_occupied', 'full') for reason in reasons)
                and self.can_transfer_for([slot], coach_id)):
            return []
        return reasons


class CoachListAPI(APIView):
    """
    GET /api/coaches/
    查詢符合條件的教練列表

    參數：
    - resort: 雪場名稱
    - courseType: 課程類型 ID
    - abilityLevel: 能力等級（可選）
    """

    certification_category_labels = {
        'ski': '雙板',
        'snowboard': '單板',
        'other': '其他',
    }
    price_level_labels = {
        'Lv1': 'Lv1',
        'Lv2': 'Lv2',
        'Lv3': 'Lv3',
        'director': '校長 / 總監',
    }
    availability_status_labels = {
        'active': '可指定',
        'passive': '需確認',
        'unavailable': '不可接課',
    }

    def _format_certification(self, item):
        parts = []
        category = item.get('category')
        if category in self.certification_category_labels:
            parts.append(self.certification_category_labels[category])
        if item.get('certificate'):
            parts.append(str(item.get('certificate')).strip())
        if item.get('level'):
            parts.append(str(item.get('level')).strip())
        if item.get('note'):
            parts.append(str(item.get('note')).strip())
        return ' '.join([part for part in parts if part])

    def _get_booking_certifications(self, coach):
        certifications = coach.certifications if isinstance(coach.certifications, list) else []
        visible_certifications = []
        for item in certifications:
            if not isinstance(item, dict):
                continue
            if item.get('category') == 'photo':
                continue
            if item.get('show_on_website') is False:
                continue
            text = self._format_certification(item)
            if text:
                visible_certifications.append({
                    'category': item.get('category') or 'other',
                    'certificate': item.get('certificate') or '',
                    'level': item.get('level') or '',
                    'note': item.get('note') or '',
                    'text': text,
                })
        return visible_certifications

    def _parse_requested_dates(self, request):
        raw_values = []
        for key in ('courseDates', 'course_dates', 'dates', 'date'):
            raw_values.extend(request.GET.getlist(key))
            raw_values.extend(request.GET.getlist(f'{key}[]'))

        parsed_dates = []
        seen = set()
        for raw_value in raw_values:
            for raw_date in str(raw_value or '').split(','):
                raw_date = raw_date.strip()
                if not raw_date or raw_date in seen:
                    continue
                try:
                    parsed_date = datetime.strptime(raw_date, '%Y-%m-%d').date()
                except ValueError:
                    continue
                seen.add(raw_date)
                parsed_dates.append(parsed_date)
        return parsed_dates

    def _requested_campus_id(self, request, tenant):
        token = request.GET.get('staff_link')
        if token:
            try:
                campus_id = StaffBookingLink.objects.filter(
                    client=tenant, token=UUID(token),
                ).values_list('campus_id', flat=True).first()
            except ValueError:
                campus_id = None
            if campus_id:
                return campus_id
        raw = request.GET.get('campus_id') or request.GET.get('campusId')
        if not raw:
            return None
        try:
            campus_id = int(raw)
        except (TypeError, ValueError):
            return None
        return Campus.objects.filter(pk=campus_id, client=tenant).values_list('pk', flat=True).first()

    def _get_requested_session(self, request, tenant):
        session_id = (
            request.GET.get('timeSlot') or
            request.GET.get('time_slot') or
            request.GET.get('session_id') or
            ''
        )
        if not session_id:
            return None
        try:
            session_pk = int(session_id)
        except (TypeError, ValueError):
            return None
        return CourseSession.objects.filter(id=session_pk, is_active=True, template__course_type__category__client=tenant).first()

    def get(self, request, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error':str(exc)},status=404)
        resort_name = request.GET.get('resort', '')
        course_type = request.GET.get('courseType', '')
        ability_level = request.GET.get('abilityLevel', '')
        requested_dates = self._parse_requested_dates(request)
        requested_session = self._get_requested_session(request, tenant)
        course_template_id = (
            request.GET.get('courseTemplate') or
            request.GET.get('courseTemplateId') or
            request.GET.get('template_id') or
            ''
        )
        course_template = None
        if course_template_id:
            course_template = CourseTemplate.objects.select_related('course_type__category').prefetch_related('allowed_coaches').filter(
                id=course_template_id, course_type__category__client=tenant
            ).first()
            if course_template:
                course_type = str(course_template.course_type_id)

        # 1. 攝影課程不可指定教練
        if course_type == 'Photography':
            return Response({
                'coach_list': [],
                'courses': []
            }, status=status.HTTP_200_OK)

        # 2. 檢查雪場是否啟用自動排課
        try:
            resort_obj = resort_for_course(resort_name,client=tenant)
            if not resort_obj.auto_scheduling_enabled:
                return Response({
                    'coach_list': [],
                    'courses': []
                }, status=status.HTTP_200_OK)
        except Resorts.DoesNotExist:
            return Response({
                'coach_list': [],
                'courses': []
            }, status=status.HTTP_404_NOT_FOUND)

        # 3. 查詢符合條件的教練
        coach_ids_resort = CoachResort.objects.filter(
            resort__id=resort_obj.id
        ).values_list('coach_id', flat=True)

        course_levels = list(CoachCourseLevel.objects.filter(
            course_type=course_type, coach__client=tenant,
        ).order_by('pk'))

        # 交集：同時符合雪場和課程類型
        coach_ids = set(coach_ids_resort) & {level.coach_id for level in course_levels}
        allowed_coach_ids = set()
        if course_template:
            allowed_coach_ids = {coach.pk for coach in course_template.allowed_coaches.all()}

        # 如果有能力等級要求，再過濾
        if ability_level:
            ability_order = [item[0] for item in ABILITY_LEVEL_CHOICES]
            normalized_ability_level = normalize_ability_level(ability_level)
            try:
                desired_ability_index = ability_order.index(normalized_ability_level)
            except ValueError:
                desired_ability_index = -1

            def coach_can_teach_selected_ability(ccl):
                raw_levels = ccl.ability_levels or []
                if isinstance(raw_levels, str):
                    raw_levels = [item.strip() for item in raw_levels.split(',') if item.strip()]
                for raw_level in raw_levels:
                    normalized_raw_level = normalize_ability_level(raw_level)
                    try:
                        if ability_order.index(normalized_raw_level) >= desired_ability_index:
                            return True
                    except ValueError:
                        continue
                return False

            coach_ids_ability = [
                ccl.coach_id
                for ccl in course_levels
                if coach_can_teach_selected_ability(ccl)
            ]
            coach_ids = coach_ids & set(coach_ids_ability)

        # 判斷用戶權限（管理員可看所有教練）
        is_manager = False
        if hasattr(request, 'user') and request.user.is_authenticated:
            user_profile = staff_profile(request.user, tenant)
            if user_profile:
                is_manager = user_profile.is_manager

        # This is the customer booking picker, including when staff previews it.
        # Console manual assignment uses a separate, campus-scoped endpoint.
        coaches = Coach.objects.filter(id__in=coach_ids, customer_selectable=True, is_support_coach=False, client=tenant)
        if not requested_dates:
            coaches = coaches.filter(Q(employment_end__isnull=True) | Q(employment_end__gte=timezone.localdate()))
        coaches = list(coaches)
        # Campus, language and availability follow the scheduler's designated-coach
        # rules, so every coach listed here can actually be scheduled.
        from .scheduler import campus_coach_ids, coach_profile_reasons
        campus_id = self._requested_campus_id(request, tenant)
        if campus_id is None and (request.GET.get('campus_id') or request.GET.get('campusId') or request.GET.get('staff_link')):
            # 明確帶了校區卻找不到（不存在或不屬於這所學校）：不可降級成不篩校區而列出全校區教練。
            return Response({'coach_list': [], 'courses': [], 'unavailable_reason_zh': '找不到所選校區，請重新選擇校區'})
        language = request.GET.get('language') or None
        campus_coaches = campus_coach_ids([coach.pk for coach in coaches], campus_id, tenant.pk)
        coaches = [
            coach for coach in coaches
            if not coach_profile_reasons(
                coach, client_id=tenant.pk, campus_id=campus_id, language=language, campus_coaches=campus_coaches,
                lesson_dates=requested_dates,
            )
        ]
        slots = [
            Slot(requested_session.template, day, requested_session.start_time, requested_session.end_time)
            for day in requested_dates
        ] if requested_session else []
        try:
            availability = PublicSlotAvailability(tenant, request.GET, requested_dates) if slots else None
            busy = availability.coach_busy({coach.pk for coach in coaches}) if availability else {}
            slot_reasons = [
                reason for slot in slots if not slot.template.shared_class_enabled
                for reason in availability.reasons(slot)
            ]
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        blocking_reason = next((reason for reason in slot_reasons if reason.code != 'full'), None)
        if blocking_reason:
            return Response({'coach_list': [], 'courses': [], 'unavailable_reason_zh': blocking_reason.message_zh})
        levels = {}
        for level in course_levels:
            levels.setdefault(level.coach_id, level)

        # 組裝教練資料
        coach_list = []
        unavailable_reason = ''
        lang_map = {
            "zh": "中文",
            "en": "英文",
            "yue": "粵語",
        }

        for coach in coaches:
            course_level = levels.get(coach.pk)
            if course_template:
                from .scheduler import coach_matches_course_template
                if course_level is None or not coach_matches_course_template(
                    coach,
                    course_template,
                    coach_course_level=course_level,
                    allowed_coach_ids=allowed_coach_ids,
                ):
                    continue
            conflicts = [
                reason for slot in slots for reason in slot_unavailable_reasons(
                    slot, check_capacity=False, coach_id=coach.pk, coach_busy=busy.get(coach.pk, ()),
                )
            ]
            uses_transfer = (
                bool(conflicts) and (course_template is None or course_template.pk == requested_session.template_id)
                and availability.can_transfer_for(slots, coach.pk)
            )
            if conflicts and not uses_transfer:
                unavailable_reason = (
                    '所選時段有教練已被占用，目前沒有可用教練，請改選其他日期或時段。'
                    if slot_reasons else '部分教練在所選時段已被占用，請改選教練或時段。'
                )
                continue
            if slot_reasons and not uses_transfer:
                continue
            price_level = course_level.price_level if course_level else 'Lv1'
            ability_levels_raw = course_level.ability_levels if course_level else []
            ability_levels = normalize_ability_levels(ability_levels_raw)
            certifications = self._get_booking_certifications(coach)

            # 處理語言
            languages = coach.languages or ""
            if isinstance(languages, str):
                languages = [l.strip() for l in languages.split(',') if l.strip()]
            elif not isinstance(languages, list):
                languages = ['中文']

            languages = [lang_map.get(l, l) for l in languages]

            # 處理圖片
            image_url = coach.img if coach.img else 'https://host.flashfalcon.info/static/manager/img/logo.png'

            coach_data = {
                'pk': coach.pk,
                'name': f"{coach.name} (僅管理員可見)" if is_manager and coach.availability_status != 'active' else coach.name,
                'description': "",
                'specialties': [],
                'languages': languages,
                'image': image_url,
                'price_level': price_level,
                'price_level_label': self.price_level_labels.get(price_level, price_level),
                'ability_levels': ability_levels,
                'availability_status': coach.availability_status,
                'availability_status_label': self.availability_status_labels.get(
                    coach.availability_status,
                    coach.availability_status
                ),
                'requires_confirmation': coach.availability_status == 'passive',
                **({'requires_checkout_confirmation': True} if uses_transfer else {}),
                'certifications': certifications,
                'certification_text': ' / '.join([item['text'] for item in certifications]),
            }
            coach_list.append(coach_data)

        return Response({
            'coach_list': coach_list,
            'courses': [],
            'template_rule': course_template.get_minimum_coach_price_level_display() if course_template and course_template.minimum_coach_price_level else '',
            'unavailable_reason_zh': unavailable_reason or (slot_reasons[0].message_zh if slot_reasons else ''),
        }, status=status.HTTP_200_OK)


class WebsiteCoachListAPI(APIView):
    """
    GET /booking/<client_code>/api/website-coaches/
    Public website coach cards controlled by Coach.website_enabled.
    """
    permission_classes = []

    certification_category_labels = {
        'ski': '雙板 Ski',
        'snowboard': '單板 Snowboard',
        'other': '其他',
    }

    def _format_certification(self, item):
        parts = []
        category = item.get('category')
        if category in self.certification_category_labels:
            parts.append(self.certification_category_labels[category])
        if item.get('certificate'):
            parts.append(str(item.get('certificate')).strip())
        if item.get('level'):
            parts.append(str(item.get('level')).strip())
        if item.get('note'):
            parts.append(str(item.get('note')).strip())
        return ' '.join([part for part in parts if part])

    def _get_website_certifications(self, coach):
        certifications = coach.certifications if isinstance(coach.certifications, list) else []
        visible_certifications = []
        for item in certifications:
            if not isinstance(item, dict):
                continue
            if item.get('category') == 'photo':
                continue
            if item.get('show_on_website') is False:
                continue
            text = self._format_certification(item)
            if text:
                visible_certifications.append({
                    'category': item.get('category') or 'other',
                    'certificate': item.get('certificate') or '',
                    'level': item.get('level') or '',
                    'note': item.get('note') or '',
                    'text': text,
                })
        return visible_certifications

    def get(self, request, client_code=None):
        try:
            coaches = Coach.objects.filter(website_enabled=True)

            slug = request.query_params.get('slug')
            if slug:
                coaches = coaches.filter(website_slug=slug)
            include_profile = request.query_params.get('include_profile') == '1'

            client = resolve_tenant_client(client_code)
            coaches = coaches.filter(client=client)

            coaches = coaches.prefetch_related(
                'course_levels__course_type__category',
            ).order_by('website_sort_order', 'id')

            language_labels = {
                'zh': '中文',
                'en': '英文',
                'yue': '粵語',
            }

            data = []
            for coach in coaches:
                language_codes = coach.languages or []
                if isinstance(language_codes, str):
                    language_codes = [item.strip() for item in language_codes.split(',') if item.strip()]
                else:
                    language_codes = list(language_codes)

                course_categories = []
                course_types = []
                for level in coach.course_levels.all():
                    course_type = level.course_type
                    if not course_type:
                        continue

                    category = getattr(course_type, 'category', None)
                    if category and getattr(category, 'service_type', '') == CourseCategory.SERVICE_TYPE_PHOTO:
                        continue

                    course_types.append(course_type.name)
                    if category:
                        course_categories.append(category.name)

                course_categories = list(dict.fromkeys(course_categories))
                course_types = list(dict.fromkeys(course_types))
                image_url = (coach.img or '').strip()
                if image_url.lower() == 'none':
                    image_url = ''

                website_certifications = self._get_website_certifications(coach)

                data.append({
                    'id': coach.id,
                    'name': coach.name or '',
                    'slug': coach.website_slug or '',
                    'image': image_url,
                    'languages': language_codes,
                    'languages_display': [language_labels.get(code, code) for code in language_codes],
                    'languages_text': ' / '.join([language_labels.get(code, code) for code in language_codes]),
                    'course_categories': course_categories,
                    'course_types': course_types,
                    'coach_type': ' / '.join([item['text'] for item in website_certifications] or course_categories or course_types),
                    'certifications': website_certifications,
                    'certification_text': ' / '.join([item['text'] for item in website_certifications]),
                    'card_bio': coach.website_card_bio or '',
                    'availability_status': coach.availability_status,
                    'sort_order': coach.website_sort_order,
                    **({'profile': {**read_coach_profile(coach), 'reviews': public_coach_reviews(coach)}} if include_profile else {}),
                })

            return Response({
                'code': 200,
                'msg': 'OK',
                'data': {'list': data, 'total': len(data)},
            }, status=status.HTTP_200_OK)
        except TenantResolutionError as e:
            return Response({'error': str(e)}, status=status.HTTP_404_NOT_FOUND)


class CoachBookingsAPI(APIView):
    """
    GET /api/coach-bookings/
    查詢教練的已預約時段和請假日期

    參數：
    - coach_id: 教練 ID
    """

    def get(self, request, client_code=None):
        try:
            tenant=resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error':str(exc)},status=404)
        coach_id = request.GET.get('coach_id', '')
        booked_slots = []
        unavailable_dates = []

        if coach_id and coach_id != "any":
            # 支援教練不開放客人端查詢
            coach_instance = get_object_or_404(Coach, pk=coach_id, client=tenant, is_support_coach=False)

            # 獲取已預約時段
            booked_slots = get_booked_slots(coach_instance)

            # 獲取已批准的請假日期
            approved_leaves = CoachLeaveRequest.objects.filter(
                coach=coach_instance,
                status='approved'
            )

            for leave in approved_leaves:
                current_date = leave.start_date
                while current_date <= leave.end_date:
                    unavailable_dates.append(current_date.strftime('%Y-%m-%d'))
                    current_date += timedelta(days=1)

        return Response({
            "coach_id": coach_id,
            "booked_slots": booked_slots,
            "unavailable_dates": unavailable_dates
        }, status=status.HTTP_200_OK)

class CalculatePriceAPI(APIView):
    """
    GET /api/calculate-price/
    計算課程價格

    參數：
    - template_id: 課程模板 ID
    - people_count: 人數
    - date: 日期 (YYYY-MM-DD)
    - resort: 雪場名稱
    """

    def get(self, request, client_code=None):
        try:
            template_id = request.GET.get('template_id')
            people_count = int(request.GET.get('people_count', 1))
            # 接受 'date' 或 'course_date' 兩種參數名
            date_str = request.GET.get('date') or request.GET.get('course_date')
            resort_name = request.GET.get('resort')

            if not all([template_id, date_str, resort_name]):
                return Response(
                    {'error': '缺少必要參數'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # 與下單共用同一條算價路徑,避免「顯示價」與「入帳價」不一致
            price = compute_course_price_authoritative(
                template_id=template_id,
                resort_name=resort_name,
                people_count=people_count,
                course_date=date_str,
                client=resolve_tenant_client(client_code),
            )

            template = CourseTemplate.objects.get(id=template_id)
            resort = resort_for_course(resort_name,client=resolve_tenant_client(client_code))
            coach_id = request.GET.get('coach') or request.GET.get('coach_id')
            coach = selected_coach_for_school(coach_id, template.course_type.category.client_id)
            if coach:
                if not is_employed_on(coach, datetime.strptime(date_str, '%Y-%m-%d').date()):
                    return Response({'code': 'outside_employment', 'message': COACH_UNAVAILABLE_MESSAGE}, status=400)
                if not coach.customer_selectable or coach.is_support_coach:
                    return Response({'error': '這位教練目前不開放指定，請改選其他教練或「不指定教練」'}, status=400)
                from .scheduler import coach_matches_course_template, course_template_restriction_label
                if not coach_matches_course_template(coach, template):
                    rule_label = course_template_restriction_label(template) or '指定教練限制'
                    return Response(
                        {'error': f'此課程模板需要符合教練條件（{rule_label}），請重新選擇教練'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            equipment_mapping = {
                'self_rent': 'rentWithoutyourself',
                'own_equipment': 'ownWithoutAssistance',
                'class_time_help': 'assistDuringCourse',
                'extra_time_help': 'purchaseAssistanceTime',
            }
            equipment_option = request.GET.get('equipment_option') or request.GET.get('equipmentOption')
            equipment_value = equipment_mapping.get(equipment_option) if equipment_option else None
            language_value = request.GET.get('language') or 'zh'
            bookings_count = int(request.GET.get('bookings_count') or 1)
            coach_fee, language_fee, equipment_fee = compute_addon_fees_authoritative(
                resort=resort,
                coach=coach,
                course_type=template.course_type,
                language=language_value,
                equipment_value=equipment_value,
                people_count=people_count,
                bookings_count=bookings_count,
                course_template=template,
            )
            lesson_fee_policy = policy_for(resort.client)
            if template_waives(lesson_fee_policy, template.pk):
                coach_fee = 0
            return Response({
                'price': price,
                'course_fee': price,
                'coach_fee': coach_fee,
                **({'lesson_coach_fee_enabled': True} if lesson_fee_policy is not None else {}),
                'language_fee': language_fee,
                'equipment_rental_fee': equipment_fee,
                'total_price': price + coach_fee + language_fee + equipment_fee,
                'course_type_id': template.course_type.id,
                'course_type_name': template.course_type.name,
                'course_template_name': template.name,
                'duration_hours': template.duration_hours,
                'billing_mode': template.billing_mode,
                'billing_mode_label': template.get_billing_mode_display(),
            }, status=status.HTTP_200_OK)

        except (PriceCalculationError, ValueError) as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


def merge_resort_names(*name_lists):
    names = []
    seen = set()
    for name_list in name_lists:
        for name in name_list:
            if not name:
                continue
            key = str(name)
            if key in seen:
                continue
            seen.add(key)
            names.append(key)
    return names


def get_category_frontend_resorts(category):
    explicit_resorts = list(category.available_resorts.values_list('name', flat=True))
    active_template_resorts = list(CourseTemplate.objects.filter(
        course_type__category=category,
        is_active=True,
    ).exclude(resorts__isnull=True).values_list('resorts__name', flat=True).distinct())
    template_resorts = list(get_frontend_priced_course_templates().filter(
        course_type__category=category,
        resorts=F('pricing_options__resort'),
    ).exclude(resorts__isnull=True).values_list('resorts__name', flat=True).distinct())

    # 前台預約以「實際可預約模板」綁定的雪場為準；若尚未建立模板綁定，再退回大類設定。
    if active_template_resorts:
        return merge_resort_names(template_resorts)
    return merge_resort_names(explicit_resorts)


def get_course_type_frontend_resorts(course_type):
    explicit_resorts = list(course_type.available_resorts.values_list('name', flat=True))
    active_template_resorts = list(course_type.templates.filter(
        is_active=True,
    ).exclude(resorts__isnull=True).values_list('resorts__name', flat=True).distinct())
    template_resorts = list(get_frontend_priced_course_templates().filter(
        course_type=course_type,
        resorts=F('pricing_options__resort'),
    ).exclude(resorts__isnull=True).values_list('resorts__name', flat=True).distinct())

    # 同大類邏輯：有模板雪場時，避免舊的類型雪場設定把不可預約雪場帶到前台。
    if active_template_resorts:
        return merge_resort_names(template_resorts)
    return merge_resort_names(explicit_resorts)


def get_frontend_bookable_course_templates(today=None):
    """
    前台可選課程：已啟用、目前在報名窗口內，且課程季節尚未結束。

    不檢查 course_start_date <= today，因為未來雪季只要已開放報名就應可預約。
    """
    today = today or timezone.localdate()
    return CourseTemplate.objects.filter(
        is_active=True,
    ).filter(
        Q(booking_open_date__isnull=True) | Q(booking_open_date__lte=today),
        Q(booking_close_date__isnull=True) | Q(booking_close_date__gte=today),
        Q(course_end_date__isnull=True) | Q(course_end_date__gte=today),
    )


def get_frontend_priced_course_templates(today=None, resort_name=None):
    templates = get_frontend_bookable_course_templates(today).filter(
        pricing_options__is_active=True,
    )
    if resort_name:
        templates = templates.filter(pricing_options__resort__name=resort_name)
    return templates.distinct()


class CourseCategoryListAPI(APIView):
    """
    GET /api/course-categories/
    獲取指定客戶的課程大類

    返回：課程大類列表（單板/雙板/攝影等）
    """
    permission_classes = []  # 公開 API

    def get(self, request, client_code=None):
        service_type = request.GET.get('service_type')
        has_service_type_column = model_table_has_column(CourseCategory, 'service_type')

        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=(
                status.HTTP_404_NOT_FOUND if client_code else status.HTTP_400_BAD_REQUEST
            ))
        categories = CourseCategory.objects.filter(client=client)

        if has_service_type_column and service_type:
            categories = categories.filter(service_type=service_type)

        if not has_service_type_column:
            categories = categories.only('id', 'name', 'display_order')

        categories = categories.order_by('display_order', 'pk')

        data = []
        for category in categories:
            category_service_type = (
                category.service_type
                if has_service_type_column
                else infer_legacy_category_service_type(category.name)
            )
            if service_type and category_service_type != service_type:
                continue
            data.append({
                'id': category.id,
                'name': category.name,
                'service_type': category_service_type,
                'display_order': category.display_order,
                'available_resorts': get_category_frontend_resorts(category)
            })

        return Response(data, status=status.HTTP_200_OK)


class ResortListAPI(APIView):
    """
    GET /api/resorts/
    獲取所有雪場列表

    返回：雪場列表
    """
    permission_classes = []  # 公開 API

    def get(self, request, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)
        resorts = Resorts.objects.filter(
            client=tenant, frontend_booking_enabled=True, campuses__is_active=True,
        ).prefetch_related(
            'campuses',
            'equipment_rental_items',
            'equipment_assistance_time_slots',
            'equipment_assistance_time_slots__course_templates',
        ).order_by('display_order', 'pk').distinct()

        data = []
        for resort in resorts:
            data.append({
                'name': resort.name,
                'display_name': resort.display_name,
                'auto_scheduling_enabled': resort.auto_scheduling_enabled,
                'campuses': [
                    {'id': campus.id, 'name': campus.name, 'code': campus.code}
                    for campus in resort.campuses.all() if campus.is_active
                ],
                'equipment_rental_items': [
                    {
                        'id': item.id,
                        'code': item.code,
                        'name': item.name,
                        'daily_price': item.daily_price,
                        'additional_day_price': item.additional_day_price,
                        'is_active': item.is_active,
                        'display_order': item.display_order,
                        'description': item.description,
                    }
                    for item in resort.equipment_rental_items.all()
                    if item.is_active
                ],
                'equipment_time_slots': [
                    {
                        'id': slot.id,
                        'equipment_option': slot.equipment_option,
                        'lesson_duration': slot.lesson_duration,
                        'session_period': slot.session_period,
                        'day_type': slot.day_type,
                        'course_template_ids': list(slot.course_templates.values_list('id', flat=True)),
                        'course_template_names': [template.name for template in slot.course_templates.all()],
                        'label': slot.display_label(),
                        'start_time': slot.start_time.strftime('%H:%M') if slot.start_time else None,
                        'end_time': slot.end_time.strftime('%H:%M') if slot.end_time else None,
                        'is_active': slot.is_active,
                        'display_order': slot.display_order,
                        'description': slot.description,
                    }
                    for slot in resort.equipment_assistance_time_slots.all()
                    if slot.is_active
                ],
            })

        return Response(data, status=status.HTTP_200_OK)


class CourseTypeListAPI(APIView):
    """
    GET /api/course-types/
    獲取所有課程類型

    可選參數：
    - category_id: 課程大類 ID（篩選用）
    """
    permission_classes = []  # 公開 API

    def get(self, request, client_code=None):
        category_id = request.GET.get('category_id')
        resort_name = request.GET.get('resort')

        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=(
                status.HTTP_404_NOT_FOUND if client_code else status.HTTP_400_BAD_REQUEST
            ))

        course_types = CourseType.objects.filter(category__client=client).prefetch_related('available_resorts')
        priced_templates = get_frontend_priced_course_templates().filter(course_type__category__client=client)

        if category_id:
            try:
                category_id = int(category_id)
            except ValueError:
                return Response({'error': '課程大類 ID 格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)
            if category_id < 1:
                return Response({'error': '課程大類 ID 格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)
            course_types = course_types.filter(category_id=category_id)
            priced_templates = priced_templates.filter(course_type__category_id=category_id)

        priced_type_ids = set(priced_templates.values_list('course_type_id', flat=True))

        if resort_name:
            resort_priced_templates = priced_templates.filter(pricing_options__resort__name=resort_name)
            template_bound_ids = set(resort_priced_templates.filter(
                resorts__name=resort_name,
            ).values_list('course_type_id', flat=True))
            types_with_template_resorts = set(course_types.filter(
                templates__is_active=True,
            ).exclude(
                templates__resorts__isnull=True,
            ).values_list('id', flat=True))
            explicit_fallback_ids = set(course_types.filter(
                id__in=set(resort_priced_templates.values_list('course_type_id', flat=True)),
                available_resorts__name=resort_name,
            ).exclude(
                id__in=types_with_template_resorts,
            ).values_list('id', flat=True))

            course_types = course_types.filter(id__in=template_bound_ids | explicit_fallback_ids)
        else:
            course_types = course_types.filter(id__in=priced_type_ids)

        course_types = course_types.distinct().order_by('display_order', 'id')

        data = []
        for course_type in course_types:
            data.append({
                'id': course_type.id,
                'name': course_type.name,
                'category_id': course_type.category_id,
                'display_order': course_type.display_order,
                'available_resorts': get_course_type_frontend_resorts(course_type)
            })

        return Response(data, status=status.HTTP_200_OK)


class CourseTemplateListAPI(APIView):
    """
    GET /api/course-templates/
    獲取所有課程模板

    可選參數：
    - course_type_id: 課程類型 ID（篩選用）
    - resort: 雪場名稱（篩選用）
    """
    permission_classes = []  # 公開 API

    def get(self, request, client_code=None):
        course_type_id = request.GET.get('course_type_id')
        resort_name = request.GET.get('resort')

        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=(
                status.HTTP_404_NOT_FOUND if client_code else status.HTTP_400_BAD_REQUEST
            ))

        templates = get_frontend_priced_course_templates().filter(
            course_type__category__client=client,
        ).select_related('course_type').prefetch_related('resorts', 'allowed_coaches')

        if course_type_id:
            try:
                course_type_id = int(course_type_id)
            except ValueError:
                return Response({'error': '課程類型 ID 格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)
            if course_type_id < 1:
                return Response({'error': '課程類型 ID 格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)
            templates = templates.filter(course_type_id=course_type_id)

        if resort_name:
            templates = templates.filter(
                resorts__name=resort_name,
                pricing_options__resort__name=resort_name,
            )

        if not settings.SHARED_CLASS_FEATURE_ENABLED:
            templates = templates.filter(shared_class_enabled=False)

        templates = templates.annotate(
            course_type_name_value=F('course_type__name'),
            category_name_value=F('course_type__category__name'),
        ).distinct().order_by(
            'course_type__category__display_order',
            'course_type__display_order',
            'display_order',
            'duration_hours',
            'id',
        )

        data = []
        for template in templates:
            data.append({
                'id': template.id,
                'name': template.name,
                'course_type_id': template.course_type_id,
                'course_type_name': template.course_type_name_value,
                'category_name': template.category_name_value,
                'duration_hours': template.duration_hours,
                'max_capacity': template.max_capacity,
                'billing_mode': template.billing_mode,
                'minimum_group_size': template.minimum_group_size,
                'shared_class_enabled': template.shared_class_enabled,
                'shared_class_fixed_dates': template.shared_class_fixed_dates,
                'shared_class_minimum_students': template.shared_class_minimum_students,
                'minimum_student_level': template.minimum_student_level,
                'display_order': template.display_order,
                'is_active': template.is_active,
                'resorts': list(template.resorts.values_list('name', flat=True)),
                'booking_open_date': template.booking_open_date.isoformat() if template.booking_open_date else None,
                'booking_close_date': template.booking_close_date.isoformat() if template.booking_close_date else None,
                'course_start_date': template.course_start_date.isoformat() if template.course_start_date else None,
                'course_end_date': template.course_end_date.isoformat() if template.course_end_date else None,
                'minimum_coach_price_level': template.minimum_coach_price_level,
                'minimum_coach_price_level_label': template.get_minimum_coach_price_level_display(),
                'allowed_coaches': list(template.allowed_coaches.values_list('id', flat=True)),
            })

        return Response(data, status=status.HTTP_200_OK)


class CourseSessionListAPI(APIView):
    """
    GET /api/course-sessions/
    獲取課程時段列表

    可選參數：
    - template_id: 課程模板 ID（篩選用）
    - date: 檢查特定日期是否可預約（YYYY-MM-DD）
            若帶此參數，會檢查 booking 視窗、course 期間、容量
    """
    permission_classes = []  # 公開 API

    def get(self, request, client_code=None):

        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=(
                status.HTTP_404_NOT_FOUND if client_code else status.HTTP_400_BAD_REQUEST
            ))

        template_id = request.GET.get('template_id')
        date_str = request.GET.get('date')
        sessions = CourseSession.objects.filter(
            is_active=True, template__course_type__category__client=client,
        ).select_related('template__course_type__category')

        if template_id:
            try:
                template_id = int(template_id)
            except ValueError:
                return Response({'error': '課程方案 ID 格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)
            if template_id < 1:
                return Response({'error': '課程方案 ID 格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)
            sessions = sessions.filter(template_id=template_id)

        sessions = sessions.order_by('start_time')

        # 若帶 date 參數，檢查日期合法性
        check_date = None
        if date_str:
            try:
                check_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                return Response({'error': '日期格式錯誤'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            availability = PublicSlotAvailability(client, request.GET, [check_date]) if check_date else None
            coach = selected_coach_for_school(request.GET.get('coach_id'), client.pk) if check_date else None
            busy = availability.coach_busy({coach.pk}).get(coach.pk, ()) if coach else ()
            classes = {}
            data = []
            for session in sessions:
                tmpl = session.template
                if tmpl.shared_class_enabled and not settings.SHARED_CLASS_FEATURE_ENABLED:
                    continue
                shared_class = None
                reasons = []
                if check_date:
                    if check_date < availability.now.date() or not template_open_on(tmpl, check_date, availability.now.date()):
                        continue
                    key = (check_date, session.start_time, session.end_time)
                    if tmpl.pk not in classes:
                        classes[tmpl.pk] = availability.classes(tmpl)
                    shared_class = classes[tmpl.pk].get(key)
                    if tmpl.shared_class_enabled and tmpl.shared_class_fixed_dates and not shared_class:
                        continue
                    reasons = availability.reasons(Slot(tmpl, *key), shared_class=shared_class,
                                                   coach=coach, coach_busy=busy)
                closed_reason = next((r.message_zh for r in reasons if r.code in ('closed', 'started', 'party_too_large')), '')
                is_full = any(r.code == 'full' for r in reasons)
                support_available = bool(check_date) and availability.support_available(Slot(tmpl, check_date, session.start_time, session.end_time), reasons)
                shared_count = shared_class.registered_students if shared_class else 0
                data.append({
                    'id': session.id,
                    'template_id': session.template.id,
                    'start_time': session.start_time.strftime('%H:%M'),
                    'end_time': session.end_time.strftime('%H:%M'),
                    'is_active': session.is_active,
                    'is_full': is_full,
                    **({'support_available': True, 'support_contact': availability.support_contact()} if support_available else {}),
                    'is_closed': bool(closed_reason),
                    'closed_reason_zh': closed_reason,
                    **({'unavailable_reason_zh': reasons[0].message_zh} if reasons else {}),
                    **({'is_coach_occupied': True} if any(r.code == 'coach_occupied' for r in reasons) else {}),
                    'shared_class': ({
                        'status': shared_class.status,
                        'registered_students': shared_count,
                        'minimum_students': shared_class.minimum_students,
                        'remaining_capacity': max(shared_class.max_capacity - shared_count, 0),
                        'opening_mode': shared_class.opening_mode,
                    } if shared_class else None),
                })

        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        return Response(data, status=status.HTTP_200_OK)


class CourseAvailableDatesAPI(APIView):
    """
    GET /api/course-templates/<id>/available-dates/?month=YYYY-MM
    回傳指定模板在某月的可預約日期清單

    用於前端日曆禁用不可選日期
    """
    permission_classes = []

    def get(self, request, template_id, client_code=None):
        from datetime import date
        from calendar import monthrange

        try:
            client = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=(
                status.HTTP_404_NOT_FOUND if client_code else status.HTTP_400_BAD_REQUEST
            ))

        try:
            tmpl = CourseTemplate.objects.get(
                pk=template_id, is_active=True, course_type__category__client=client,
            )
        except CourseTemplate.DoesNotExist:
            return Response({'error': '模板不存在'}, status=status.HTTP_404_NOT_FOUND)
        if tmpl.shared_class_enabled and not settings.SHARED_CLASS_FEATURE_ENABLED:
            return Response({'error': '模板不存在'}, status=status.HTTP_404_NOT_FOUND)

        # 解析月份
        month_str = request.GET.get('month')
        today = timezone.localdate()
        if month_str:
            try:
                year, month = map(int, month_str.split('-'))
                monthrange(year, month)
            except (ValueError, AttributeError):
                year, month = today.year, today.month
        else:
            year, month = today.year, today.month

        # 取得月內所有日期
        _, last_day = monthrange(year, month)
        dates = [date(year, month, day) for day in range(1, last_day + 1)]
        try:
            availability = PublicSlotAvailability(client, request.GET, dates)
            classes = availability.classes(tmpl)
            coach = selected_coach_for_school(request.GET.get('coach_id'), client.pk)
            busy = availability.coach_busy({coach.pk}).get(coach.pk, ()) if coach else ()
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        sessions = list(tmpl.sessions.filter(is_active=True).values_list('start_time', 'end_time'))
        available_dates = []
        unavailable_dates = {}
        shared_class_dates = {}
        support_days = set()
        for day in dates:
            if day < availability.now.date() or not template_open_on(tmpl, day, availability.now.date()):
                continue
            day_key = day.isoformat()
            reasons = []
            has_available_slot = False
            for start, end in sessions:
                shared_class = classes.get((day, start, end))
                if tmpl.shared_class_enabled and tmpl.shared_class_fixed_dates and not shared_class:
                    continue
                slot_reasons = availability.reasons(
                    Slot(tmpl, day, start, end), shared_class=shared_class, coach=coach, coach_busy=busy,
                )
                has_available_slot |= not slot_reasons
                reasons.extend(slot_reasons)
                if slot_reasons and availability.support_available(Slot(tmpl, day, start, end), slot_reasons):
                    support_days.add(day_key)
                if shared_class and not any(reason.code in ('closed', 'started') for reason in slot_reasons):
                    count = shared_class.registered_students
                    shared_class_dates.setdefault(day_key, []).append({
                        'start_time': start.strftime('%H:%M'),
                        'end_time': end.strftime('%H:%M'),
                        'status': shared_class.status,
                        'registered_students': count,
                        'minimum_students': shared_class.minimum_students,
                        'remaining_capacity': max(shared_class.max_capacity - count, 0),
                    })
                if has_available_slot and not tmpl.shared_class_enabled:
                    break
            if has_available_slot:
                available_dates.append(day_key)
            elif reasons:
                unavailable_dates[day_key] = {
                    'code': reasons[0].code, 'message_zh': reasons[0].message_zh,
                    **({'support_available': True} if day_key in support_days else {}),
                }

        return Response({
            'template_id': tmpl.id,
            'template_name': tmpl.name,
            'month': f'{year}-{month:02d}',
            'booking_open_date': tmpl.booking_open_date.isoformat() if tmpl.booking_open_date else None,
            'booking_close_date': tmpl.booking_close_date.isoformat() if tmpl.booking_close_date else None,
            'course_start_date': tmpl.course_start_date.isoformat() if tmpl.course_start_date else None,
            'course_end_date': tmpl.course_end_date.isoformat() if tmpl.course_end_date else None,
            'available_dates': available_dates,
            'unavailable_dates': unavailable_dates,
            **({'support_contact': availability.support_contact()} if any(
                row.get('support_available') for row in unavailable_dates.values()) else {}),
            'shared_class_dates': shared_class_dates,
        }, status=status.HTTP_200_OK)


def quote_reservation_rewards(request, tenant, user, summary, *, preview=False):
    from .loyalty import checkout_rewards
    requested = request.data.get('reward_points', 0)
    code = request.data.get('member_referral_code', '')
    try:
        revision, rules, allocations, available = checkout_rewards(tenant, user, summary, requested, code)
        error = ''
    except ValueError as exc:
        if not preview:
            raise
        revision, rules, allocations, available = checkout_rewards(tenant, user, summary, 0, '')
        error = str(exc)
    reward_total = sum(item['discount'] for item in allocations)
    if not preview and (requested or code):
        if request.data.get('loyalty_revision') != revision or request.data.get('loyalty_discount') != reward_total:
            raise ValueError('紅利或推薦優惠已變更，請重新試算')
    return revision, rules, allocations, {
        'enabled': rules['enabled'] and bool(user), 'available': available, 'revision': revision,
        'redemption_rate': rules['twd_per_reward'], 'discount': reward_total, 'error': error,
        'referrals_enabled': bool(rules['referrer_rewards'] or rules['new_member_rewards']),
    }


def _staff_checkout_cart(link, cart_data):
    if not link.cart_snapshot:
        return cart_data, False
    public_snapshot = public_staff_cart_snapshot(link.cart_snapshot)
    if cart_data != public_snapshot:
        raise ValueError('代客訂課連結的課程內容已變更，請向工作人員索取新連結')
    if link.quoted_total is None:
        return public_snapshot, False

    # The matching public cart identifies the stored lessons; use only decisions from their saved quote.
    snapshot = public_staff_cart_snapshot(link.cart_snapshot, include_staff_fee=True)
    has_approved_fee = False
    for item in snapshot:
        for course in item['courses']:
            decision = course.pop(STAFF_FEE_KEY, None)
            if (
                isinstance(decision, dict)
                and decision.get('source') == 'staff_link'
                and decision.get('version') == 1
                and decision.get('mode') in ('charge', 'waive')
                and type(decision.get('actor_id')) is int and decision['actor_id'] > 0
                and isinstance(decision.get('reason'), str) and decision['reason'].strip()
                and type(course.get('coachFee')) is int and course['coachFee'] >= 0
            ):
                course[STAFF_FEE_KEY] = decision
                has_approved_fee = True
    return snapshot, has_approved_fee


class DiscountPreviewAPI(APIView):
    """
    POST /api/discount-preview/
    Preview cart discounts before creating reservations.
    """
    permission_classes = []

    def post(self, request, client_code=None):
        try:
            cart_data = request.data.get('cart', [])
            if not cart_data:
                return Response({
                    'code': 400,
                    'msg': '購物車是空的'
                }, status=status.HTTP_400_BAD_REQUEST)

            tenant_client = resolve_tenant_client(client_code)
            trusted_staff_price = False
            if token := request.data.get('staff_link'):
                staff_link = StaffBookingLink.objects.filter(token=token, client=tenant_client).first()
                version = request.data.get('staff_link_version', 0)
                if (not staff_link or not staff_link.is_available or type(version) is not int
                        or version != staff_link.snapshot_version):
                    raise ValueError('代客訂課連結內容已變更，請重新確認金額')
                cart_data, trusted_staff_price = _staff_checkout_cart(staff_link, cart_data)
            summary = calculate_cart_discount_summary(
                cart_data,
                tenant_client,
                user=get_request_user_or_none(request),
                contact_info=normalize_contact_info(request),
                trusted_staff=trusted_staff_price,
                discount_code=request.data.get('discount_code') or request.data.get('discountCode') or '',
                locale=request.data.get('checkout_locale'),
            )
            _, _, rewards, loyalty = quote_reservation_rewards(
                request, tenant_client, get_request_user_or_none(request), summary, preview=True,
            )
            return Response({
                'code': 200,
                'msg': 'OK',
                'subtotal': summary['subtotal'],
                'discount_total': summary['discount_total'] + loyalty['discount'],
                'total': summary['total'] - loyalty['discount'],
                'item_subtotals': summary['item_subtotals'],
                'item_discount_amounts': ([amount + reward['discount'] for amount, reward in zip(summary['item_discount_amounts'], rewards)]
                                          if rewards else summary['item_discount_amounts']),
                'loyalty': loyalty,
                'applied_discounts': summary['applied_discounts'],
                'discount_code_error': summary['discount_code_error'],
                **({'order_date_notice': summary['order_date_notice']} if summary.get('order_date_notice') else {}),
                'is_new_customer': summary['is_new_customer'],
            }, status=status.HTTP_200_OK)

        except CoachOutsideEmployment as error:
            return Response({'code': 'outside_employment', 'message': str(error)}, status=400)
        except (PriceCalculationError, ValueError, TenantResolutionError) as e:
            return Response({
                'code': 400,
                'msg': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({
                'code': 500,
                'msg': f'折扣試算失敗: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class CreateReservationAPI(APIView):
    """
    POST /api/create-reservation/
    創建預約（從購物車提交）

    請求格式：
    {
        "cart": [
            {
                "coach": number | "any",
                "peopleCount": number,
                "abilityLevel": string,
                "equipment": boolean,
                "equipmentOption": string | null,
                "language": string | null,
                "resort": string,
                "courseCategory": string,
                "courses": [
                    {
                        "date": "YYYY-MM-DD",
                        "courseTypeId": number,
                        "courseTypeName": string,
                        "courseTemplateId": number,
                        "courseTemplateName": string,
                        "durationHours": number,
                        "timeSlotStart": "HH:MM",
                        "timeSlotEnd": "HH:MM",
                        "price": number
                    }
                ],
                "totalPrice": number
            }
        ]
    }

    返回：
    {
        "code": 200,
        "msg": "預約成功",
        "reservation_group_ids": [1, 2, ...]
    }
    """

    @collect_scheduling_metrics
    @transaction.atomic
    def post(self, request, client_code=None):
        request_user = get_request_user_or_none(request)
        if request_user is None:
            return Response({'code': 401, 'msg': '請先登入會員，再送出訂單'}, status=401)
        try:
            tenant = resolve_tenant_client(client_code)
            request_id = request.data.get('checkout_request_id')
            request_id = UUID(str(request_id)) if request_id is not None else None
        except (TenantResolutionError, ValueError) as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        tenant = Client.objects.select_for_update().get(pk=tenant.pk)
        if request_id is None:
            return self._checkout(request, tenant, request_user)
        if not request_user.is_active:
            return Response({'msg': '會員帳號已停用，請重新登入'}, status=403)

        content = {
            key: value for key, value in request.data.items()
            if key not in ('checkout_request_id', 'checkout_locale', 'loyalty_revision', 'loyalty_discount')
        }
        digest = sha256(json.dumps(
            content, cls=DjangoJSONEncoder, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
        ).encode()).hexdigest()
        scope = {'client': tenant, 'user': request_user, 'request_id': request_id}
        previous = CheckoutSubmission.objects.filter(**scope).first()
        if previous:
            if previous.request_digest != digest:
                return Response({
                    'code': 'checkout_request_changed', 'message': '這次結帳內容已變更，請確認後重新送出。',
                }, status=409)
            group_ids = set(previous.response.get('reservation_group_ids', ()))
            active_groups = ReservationGroup.objects.live().filter(client=tenant, user=request_user, pk__in=group_ids)
            active_groups = active_groups.filter(pk__in=Reservation.objects.live().exclude(
                status__in=('cancelled', 'deleted'),
            ).values('group_id'))
            if not group_ids or active_groups.count() != len(group_ids):
                return Response({
                    'code': 'checkout_order_unavailable', 'message': '原訂單已失效，請重新確認課程後下單。',
                }, status=409)
            return Response(previous.response, status=200)
        response = self._checkout(request, tenant, request_user)
        if response.status_code == 200:
            CheckoutSubmission.objects.create(**scope, request_digest=digest, response=response.data)
        return response

    def _checkout(self, request, tenant_client, request_user):
        try:
            contact_info = normalize_contact_info(request)
            cart_data = request.data.get('cart', [])
            staff_link_token = request.data.get('staff_link')
            staff_link = None
            trusted_staff_price = False
            if staff_link_token:
                # Hold writers and checkout must acquire the tenant before the link.
                staff_link = StaffBookingLink.objects.select_for_update().filter(
                    token=staff_link_token, client=tenant_client,
                ).first()
                if not staff_link or not staff_link.is_open:
                    return Response({'code': 400, 'msg': '這個代客訂課連結已失效，請向工作人員索取新連結'}, status=400)
                version = request.data.get('staff_link_version', 0)
                if type(version) is not int or version != staff_link.snapshot_version:
                    return Response({
                        'code': 409, 'error': 'staff_link_updated', 'msg': '內容已更新，請重新確認金額',
                    }, status=409)
                if not staff_link.is_available:
                    return Response({'code': 400, 'msg': '這個代客訂課連結已失效，請向工作人員索取新連結'}, status=400)
                cart_data, trusted_staff_price = _staff_checkout_cart(staff_link, cart_data)
                contact_info['staff_link_token'] = str(staff_link.token)

            if not cart_data:
                return Response({
                    'code': 400,
                    'msg': '購物車為空'
                }, status=status.HTTP_400_BAD_REQUEST)

            shared_items = [item for item in cart_data if any(
                CourseTemplate.objects.filter(
                    id=course.get('courseTemplateId'), shared_class_enabled=True,
                ).exists() for course in item.get('courses') or []
            )]
            if shared_items and not settings.SHARED_CLASS_FEATURE_ENABLED:
                raise ValueError('團體湊班尚未開放，請選其他課程')
            if shared_items and (len(cart_data) != 1 or len(shared_items[0]['courses']) != 1):
                raise ValueError('團體湊班課程請單獨下單，避免與其他課程的付款時間混淆')

            if not contact_info.get('phone'):
                return Response({
                    'code': 400,
                    'msg': '請填寫聯絡電話'
                }, status=status.HTTP_400_BAD_REQUEST)
            if not contact_info.get('messenger_type') or not contact_info.get('messenger_id'):
                return Response({
                    'code': 400,
                    'msg': '請選擇通訊軟體並填寫聯繫 ID'
                }, status=status.HTTP_400_BAD_REQUEST)
            if request.data.get('accepted_policy') is not True:
                return Response({
                    'code': 400,
                    'msg': '請先閱讀並同意取消及更改政策'
                }, status=status.HTTP_400_BAD_REQUEST)
            contact_info['policy_accepted_at'] = timezone.now().isoformat()

            if not module_enabled(tenant_client, 'booking'):
                return Response({'error':'此學校目前未開放新增預約'},status=503)
            if not User.objects.select_for_update().filter(pk=request_user.pk, is_active=True).exists():
                return Response({'msg': '會員帳號已停用，請重新登入'}, status=403)
            require_open_booking_resorts((item.get('resort') for item in cart_data), client=tenant_client)
            if getattr(request, 'checkout_consent_channel', None) == 'legacy_chat':
                contact_info['policy_consent_channel'] = 'legacy_chat'
            else:
                try:
                    contact_info['policy_acceptance'] = accepted_checkout_policies(tenant_client, request.data.get('policy_acceptance'))
                except ValueError as exc:
                    return Response({'code': 400, 'msg': str(exc)}, status=400)
            conflict_scope = {
                'exclude_staff_link_id': staff_link.pk if staff_link else None,
                'staff_campus_id': staff_link.campus_id if staff_link else None,
            }
            strict_channel = getattr(request, 'checkout_consent_channel', None) == 'legacy_chat'
            transfers = []
            required = None
            if not strict_channel:
                required, held = transfer_hold_requirement(staff_link)
                if not held:
                    return self._transfer_conflict()
                transfers = lock_and_plan_transfers(
                    tenant_client, cart_booking_slots(tenant_client, cart_data),
                    exclude_staff_link_id=conflict_scope['exclude_staff_link_id'], required=required,
                )
                if required and transfers is None:
                    return self._transfer_conflict()
                transfers = transfers or []
            conflicts = checkout_slot_conflicts(tenant_client, cart_data, **conflict_scope, coach_transfers=transfers)
            support_slots = set()
            if conflicts:
                # Our own coaches are full but a support coach is free: the order is accepted,
                # staff must confirm it (assign the coach) before the customer may pay.
                # LINE chat booking keeps the strict full-slot rejection (no support-coach relaxation).
                support_slots = None if strict_channel or transfers or required else support_confirmation_slots(
                    tenant_client, cart_data, conflicts, **conflict_scope,
                )
                if support_slots is None:
                    return Response(slot_conflict_response(conflicts), status=409)
            if transfers:
                try:
                    SessionAuthentication().enforce_csrf(request)
                except PermissionDenied:
                    return Response({'code': 403, 'msg': '請重新開啟結帳頁面後再送出'}, status=403)
            support_resort_ids = dict(Resorts.objects.filter(
                client=tenant_client, name__in={item.get('resort') for item in cart_data},
            ).values_list('name', 'pk')) if support_slots else {}
            discount_code = request.data.get('discount_code') or request.data.get('discountCode') or ''
            rebuild_discount_usage(tenant_client)
            discount_summary = calculate_cart_discount_summary(
                cart_data,
                tenant_client,
                user=request_user,
                contact_info=contact_info,
                discount_code=discount_code,
                trusted_staff=trusted_staff_price,
                locale=request.data.get('checkout_locale'),
            )
            if discount_code and discount_summary.get('discount_code_error'):
                if transfers:
                    transaction.set_rollback(True)
                return Response({
                    'code': 400,
                    'msg': discount_summary['discount_code_error']
                }, status=status.HTTP_400_BAD_REQUEST)

            item_pricing = discount_summary.get('item_pricing') or []
            if (item_pricing or trusted_staff_price) and len(item_pricing) != len(cart_data):
                raise PriceCalculationError('無法核對每組課程價格，請重新試算')

            created_group_ids = []
            created_reservations = []
            reservation_discount_rules = {}
            reservation_groups = []
            item_discounts = discount_summary.get('item_discount_amounts') or []
            applied_discount_details = discount_summary.get('applied_discount_details') or []
            from .loyalty import start_order_loyalty
            loyalty_revision, loyalty_rules, reward_allocations, _ = quote_reservation_rewards(
                request, tenant_client, request_user, discount_summary,
            )

            from .learning_portal import booking_profile_choices
            learner_choices = booking_profile_choices(request, cart_data)
            # 為每個購物車項目創建預約組
            for index, item in enumerate(cart_data):
                item_discount_amount = item_discounts[index] if index < len(item_discounts) else 0
                item_applied_discounts = [discount for discount in applied_discount_details if discount.get('allocations', {}).get(index, 0) > 0]
                reward = reward_allocations[index] if reward_allocations else {}
                if reward.get('discount'):
                    item_discount_amount += reward['discount']
                    item_applied_discounts.append({'name': '會員紅利／推薦折抵'})
                group_id, reservation, group = self._create_reservation_group(
                    request_user,
                    item,
                    tenant_client,
                    contact_info,
                    discount_amount=item_discount_amount,
                    applied_discounts=item_applied_discounts,
                    learner_choices=learner_choices[index],
                    lesson_fee_snapshots=item_pricing[index].get('lesson_coach_fees') if item_pricing else None,
                )
                created_group_ids.append(group_id)
                created_reservations.append(reservation)
                reservation_discount_rules[reservation.pk] = {
                    discount['id'] for discount in item_applied_discounts if 'id' in discount
                }
                reservation_groups.append(group)
                if support_slots and not reservation.shared_course_class_id and cart_item_needs_support(item, support_slots, support_resort_ids):
                    reservation.requires_support_confirmation = True
                    reservation.status = 'manual_assignment_needed'
                    reservation.save(update_fields=['requires_support_confirmation', 'status'])
                if reward.get('discount') and (reservation.discount_amount < item_discount_amount or reservation.payment_amount <= 0):
                    raise ValueError('課程價格已變更，請重新試算紅利折抵')
                start_order_loyalty(group, loyalty_revision, loyalty_rules, **reward)

            from .currency import initialize_order_currency
            for created_group in reservation_groups:
                initialize_order_currency(created_group, request.data.get('currency', 'TWD'), expected_rate=request.data.get('currency_rate'))

            shared_classes = {
                reservation.shared_course_class_id: reservation.shared_course_class
                for reservation in created_reservations if reservation.shared_course_class_id
            }
            for shared_class in shared_classes.values():
                was_collecting = shared_class.status == 'collecting'
                shared_class.refresh_readiness()
                if was_collecting and shared_class.status == 'ready':
                    from .operations import payment_expiration_for
                    for class_group in ReservationGroup.objects.live().filter(
                        pk__in=shared_class.reservations.live().exclude(status__in=['cancelled', 'deleted']).values('group_id'),
                    ):
                        class_group.payments.live().filter(status='unpaid').update(
                            expires_at=payment_expiration_for(class_group),
                        )

            if (transfers or required) and (
                any(transfer.expires_at <= timezone.now() for transfer in transfers)
                or not transfer_hold_requirement(staff_link)[1]
            ):
                transaction.set_rollback(True)
                return self._transfer_conflict()

            if staff_link:
                release_holds(staff_link, converted=True)
                staff_link.used_by = request_user
                staff_link.used_at = timezone.now()
                staff_link.save(update_fields=['used_by', 'used_at'])

            if transfers:
                apply_coach_transfers(transfers)

            # 檢查是否需要自動排課
            # 只有當雪場啟用自動排課時才進行（包括指定教練的預約也需要檢查衝突）
            reservations_need_scheduling = []
            for resv in created_reservations:
                if resv.shared_course_class_id or resv.requires_support_confirmation:
                    continue
                if resv.resort and resv.resort.auto_scheduling_enabled:
                    reservations_need_scheduling.append(resv)

            for shared_class in shared_classes.values():
                if shared_class.status != 'ready':
                    continue
                representative = shared_class.reservations.live().exclude(
                    status__in=['cancelled', 'deleted'],
                ).order_by('id').first()
                if representative and representative.resort.auto_scheduling_enabled and representative.status == 'created':
                    reservations_need_scheduling.append(representative)

            # 如果有需要排課的預約，調用排課系統
            if reservations_need_scheduling:
                from .scheduler import assign_coachs, public_scheduling_conflict_details

                success, report = measure_scheduling(
                    tenant_client.pk, SchedulingSource.CHECKOUT, assign_coachs,
                    reservations_to_assign=reservations_need_scheduling, new_order=True,
                )

                if not success:
                    if transfers or required:
                        transaction.set_rollback(True)
                        return self._transfer_conflict()
                    # 自動排課失敗：訂單保留，標記為待人工排課（不刪、不可付款）
                    error_detail = report.get('error', '自動排課失敗')
                    conflict_info = public_scheduling_conflict_details(report)

                    # 將所有相關預約標記為排課失敗，交由客服處理。
                    affected_reservations = list(created_reservations)
                    for shared_class in shared_classes.values():
                        affected_reservations.extend(shared_class.reservations.live().exclude(
                            status__in=['cancelled', 'deleted'],
                        ))
                    for resv in affected_reservations:
                        resv.status = 'auto_assignment_failed'
                        resv.save(update_fields=['status'])

                    return Response({
                        'code': 200,
                        'msg': '訂單已建立但自動排課失敗，請等待客服聯繫或改選其他日期',
                        'reservation_group_ids': created_group_ids,
                        'scheduling_failed': True,
                        'conflict_details': conflict_info,
                        'requires_payment': False,  # 失敗訂單先不開放付款
                    }, status=status.HTTP_200_OK)

                msg = f'成功創建 {len(created_group_ids)} 個預約並完成教練分配'
                for original_id, split_ids in report.get('split_reservation_ids', {}).items():
                    for split_id in split_ids:
                        reservation_discount_rules[split_id] = reservation_discount_rules.get(original_id, ())
            else:
                # 雪場未啟用自動排課
                msg = f'成功創建 {len(created_group_ids)} 個預約（等待手動分配教練）'

            for shared_class in shared_classes.values():
                if shared_class.status != 'ready':
                    continue
                class_reservations = list(shared_class.reservations.live().exclude(
                    status__in=['cancelled', 'deleted'],
                ).order_by('id'))
                representative = class_reservations[0]
                if representative.preferred_coach_id:
                    for member in class_reservations[1:]:
                        member.preferred_coach_id = representative.preferred_coach_id
                        member.status = representative.status
                        member.save(update_fields=['preferred_coach', 'status'])
                        member.bookings.live().update(is_scheduled=True)

            record_checkout_discount_usage(tenant_client, reservation_discount_rules)
            if shared_classes and any(shared_class.status == 'collecting' for shared_class in shared_classes.values()):
                return Response({
                    'code': 200,
                    'msg': '團體班報名成功，滿人後會通知付款',
                    'reservation_group_ids': created_group_ids,
                    'requires_payment': False,
                    'shared_class_status': 'collecting',
                }, status=status.HTTP_200_OK)

            if any(group_has_pending_coach_confirmation(group) for group in reservation_groups):
                return Response({
                    'code': 200,
                    'msg': PENDING_COACH_CONFIRMATION_MESSAGE,
                    'reservation_group_ids': created_group_ids,
                    'scheduling_failed': False,
                    'pending_coach_confirmation': True,
                    'requires_payment': False,
                }, status=status.HTTP_200_OK)

            # 為每個預約組創建付款記錄

            from .models import Payment
            from snowland.settings import PAYMENT_HOST

            payment_urls = []
            support_group_ids = []
            groups_to_pay = list(reservation_groups)
            for shared_class in shared_classes.values():
                if shared_class.status == 'ready':
                    groups_to_pay = list({
                        reservation.group_id: reservation.group
                        for reservation in shared_class.reservations.live().exclude(
                            status__in=['cancelled', 'deleted'],
                        ).select_related('group')
                    }.values())
            for group in groups_to_pay:
                if group.payments.live().exists():
                    payment = group.payments.live().order_by('-created_at').first()
                else:
                    # 創建付款記錄
                    from .operations import payment_expiration_for, resolve_payment_account, schedule_group_notifications
                    awaiting_support = group_awaiting_support_confirmation(group)
                    payment = Payment.objects.create(
                        reservation_group=group,
                        user=group.user,
                        status='unpaid',
                        payment_method='TT',  # 預設為匯款，用戶可在付款頁面選擇
                        payment_account=resolve_payment_account(group),
                        # 等客服確認期間不計時；指派後 sync_group_payment_window 才開始算付款期限。
                        expires_at=None if awaiting_support else payment_expiration_for(group),
                        DataJSON={'contact': group.booking_contact}
                    )
                    if awaiting_support:
                        # 付款連結的「訂單成立」通知等客服指派教練後才寄出。
                        support_group_ids.append(group.pk)
                        continue
                    schedule_group_notifications(group, 'order_created')

                    # 生成付款URL
                    payment_url = payment_url_for_group(PAYMENT_HOST, group)
                    if group.pk in created_group_ids:
                        payment_urls.append({
                            'reservation_group_id': group.pk,
                            'payment_url': payment_url
                        })
                if payment.status == 'unpaid' and group.reservations.live().filter(shared_course_class__status='ready').exists():
                    from .operations import schedule_group_notifications
                    schedule_group_notifications(group, 'shared_class_ready')

            # 根據預約組數量決定返回格式
            response_data = {
                'code': 200,
                'msg': msg,
                'reservation_group_ids': created_group_ids,
                'scheduling_failed': False
            }

            if support_group_ids:
                response_data['support_confirmation_needed'] = True
                response_data['support_confirmation_group_ids'] = support_group_ids
                response_data['msg'] = support_confirmation_message(tenant_client)
            if support_group_ids and not payment_urls:
                response_data['requires_payment'] = False
                return Response(response_data, status=status.HTTP_200_OK)
            if len(payment_urls) == 1:
                # 單一預約組，直接返回payment_url
                response_data['payment_url'] = payment_urls[0]['payment_url']
                response_data['requires_payment'] = True
            else:
                # 多個預約組，返回所有payment_urls
                response_data['payment_urls'] = payment_urls
                response_data['requires_payment'] = True

            return Response(response_data, status=status.HTTP_200_OK)

        except CoachOutsideEmployment as error:
            transaction.set_rollback(True)
            return Response({'code': 'outside_employment', 'message': str(error)}, status=409)
        except (PriceCalculationError, ValueError, TenantResolutionError) as e:
            transaction.set_rollback(True)
            # 算價失敗 / 前後端對帳不一致 / 租戶解析失敗 → 拒單,且明確告知前端原因
            data = {'code': 400, 'msg': str(e)}
            if getattr(e, 'reason_codes', None):
                data['reason_codes'] = e.reason_codes
            return Response(data, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            transaction.set_rollback(True)
            return Response({
                'code': 500,
                'msg': f'預約失敗: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @staticmethod
    def _transfer_conflict():
        return Response({'code': 'coach_occupied', 'message': TRANSFER_UNAVAILABLE}, status=409)

    def _create_order_group(self, user, item, tenant_client, contact_info=None, *, applied_discounts=()):
        from .models import ReservationGroup
        # 絕對不能 client=NULL — 否則後台 filter(client=tenant) 撈不到,訂單會消失
        if tenant_client is None:
            raise TenantResolutionError('內部錯誤:tenant_client 為 None,拒絕建單以免訂單消失')

        # 創建 ReservationGroup（綁到對應的 client，後台才能依租戶過濾出來）
        contact_info = contact_info or {}
        if not contact_info.get('referral_source') and not contact_info.get('staff_link_token'):
            raise ValueError('請選擇「從哪裡得知／活動來源」')
        group_name = contact_info.get('name') or f"{item['courseCategory']} - {item['resortName']}"
        try:
            resort = Resorts.objects.get(client=tenant_client, name=item['resort'])
        except Resorts.DoesNotExist:
            raise ValueError(f"找不到雪場: {item['resort']}")
        campus_options = Campus.objects.filter(client=tenant_client, is_active=True, resorts=resort)
        staff_link = None
        if contact_info.get('staff_link_token'):
            staff_link = StaffBookingLink.objects.filter(
                token=contact_info['staff_link_token'], client=tenant_client, is_active=True
            ).select_related('campus', 'created_by').first()
        campus_id = item.get('campusId') or item.get('campus_id')
        if staff_link:
            campus = staff_link.campus
            if not campus_options.filter(id=campus.id).exists():
                raise ValueError('代客訂課連結的校區無法使用所選雪場')
        elif campus_id:
            campus = campus_options.filter(id=campus_id).first()
            if not campus:
                raise ValueError('所選校區不能使用這個雪場')
        elif campus_options.count() == 1:
            campus = campus_options.first()
        elif not campus_options.exists():
            if Campus.objects.filter(client=tenant_client).exists():
                # 已有校區表示雪場可能被總部刻意解除歸屬；舊購物車不能把設定加回去。
                raise ValueError('雪場目前未分配到可用校區，請重新選擇雪場或聯絡客服')
            # 舊租戶尚無任何校區時，維持原本的首次訂課相容行為。
            campus, _ = Campus.objects.get_or_create(
                client=tenant_client,
                code='main',
                defaults={'name': '主要校區', 'description': '系統自動建立，可在後台改名。'},
            )
            campus.resorts.add(resort)
        else:
            raise ValueError('請先選擇校區')
        hny_ranges = next((discount[HNY_ORDER_DATE_RANGES] for discount in applied_discounts
                           if HNY_ORDER_DATE_RANGES in discount), None)
        group = ReservationGroup.objects.create(
            client=tenant_client,
            campus=campus,
            user=user,
            name=group_name,
            booking_contact={**contact_info, HNY_ORDER_DATE_RANGES: hny_ranges} if hny_ranges else contact_info,
            marketing_source='員工訂課連結' if staff_link else contact_info.get('referral_source', ''),
            marketing_source_detail=staff_link.title if staff_link else contact_info.get('referral_source_detail', ''),
            referral_user=staff_link.created_by if staff_link else None,
            source_ip=contact_info.get('source_ip'),
            source_country=contact_info.get('source_country', ''),
            arrangement_tracked=True,
        )

        return group

    def _create_reservation_group(
        self,
        user,
        item,
        tenant_client=None,
        contact_info=None,
        discount_amount=0,
        applied_discounts=None,
        learner_choices=None,
        lesson_fee_snapshots=None,
    ):
        """創建單個預約組及其相關記錄"""
        group = self._create_order_group(user, item, tenant_client, contact_info, applied_discounts=applied_discounts or ())

        # 創建 Reservation
        reservation = self._create_reservation(
            group,
            item,
            discount_amount=discount_amount,
            applied_discounts=applied_discounts or [],
            persist_bookings=True,
            lesson_fee_snapshots=lesson_fee_snapshots,
        )

        if reservation.course_template and reservation.course_template.shared_class_enabled:
            self._join_shared_class(reservation, item)

        from .learning_portal import set_checkout_learners
        from .participants import ensure_reservation_members
        from .rebooking import copy_rebook_learners
        ensure_reservation_members(reservation)
        set_checkout_learners(reservation, learner_choices, user)
        copy_rebook_learners(reservation, item.get('rebookSource'), user)

        from .operations import record_order_revision
        record_order_revision(group, user=user, change_type='create', reason='客戶建立訂單')

        return group.id, reservation, group

    def _join_shared_class(self, reservation, item):
        template = reservation.course_template
        if template.billing_mode != 'per_person':
            raise ValueError('團體湊班只能使用每人計價的課程模板')
        if len(item['courses']) != 1 or reservation.bookings.live().count() != 1:
            raise ValueError('團體湊班每筆訂單只能選一堂課')
        if reservation.is_preferred_coach:
            raise ValueError('團體湊班由學校安排同一位教練，不能個別指定教練')
        counts = reservation.ability_level_counts or {}
        if len(counts) != 1:
            raise ValueError('團體湊班的學員需為相同程度，請分開下單')
        if template.shared_class_minimum_students > template.max_capacity:
            raise ValueError('此團體班成班人數大於人數上限，請管理員修正設定')
        booking = reservation.bookings.live().get()
        slot = {
            'client': reservation.group.client, 'campus': reservation.group.campus,
            'resort': reservation.resort, 'template': template, 'date': booking.date,
            'start_time': booking.start_time, 'end_time': booking.end_time,
            'ability_level': next(iter(counts)), 'language': reservation.language,
        }
        classes = SharedCourseClass.all_objects.select_for_update()
        if template.shared_class_fixed_dates:
            shared_class = classes.live().filter(**slot, opening_mode='school').first()
        else:
            shared_class, _ = classes.get_or_create(**slot, defaults={
                'minimum_students': template.shared_class_minimum_students,
                'max_capacity': template.max_capacity,
            })
        unavailable = shared_class_unavailable(
            Slot(template, booking.date, booking.start_time, booking.end_time), shared_class, reservation.number_of_people,
        )
        if unavailable:
            raise ValueError(unavailable.message_zh)
        reservation.shared_course_class = shared_class
        reservation.save(update_fields=['shared_course_class'])


    def _create_reservation(self, group, item, discount_amount=0, applied_discounts=None, *,
                            persist_bookings=False, lesson_fee_snapshots=None):
        """創建單個預約記錄"""
        from .models import Reservation

        # 獲取雪場對象
        try:
            resort = Resorts.objects.get(client=group.client, name=item['resort'])
        except Resorts.DoesNotExist:
            raise ValueError(f"找不到雪場: {item['resort']}")

        # 獲取課程類型（從第一個課程）
        first_course = item['courses'][0]
        try:
            course_type = CourseType.objects.get(id=first_course['courseTypeId'], category__client_id=group.client_id)
        except CourseType.DoesNotExist:
            raise ValueError(f"找不到課程類型: {first_course['courseTypeId']}")

        # 指定教練必須屬於訂單的學校，不接受跨校或不存在的教練。
        coach_instance = selected_coach_for_school(item.get('coach'), group.client_id)
        is_preferred = coach_instance is not None

        # 映射裝備選項
        equipment_mapping = {
            'self_rent': 'rentWithoutyourself',
            'own_equipment': 'ownWithoutAssistance',
            'class_time_help': 'assistDuringCourse',
            'extra_time_help': 'purchaseAssistanceTime',
        }
        equipment_value = None
        if item.get('equipmentOption'):
            equipment_value = equipment_mapping.get(item['equipmentOption'])

        course_template = select_cart_group_course_template(item['courses'], course_type, resort)
        if coach_instance:
            from .scheduler import coach_matches_course_template, course_template_restriction_label
            if not coach_matches_course_template(coach_instance, course_template):
                rule_label = course_template_restriction_label(course_template) or '指定教練限制'
                raise ValueError(f'此課程模板需要符合教練條件（{rule_label}），請重新選擇教練')
            from .scheduler import require_coach_profile
            # Same campus, language and availability rules as the scheduler.
            require_coach_profile(
                coach_instance, client_id=group.client_id, campus_id=group.campus_id,
                language=item.get('language', 'zh') or 'zh',
            )
            require_coach_employment(
                coach_instance, (datetime.strptime(course['date'], '%Y-%m-%d').date() for course in item['courses']),
            )
        selected_session_start = first_course.get('timeSlotStart')
        if not selected_session_start and first_course.get('timeSlotId'):
            session = CourseSession.objects.filter(id=first_course.get('timeSlotId')).first()
            selected_session_start = session.start_time if session else None
        equipment_time_slot, equipment_time_label = resolve_equipment_assistance_time_slot(
            resort,
            equipment_value,
            item.get('equipmentAssistanceTimeSlotId') or item.get('equipment_assistance_time_slot_id'),
            duration_hours=course_template.duration_hours if course_template else None,
            session_start_time=selected_session_start,
            course_template_id=first_course.get('courseTemplateId'),
        )

        # 後端權威算價:逐堂重算課程費,並從 ResortFee 算附加費,完全不採用前端 price / totalPrice
        people_count = parse_people_count(item)
        ability_level_counts = normalize_student_level_counts(item, people_count)
        if course_template and people_count < course_template.minimum_group_size and not course_template.shared_class_enabled:
            raise ValueError(
                f'「{course_template.name}」每筆預約至少 {course_template.minimum_group_size} 人'
            )
        if course_template and party_limit_message(course_template, people_count):
            raise ValueError(party_limit_message(course_template, people_count))
        if course_template and course_template.minimum_student_level:
            required_rank = ABILITY_LEVEL_KEYS.index(course_template.minimum_student_level) if course_template.minimum_student_level in ABILITY_LEVEL_KEYS else 0
            if any(ABILITY_LEVEL_KEYS.index(level) < required_rank for level in ability_level_counts):
                raise ValueError(f'「{course_template.name}」只開放等級 {required_rank} 以上學員')
        course_fees = []
        for course in item['courses']:
            course_fees.append(compute_course_price_authoritative(
                template_id=course.get('courseTemplateId'),
                resort_name=item['resort'],
                people_count=people_count,
                course_date=course['date'],
            ))
        course_fee = sum(course_fees)

        bookings_count = len(item['courses'])
        language_value = item.get('language', 'zh') or 'zh'
        coach_fee, language_fee, equipment_fee = compute_addon_fees_authoritative(
            resort=resort,
            coach=coach_instance,
            course_type=course_type,
            language=language_value,
            equipment_value=equipment_value,
            people_count=people_count,
            bookings_count=bookings_count,
            course_template=course_template,
        )

        if lesson_fee_snapshots is not None:
            coach_fee = sum(fee['coach'] for fee in lesson_fee_snapshots)
        backend_total = course_fee + coach_fee + language_fee + equipment_fee
        applied_discounts = applied_discounts or []
        discount_amount = min(int(discount_amount or 0), backend_total)
        discount_code = ', '.join([discount.get('code', '') for discount in applied_discounts if discount.get('code')])
        discount_name = ', '.join([discount.get('name', '') for discount in applied_discounts if discount.get('name')])

        # 對帳:前端 totalPrice 是使用者「看到要付的最終金額」,所以比的是 backend_total
        client_total = item.get('totalPrice')
        if client_total is not None:
            try:
                client_total_int = int(client_total)
            except (TypeError, ValueError):
                raise ValueError('totalPrice 格式錯誤')
            if client_total_int != backend_total:
                raise ValueError(
                    f'價格不一致(顯示={client_total_int} / 後端={backend_total}),請重新整理頁面'
                )

        # 創建預約(total_fee 會在 Reservation.save() 自動加總)
        reservation = Reservation.objects.create(
            group=group,
            is_preferred_coach=is_preferred,
            preferred_coach=coach_instance,
            need_equipment=item.get('equipment', False),
            equipment=equipment_value,
            language=language_value,
            resort=resort,
            course_type=course_type,
            course_template=course_template,
            max_ability_level=max(ability_level_counts, key=ABILITY_LEVEL_KEYS.index),
            ability_level_counts=ability_level_counts,
            status='created',
            number_of_people=people_count,
            course_fee=course_fee,
            language_fee=language_fee,
            coach_fee=coach_fee,
            equipment_rental_fee=equipment_fee,
            discount_amount=discount_amount,
            discount_code=discount_code[:255],
            discount_name=discount_name[:255],
            equipment_assistance_time_slot=equipment_time_slot,
            equipment_assistance_time_label=equipment_time_label,
        )

        if persist_bookings:
            coach_snapshots = lesson_fee_snapshots if lesson_fee_snapshots is not None else [
                {'coach': coach_fee // len(course_fees)} for _ in course_fees
            ]
            for course, lesson_fee, coach_snapshot in zip(item['courses'], course_fees, coach_snapshots):
                self._create_booking(reservation, course, fee_snapshot={'course': lesson_fee, **coach_snapshot})
        return reservation

    def _create_booking(self, reservation, course, *, fee_snapshot=None):
        """創建單個課程預約記錄"""
        from .models import Booking
        template_id=course.get('courseTemplateId')
        if template_id and not CourseTemplate.objects.filter(pk=template_id,course_type_id=reservation.course_type_id,
                course_type__category__client_id=reservation.group.client_id).exists():
            raise ValueError('課程模板不屬於此訂單的公司或課程類型')

        # 解析日期和時間
        booking_date = datetime.strptime(course['date'], '%Y-%m-%d').date()

        start_time = parse_booking_time(course['timeSlotStart'])
        end_time = parse_booking_time(course['timeSlotEnd'])

        # 創建預約課程
        booking = Booking.objects.create(
            reservation=reservation,
            fee_snapshot=fee_snapshot,
            course_template_id=template_id,
            course_type=course.get('courseTypeName', ''),
            course_name=course.get('courseTemplateName', ''),
            date=booking_date,
            start_time=start_time,
            end_time=end_time,
            is_scheduled=False
        )

        return booking


class StaffBookingLinkResolveAPI(APIView):
    permission_classes = []

    def get(self, request, token, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        link = StaffBookingLink.objects.filter(token=token, client=tenant).select_related('campus', 'created_by').first()
        if not link or not link.is_available:
            return Response({'error': '這個代客訂課連結已失效'}, status=404)
        get_token(request._request)
        snapshot = public_staff_cart_snapshot(link.cart_snapshot)
        course_names = staff_cart_course_names(snapshot, client_id=tenant.pk)
        return Response({
            'token': str(link.token), 'title': link.title,
            'campus': {'id': link.campus_id, 'name': link.campus.name},
            'created_by': link.created_by.get_full_name() or link.created_by.username,
            'cart_snapshot': snapshot,
            **({'course_names': course_names} if course_names else {}),
            'snapshot_version': link.snapshot_version,
            'quoted_total': link.quoted_total,
        }, headers={'Cache-Control': 'no-store'})


def paid_class_group_url(group):
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if not payment or payment.status != 'paid' or not group.reservations.live().exclude(status__in=['cancelled', 'deleted']).exists():
        return ''
    from .operations import validate_class_group_url
    try:
        return validate_class_group_url(group.line_group_url)
    except ValueError:
        return ''


def member_visible_coach_name(reservation, bookings, today):
    coach = reservation.preferred_coach
    if coach is None:
        return '安排中'
    if reservation.is_preferred_coach and reservation.shared_course_class_id is None:
        return coach.name
    if reservation.course_type and reservation.course_type.category.service_type == 'photo':
        return coach.name
    if reservation.status in {'auto_assigned', 'manually_assigned', 'form_filled', 'completed'} and any(
        booking.is_scheduled and booking.date <= today for booking in bookings
    ):
        return coach.name
    return '安排中'


def _member_equipment_assistance(reservation, course_bookings):
    slot = reservation.equipment_assistance_time_slot
    label = reservation.get_equipment_assistance_time_display()
    if not reservation.equipment_assistance_time_label and slot and slot.start_time and slot.end_time:
        label = f'{slot.start_time:%H:%M}–{slot.end_time:%H:%M}'
    if not label:
        return None

    day_type = slot.day_type if slot else ''
    offset = timedelta(days=1 if day_type == 'previous_day' else 0)
    dates = sorted({(booking.date - offset).isoformat() for booking in course_bookings}) if slot else []
    return {'label': label, 'day_type': day_type, 'dates': dates}


class MemberCenterAPI(APIView):
    def get(self, request, client_code=None):
        if not request.user.is_authenticated:
            return Response({'error': '請先登入'}, status=401)
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)

        from .models import MemberLoyaltyAccount
        with transaction.atomic():
            if not User.objects.select_for_update().filter(pk=request.user.pk, is_active=True).exists():
                return Response({'error': '會員帳號已停用，請重新登入'}, status=403)
            profile = school_member_profile(request.user, tenant)
            loyalty, _ = MemberLoyaltyAccount.objects.get_or_create(client=tenant, user=request.user)
        from .loyalty import get_loyalty_policy, level_label
        _, loyalty_rules = get_loyalty_policy(tenant)
        from .class_group_qr import paid_group_qr_url
        waiver_document = get_current_waiver(tenant)
        local_now = timezone.localtime()
        today = local_now.date()
        groups = ReservationGroup.objects.live().filter(
            client=tenant, user=request.user,
        ).select_related('campus').prefetch_related(
            'payments',
            'cancellation_requests',
            'reservations__resort',
            'reservations__course_type__category',
            'reservations__course_template',
            'reservations__shared_course_class',
            'reservations__preferred_coach',
            'reservations__bookings',
            'reservations__members__invitation',
        ).order_by('-created_at')

        orders = []
        shared_student_counts = {}
        for group in groups:
            reservations = []
            for reservation in group.reservations.live().exclude(status='deleted').select_related(
                'equipment_assistance_time_slot',
            ):
                shared_summary = None
                shared = reservation.shared_course_class
                if shared and shared.client_id == tenant.pk and reservation.status != 'cancelled':
                    if shared.pk not in shared_student_counts:
                        shared_student_counts[shared.pk] = sum(shared.reservations.live().filter(
                            group__client=tenant,
                        ).exclude(status__in=['cancelled', 'deleted']).values_list('number_of_people', flat=True))
                    registered_students = shared_student_counts[shared.pk]
                    shared_summary = {
                        'status': shared.status,
                        'registered_students': registered_students,
                        'minimum_students': shared.minimum_students,
                        'other_students': max(registered_students - reservation.number_of_people, 0),
                        'ability_level_label': shared.get_ability_level_display(),
                    }
                course_bookings = sorted(reservation.bookings.live().all(), key=lambda item: (item.date, item.start_time, item.pk))
                bookings = [{
                    'id': booking.id,
                    'course_name': booking.course_name,
                    'date': str(booking.date),
                    'start_time': str(booking.start_time)[:5],
                    'end_time': str(booking.end_time)[:5],
                    'is_scheduled': booking.is_scheduled,
                } for booking in course_bookings]
                equipment_label = reservation.get_equipment_display() if (reservation.equipment or '').strip() else ''
                reservations.append({
                    'id': reservation.id,
                    'resort': reservation.resort.display_name if reservation.resort else '未指定',
                    'course_type': reservation.course_type.name if reservation.course_type else '',
                    'service_type': reservation.course_type.category.service_type if reservation.course_type else 'ski',
                    'course_template': reservation.course_template.name if reservation.course_template else '',
                    'equipment_label': equipment_label,
                    'equipment_assistance': (
                        _member_equipment_assistance(reservation, course_bookings) if equipment_label else None
                    ),
                    'coach': member_visible_coach_name(reservation, course_bookings, today),
                    'is_shared_class': reservation.shared_course_class_id is not None,
                    'is_preferred_coach': reservation.is_preferred_coach and reservation.shared_course_class_id is None,
                    'shared_class_summary': shared_summary,
                    'status': reservation.status,
                    'people': reservation.number_of_people,
                    'student_count': reservation.members.live().count(),
                    'missing_students': max(reservation.number_of_people - reservation.members.live().count(), 0),
                    'participants': [{
                        'id': member.pk, 'student_number': index,
                        'binding_status': binding_status(member),
                    } for index, member in enumerate(sorted(reservation.members.live().all(), key=lambda item: item.pk), 1)],
                    'bookings': bookings,
                })
            payment = group.payments.live().order_by('-created_at','-pk').first()
            for reservation in reservations:
                for participant in reservation['participants']:
                    participant['can_invite'] = bool(
                        payment and payment.status == 'paid'
                        and reservation['status'] not in {'cancelled', 'deleted'}
                        and participant['binding_status'] != 'bound'
                    )
            cancellation = max(
                group.cancellation_requests.all(), key=lambda item: (item.created_at, item.pk), default=None,
            )
            class_group_url = paid_class_group_url(group)
            payment_hold_status = None
            if payment is None or payment.status == 'unpaid':
                active_reservations = group.reservations.live().exclude(status__in=['deleted', 'cancelled'])
                if not active_reservations.exists() and group.reservations.live().filter(status='cancelled').exists():
                    payment_hold_status = 'all_cancelled'
                elif active_reservations.filter(shared_course_class__status='collecting').exists():
                    payment_hold_status = 'collecting_class'
                elif group.reservations.live().filter(status='pending_coach_confirmation').exists():
                    payment_hold_status = 'pending_coach_approval'
                elif group.reservations.live().filter(status='auto_assignment_failed').exists():
                    payment_hold_status = 'scheduling_failed'
                elif group_awaiting_support_confirmation(group):
                    payment_hold_status = SUPPORT_CONFIRMATION_CODE
                elif payment and group.payments.live().exclude(pk=payment.pk).filter(status__in=['paid','pending','refunded']).exists():
                    payment_hold_status = 'payment_records_review'
                elif payment and payment.expires_at and payment.expires_at <= timezone.now():
                    # Display the elapsed deadline immediately, even before the
                    # expiry job atomically releases the reserved lessons.
                    payment_hold_status = 'expired'
            from .currency import settlement_summary, received_settlement_summary, public_cancellation_settlement
            orders.append({
                'id': group.id,
                'line_group_url': class_group_url,
                'line_group_qr_url': paid_group_qr_url(group),
                'order_number': group.order_number,
                'name': group.name or group.order_number,
                'campus': group.campus.name if group.campus else '',
                'created_at': group.created_at.isoformat(),
                'payment_status': payment.status if payment else 'unpaid',
                'payment_hold_status': payment_hold_status,
                'settlement': settlement_summary(group),
                'received_settlement': received_settlement_summary(group),
                'cancellation': {
                    'status': cancellation.status,
                    'original_amount': cancellation.original_amount,
                    'refund_amount': None if cancellation.requires_cash_review and cancellation.actual_received_amount is None else cancellation.refund_amount,
                    'requires_cash_review': cancellation.requires_cash_review,
                    'cash_review_pending': cancellation.requires_cash_review and cancellation.actual_received_amount is None,
                    **({'settlement':public_cancellation_settlement(cancellation)} if cancellation.currency_snapshot else {}),
                } if cancellation else None,
                'total_amount': sum(
                    reservation.payment_amount
                    for reservation in group.reservations.live().exclude(status__in=['deleted', 'cancelled'])
                ),
                # Historical display is separate from current payable/refund calculations.
                'historical_amount': sum(
                    reservation.payment_amount
                    for reservation in group.reservations.live().exclude(status='deleted')
                ),
                'reservations': reservations,
            })

        member_details = list(prefetch_member_origins(with_insurance_history(evidence_members().filter(
            Q(user=request.user) | Q(guardian=request.user),
            reservation__group__client=tenant,
        ).select_related(
            'reservation__group', 'reservation__resort', 'reservation__course_type__category',
            'reservation__course_template', 'reservation__preferred_coach', 'user',
        ).order_by(
            '-reservation__group__created_at', 'reservation_id', 'id',
        ))))
        student_counts = {}
        student_numbers = {}
        roster_reservation_ids = {member.reservation_id for member in member_details}
        roster_reservation_ids.update(
            origin.booking.reservation_id for member in member_details for origin in member.live_lesson_origins
        )
        # Number seats across the whole course, not just the current viewer's visible learners.
        for member_id, reservation_id in MemberDetail.all_objects.filter(
            is_deleted=False, is_active=True, lesson_source__isnull=True,
            reservation_id__in=roster_reservation_ids,
        ).order_by('reservation_id', 'id').values_list('id', 'reservation_id'):
            student_counts[reservation_id] = student_counts.get(reservation_id, 0) + 1
            student_numbers[member_id] = student_counts[reservation_id]
        for member in member_details:
            if member.lesson_source_id and member.live_lesson_origins:
                logical_id = member.live_lesson_origins[0].logical_member_id
                student_numbers[member.pk] = student_numbers.get(logical_id)
        from .waiver_signatures import current_signature_strokes
        signature_strokes = current_signature_strokes(member_details)
        experience_enabled = bool(member_details) and experience_assessment_enabled(tenant)
        snowland_insurance = tenant.internal_code == 'snowland'
        charged_members = set(identity_deductions(tenant.pk).filter(
            member_record_id__in=[member.pk for member in member_details],
        ).values_list('member_record_id', flat=True)) if snowland_insurance else set()
        cutoff = insurance_cutoff_date(tenant) if member_details else None
        first_covered_lesson = minor_insurance_first_lesson_date(tenant)
        eligibility_by_member = {
            member.pk: member_insurance_eligibility(member, first_covered_lesson=first_covered_lesson)
            for member in member_details
        }
        current_reservation_ids = {member.pk: sorted({row.booking.reservation_id for row in member.live_lesson_origins})
                                   for member in member_details}
        pre_course_forms = [{
            'id': member.id,
            'insurance_cutoff_error': INSURANCE_CUTOFF_MESSAGE if insurance_intake_closed(member, cutoff) else '',
            'reservation_id': current_reservation_ids[member.pk][0] if len(current_reservation_ids[member.pk]) == 1 else member.reservation_id,
            'course_dates': [str(day) for day in evidence_dates(member)],
            'original_reservation_id': member.reservation_id,
            'lesson_origin_linked': bool(current_reservation_ids[member.pk]),
            'learner_id': member.learner_id,
            'can_link_learner': not current_reservation_ids[member.pk] and member.reservation.status not in {'completed', 'cancelled', 'deleted'},
            'student_number': student_numbers[member.id],
            'order_id': member.reservation.group_id,
            'order_number': member.reservation.group.order_number,
            'resort': member.reservation.resort.display_name if member.reservation.resort else '未指定雪場',
            'member_name': member.display_name,
            'age_range': member.age_range,
            'snowboard_skills': list(member.snowboard_skills or []),
            'ski_skills': list(member.ski_skills or []),
            'insurance_data': {
                key: value for key, value in (member.insurance_data or {}).items()
                if not snowland_insurance or key not in ('id_type', 'id_number', 'id_version')
            },
            **({'insurance_document': {
                'version': identity_version(member.insurance_data or {}),
                'needs_review': not insurance_id_ready(member.insurance_data),
                'masked_number': mask_id_number((member.insurance_data or {}).get('id_number')),
                'id_type': insurance_id_type_for_display(member.insurance_data),
                'locked': identity_changes_locked(member, has_deduction=member.pk in charged_members),
                'has_history': has_protected_insurance(member),
            },
                'insurance_eligibility': eligibility_by_member[member.pk][0],
                'insurance_eligibility_reference_date': eligibility_by_member[member.pk][1],
                'minor_insurance_rollout_enabled': first_covered_lesson is not None,
            } if snowland_insurance else {}),
            'insurance_form_version': form_version(member),
            'insurance_processing_status': (
                'pending_review' if member.insurance_processing_status == 'ineligible' else member.insurance_processing_status
            ),
            'waiver_signature': member.waiver_signature,
            'waiver_signature_strokes': signature_strokes.get(member.pk, []),
            'waiver_document_version': member.waiver_document_version,
            **({
                'experience_assessment': member.pre_course_answers.get('experience', {}),
                'snowland_waiver_rules': tenant.internal_code == 'snowland',
            } if experience_enabled else {}),
            'question_answers': {
                **saved_section_answers(member, waiver_document, 'insurance'),
                **saved_section_answers(member, waiver_document, 'waiver'),
            },
            'media_consent': member.media_consent,
            'insurance_completed': insurance_details_complete(
                member.insurance_data or {}, insurance_exempt=True,
                experience_complete=not experience_enabled or member.pre_course_answers.get('experience', {}).get('finished'),
            ) if insurance_operation_block(eligibility_by_member[member.pk][0]) else bool(
                member.insurance_completed_at
                and insurance_details_complete(member.insurance_data or {}, require_valid_id=snowland_insurance)
                and required_answers_complete(section_questions(waiver_document, 'insurance'),
                                              saved_section_answers(member, waiver_document, 'insurance'))
            ),
            'waiver_completed': bool(
                member.waiver_completed_at
                and not member.waiver_resign_required
                and member.waiver_signature
                and member.waiver_document_version == waiver_document['version']
                and signer_details_complete(member.insurance_data or {})
            ),
            'waiver_resign_required': member.waiver_resign_required,
            'waiver_course_revision': course_waiver_revision(member),
        } for member in member_details]

        participant_courses = {}
        participant_seen = set()
        for member in member_details:
            reservation = member.reservation
            if current_reservation_ids[member.pk] and len(current_reservation_ids[member.pk]) == 1:
                reservation = Reservation.objects.live().get(pk=current_reservation_ids[member.pk][0])
            group = reservation.group
            if group.user_id == request.user.pk or reservation.status == 'deleted':
                continue
            if reservation.pk not in participant_courses:
                payment = group.payments.live().order_by('-created_at', '-pk').first()
                course_bookings = (list(evidence_bookings(member).order_by('date', 'start_time', 'pk'))
                                   if current_reservation_ids[member.pk] else sorted(
                                       reservation.bookings.live().all(), key=lambda item: (item.date, item.start_time, item.pk)))
                participant_courses[reservation.pk] = {
                    'id': reservation.pk,
                    'resort': reservation.resort.display_name if reservation.resort else '雪場安排中',
                    'course_name': reservation.course_template.name if reservation.course_template else (
                        reservation.course_type.name if reservation.course_type else '滑雪課程'
                    ),
                    'coach': member_visible_coach_name(reservation, course_bookings, today),
                    'status': reservation.status,
                    'payment_status': payment.status if payment else 'unpaid',
                    'student_names': [], 'student_count': 0,
                    'line_group_url': '' if reservation.status == 'cancelled' else paid_class_group_url(group),
                    'line_group_qr_url': '' if reservation.status == 'cancelled' else paid_group_qr_url(group),
                    'bookings': [{
                        'id': booking.pk, 'date': str(booking.date),
                        'start_time': str(booking.start_time)[:5], 'end_time': str(booking.end_time)[:5],
                    } for booking in course_bookings],
                }
            participant = participant_courses[reservation.pk]
            if current_reservation_ids[member.pk]:
                known = {row['id'] for row in participant['bookings']}
                participant['bookings'].extend({
                    'id': booking.pk, 'date': str(booking.date),
                    'start_time': str(booking.start_time)[:5], 'end_time': str(booking.end_time)[:5],
                } for booking in evidence_bookings(member) if booking.pk not in known)
                participant['bookings'].sort(key=lambda row: (row['date'], row['start_time'], row['id']))
                # Each pair is one logical place, although it keeps separate forms.
                keys = {(reservation.pk, row.logical_member_id) for row in member.live_lesson_origins
                        if row.booking.reservation_id == reservation.pk}
                if keys - participant_seen:
                    participant['student_names'].append(member.display_name)
                    participant['student_count'] += len(keys - participant_seen)
                    participant_seen.update(keys)
            else:
                participant['student_names'].append(member.display_name)
                participant['student_count'] += 1

        evaluations = CourseEvaluation.objects.filter(
            Q(member__user=request.user) | Q(member__guardian=request.user),
            member__is_active=True,
            booking__reservation__group__client=tenant,
            booking__reservation__status='completed',
        ).select_related(
            'booking__reservation__group', 'booking__reservation__resort', 'member__user', 'member__learner', 'coach',
        ).prefetch_related('media').order_by('-booking__date', '-created_at')
        evaluations = ended_sessions(evaluations, tenant, booking_prefix='booking__')
        skill_reports = learning_reports(evaluations)
        learning_records = []
        for evaluation in evaluations:
            private_draft = has_coach_draft(evaluation.coach_assessment)
            learning_records.append({
                'id': evaluation.id,
                'order_id': evaluation.booking.reservation.group_id,
                'order_number': evaluation.booking.reservation.group.order_number,
                'date': str(evaluation.booking.date),
                'course_name': evaluation.booking.course_name,
                'resort': (
                    evaluation.booking.reservation.resort.display_name
                    if evaluation.booking.reservation.resort else '未指定'
                ),
                'member_name': (evaluation.member.evaluation_display_name or '').strip() or evaluation.member.display_name,
                'learner_id': evaluation.member.learner_id,
                'coach': evaluation.coach.name if evaluation.coach else '教練',
                'self_assessment': evaluation.self_assessment,
                'coach_assessment': {} if private_draft else public_coach_assessment(evaluation.coach_assessment),
                'technical_assessment': [] if private_draft else skill_reports.get(evaluation.pk, []),
                'learning_progress': {} if private_draft else evaluation.learning_progress,
                'trail_names': [] if private_draft else trail_names_as_list(evaluation.trail_names),
                'coach_notes': '' if private_draft else evaluation.coach_notes,
                'completed_at': evaluation.completed_at.isoformat() if evaluation.completed_at else None,
                'media': [{
                    'id': media.id,
                    'type': media.media_type,
                    'url': course_media_url(media),
                    'caption': media.caption,
                } for media in evaluation.media.all()],
            })

        completed_dates = {
            item['date'] for item in learning_records
        }
        visited_resorts = {
            item['resort'] for item in learning_records if item['resort'] != '未指定'
        }
        return Response({
            'member': {
                'email': request.user.email,
                'name': profile.display_name,
            },
            'referral_code': profile.referral_code,
            'points': loyalty.points,
            'reward_balance': loyalty.reward_balance,
            'loyalty_enabled': loyalty_rules['enabled'],
            'level_label': level_label(loyalty, loyalty_rules),
            'previous_points': loyalty.previous_points,
            'level': loyalty.level,
            'alumni_verified': loyalty.alumni_verified,
            'line_linked': bool(profile.line_user_id),
            'waiver_document': {key: value for key, value in waiver_document.items() if key != 'source_url'},
            'insurance_notice': get_current_insurance_notice(tenant),
            'orders': orders,
            'participant_courses': list(participant_courses.values()),
            'pre_course_forms': pre_course_forms,
            'skill_options': {
                'snowboard_skills': list(MemberDetail.SNOWBOARD_CHOICES),
                'ski_skills': list(MemberDetail.SKI_CHOICES),
            },
            'learning_records': learning_records,
            'journey': {
                'completed_course_days': len(completed_dates),
                'resorts': len(visited_resorts),
                'seasons': len({date_value[:4] for date_value in completed_dates}),
            },
        })

    @transaction.atomic
    def post(self, request, client_code=None):
        if not request.user.is_authenticated:
            return Response({'error': '請先登入'}, status=401)
        action = request.data.get('action')
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)

        if action in ('invite_participant', 'revoke_participant_invitation'):
            raw_id = request.data.get('member_id')
            if (isinstance(raw_id, bool) or not isinstance(raw_id, (int, str))
                    or not str(raw_id).isascii() or not str(raw_id).isdecimal() or len(str(raw_id)) > 19):
                return Response({'error': '請選擇要邀請的學員'}, status=400)
            member_id = int(raw_id)
            if member_id < 1 or member_id > 9223372036854775807:
                return Response({'error': '請選擇要邀請的學員'}, status=400)
            try:
                invitation = issue_invitation(tenant, request.user, member_id, revoke=action == 'revoke_participant_invitation')
            except InvitationError as exc:
                return Response({'error': str(exc)}, status=exc.status)
            if not invitation:
                return Response({'message': '邀請已撤銷，舊連結無法使用'})
            return Response({'token': str(invitation.token), 'expires_at': invitation.expires_at.isoformat(),
                             'message': '邀請連結已產生，請只傳給這位學員或他的家長'}, status=201)

        if action == 'prepare_pre_course_forms':
            try:
                reservation_id = int(request.data.get('reservation_id'))
            except (TypeError, ValueError):
                return Response({'error': '請選擇要填寫學員資料的課程'}, status=400)
            reservation = Reservation.objects.live().filter(
                id=reservation_id, group__client=tenant, group__user=request.user,
            ).first()
            if not reservation:
                return Response({'error': '找不到可填寫的訂單'}, status=404)
            from .participants import ensure_reservation_members
            try:
                members = ensure_reservation_members(reservation)
            except ValueError as exc:
                return Response({'error': str(exc)}, status=400)
            return Response({'message': '學員欄位已建立，請逐位填寫資料', 'student_count': len(members)})

        if action == 'update_pre_course_form':
            Client.objects.select_for_update().get(pk=tenant.pk)
            places = evidence_members().filter(
                Q(user=request.user) | Q(guardian=request.user),
                id=request.data.get('member_id'),
                reservation__group__client=tenant,
            )
            group_id = places.values_list('reservation__group_id', flat=True).first()
            if group_id:
                lock_order(group_id)
            # Read again under the locks: the place may have changed while this request waited.
            member = places.filter(reservation__group_id=group_id).first() if group_id else None
            if not member:
                return Response({'error': '找不到可填寫的學員資料'}, status=404)
            current_form_version = form_version(member)
            legacy_after_copy = 'insurance_form_version' not in request.data and current_form_version > 0
            submitted_form_version = request.data.get('insurance_form_version', 0)
            if not legacy_after_copy and (
                type(submitted_form_version) is not int or submitted_form_version != current_form_version
            ):
                return Response({'error': STALE_FORM}, status=409)
            # Reject an unusable selection before the form or a signature is written.
            try:
                apply_to = selected_places(member, request.user, request.data.get('apply_to_member_ids'))
            except ValueError as exc:
                return Response({'error': str(exc)}, status=400)

            age_range = str(request.data.get('age_range') or '')
            valid_age_ranges = {value for value, _ in MemberDetail.AGE_CHOICES}
            if age_range not in valid_age_ranges:
                return Response({'error': '請選擇年齡區間'}, status=400)

            snowboard_skills = request.data.get('snowboard_skills') or []
            ski_skills = request.data.get('ski_skills') or []
            valid_snowboard = {value for value, _ in MemberDetail.SNOWBOARD_CHOICES}
            valid_ski = {value for value, _ in MemberDetail.SKI_CHOICES}
            if not isinstance(snowboard_skills, list) or any(
                not isinstance(skill, str) or skill not in valid_snowboard for skill in snowboard_skills
            ):
                return Response({'error': '單板程度資料不正確'}, status=400)
            if not isinstance(ski_skills, list) or any(
                not isinstance(skill, str) or skill not in valid_ski for skill in ski_skills
            ):
                return Response({'error': '雙板程度資料不正確'}, status=400)

            insurance_data = request.data.get('insurance_data') or {}
            if not isinstance(insurance_data, dict):
                return Response({'error': '學員投保資料格式不正確'}, status=400)
            snowland_insurance = tenant.internal_code == 'snowland'
            cutoff_closed = insurance_intake_closed(member, insurance_cutoff_date(tenant))
            existing_insurance = member.insurance_data or {}
            residency = existing_insurance.get(RESIDENCY_KEY)
            residency_submitted = snowland_insurance and RESIDENCY_KEY in insurance_data
            if residency_submitted:
                residency = insurance_data[RESIDENCY_KEY]
                if residency not in RESIDENCY_CHOICES:
                    return Response({'error': '請選擇有效的保險居民身分'}, status=400)
            if cutoff_closed:
                if changes_insurance_fields(insurance_data, existing_insurance):
                    return Response({'error': INSURANCE_CUTOFF_MESSAGE}, status=400)
                insurance_data = {
                    **insurance_data,
                    **{key: existing_insurance.get(key) for key in INSURANCE_ONLY_FIELDS},
                }
                if snowland_insurance:
                    insurance_data.pop('id_type', None)
                    insurance_data.pop('id_number', None)
            document_fields = {}
            document_changed = False
            if snowland_insurance:
                existing = existing_insurance
                document_fields = stored_identity_fields(existing)
                version = identity_version(existing)
                submitted = request.data.get('insurance_id_version')
                if 'insurance_id_version' in request.data and (type(submitted) is not int or submitted != version):
                    return Response({'error': ID_CONFLICT}, status=409)
                raw_number = insurance_data.get('id_number')
                number = normalize_id_number(raw_number)
                raw_type = insurance_data.get('id_type')
                if ((raw_number is not None and not isinstance(raw_number, str))
                        or raw_type not in (None, '', *ID_TYPES)):
                    return Response({'error': ID_REQUIRED}, status=400)
                stored_type = existing.get('id_type')
                id_type = raw_type or (
                    infer_insurance_id_type(number) if insurance_id_type_missing(stored_type) else stored_type
                )
                if residency == 'non_resident':
                    # Keep the version after removing the document so a stale draft cannot restore it.
                    if (residency_submitted and ('id_number' in document_fields or 'id_type' in document_fields)
                            and not has_protected_insurance(member)):
                        if version and submitted is None:
                            return Response({'error': ID_CONFLICT}, status=409)
                        document_fields = {'id_version': version + 1}
                        document_changed = True
                elif number and (id_type, number) != (
                    insurance_id_type_for_display(existing), normalize_id_number(existing.get('id_number')),
                ):
                    if version and submitted is None:
                        return Response({'error': ID_CONFLICT}, status=409)
                    if not insurance_id_valid(id_type, number):
                        return Response({'error': ID_REQUIRED}, status=400)
                    if identity_changes_locked(member, has_deduction=identity_deductions(tenant.pk).filter(
                        member_record_id=member.pk,
                    ).exists()):
                        return Response({'error': ID_LOCKED}, status=409)
                    document_fields = {'id_type': id_type, 'id_number': number, 'id_version': version + 1}
                    document_changed = True
                else:
                    document_fields.update(inferred_identity_fields_for_save(member, cutoff_closed=cutoff_closed))
            signer_role = str(insurance_data.get('waiver_signer_role') or 'self')
            guardian_name = str(insurance_data.get('guardian_name') or '').strip()[:120]
            guardian_relationship = str(insurance_data.get('guardian_relationship') or '').strip()[:120]
            guardian_id_number = str(insurance_data.get('guardian_id_number') or '').strip()[:120]
            if signer_role not in {'self', 'guardian'}:
                return Response({'error': '請選擇本人或法定代理人簽署'}, status=400)
            has_signer_details = 'waiver_signer_role' in insurance_data
            try:
                age = participant_age(str(insurance_data.get('birth_date') or '').strip())
            except ValueError as exc:
                return Response({'error': str(exc)}, status=400)
            requires_guardian = age is not None and age < GUARDIAN_AGE_LIMIT
            if requires_guardian:
                if request.data.get('waiver_agreed') is True and signer_role != 'guardian':
                    return Response({'error': f'未滿 {GUARDIAN_AGE_LIMIT} 歲須由法定代理人簽署，請填寫代理人資料'}, status=400)
                signer_role = 'guardian'
                has_signer_details = True
            allowed_insurance_fields = (
                'full_name', 'birth_date', 'id_number', 'phone',
                'emergency_contact', 'emergency_phone',
            )
            optional_fields = {
                key: str(insurance_data[key] or '').strip()[:limit]
                for key, limit in {'nickname': 80, 'address': 250, 'email': 254}.items()
                if key in insurance_data
            }
            if optional_fields.get('email'):
                try:
                    validate_email(optional_fields['email'])
                except DjangoValidationError:
                    return Response({'error': '請填寫有效的學員 Email'}, status=400)
            insurance_data = {
                key: str(insurance_data.get(key) or '').strip()[:120]
                for key in allowed_insurance_fields
            }
            insurance_data.update(optional_fields)
            if snowland_insurance:
                insurance_data.pop('id_number')
                insurance_data.update(document_fields)
                if residency in RESIDENCY_CHOICES:
                    insurance_data[RESIDENCY_KEY] = residency
            if has_signer_details:
                insurance_data.update({
                    'waiver_signer_role': signer_role,
                    'guardian_name': guardian_name if signer_role == 'guardian' else '',
                    'guardian_relationship': guardian_relationship if signer_role == 'guardian' else '',
                })
                if guardian_id_number and signer_role == 'guardian':
                    insurance_data['guardian_id_number'] = guardian_id_number
            first_covered_lesson = minor_insurance_first_lesson_date(tenant)
            eligibility, eligibility_date = member_insurance_eligibility(
                member, data=insurance_data, first_covered_lesson=first_covered_lesson,
            )
            exempt = bool(insurance_operation_block(eligibility))
            waiver_agreed = request.data.get('waiver_agreed') is True
            if waiver_agreed:
                revision = course_waiver_revision(member)
                submitted_revision = request.data.get('waiver_course_revision')
                if (revision or member.waiver_resign_required) and (type(submitted_revision) is not int or submitted_revision != revision):
                    return Response({'error': '課程已變更，請重新載入課前資料，再閱讀及簽署聲明書'}, status=409)
            waiver_signature = str(request.data.get('waiver_signature') or '').strip()[:120]
            waiver_document = get_current_waiver(tenant)
            submitted_version = str(request.data.get('waiver_document_version') or '')
            if waiver_agreed and not waiver_document['version']:
                return Response({'error': '此學校尚未公開聲明書'}, status=400)
            if (waiver_agreed or 'question_answers' in request.data) and submitted_version != waiver_document['version']:
                return Response({'error': '聲明書已有更新，請重新閱讀最新版後再簽署'}, status=409)
            questions = waiver_document['questions']
            try:
                existing_answers = {
                    **saved_section_answers(member, waiver_document, 'insurance'),
                    **saved_section_answers(member, waiver_document, 'waiver'),
                }
                submitted_answers = request.data.get('question_answers', existing_answers)
                if exempt and isinstance(submitted_answers, dict):
                    insurance_keys = {field['key'] for field in section_questions(waiver_document, 'insurance')}
                    submitted_answers = {
                        **{key: value for key, value in submitted_answers.items() if key not in insurance_keys},
                        **saved_section_answers(member, waiver_document, 'insurance'),
                    }
                answers = validate_answers(questions, submitted_answers)
            except ValueError as exc:
                return Response({'error': str(exc)}, status=400)
            answers_snapshot = {}
            for section in ('insurance', 'waiver'):
                fields = section_questions(waiver_document, section)
                answers_snapshot[section] = {
                    'questions': fields,
                    'answers': {field['key']: answers[field['key']] for field in fields if field['key'] in answers},
                }
            if cutoff_closed and not exempt:
                previous_answers = saved_section_answers(member, waiver_document, 'insurance')
                if any(value != previous_answers.get(key)
                       for key, value in answers_snapshot['insurance']['answers'].items()):
                    return Response({'error': INSURANCE_CUTOFF_MESSAGE}, status=400)
            if cutoff_closed or exempt:
                answers_snapshot['insurance'] = member.pre_course_answers.get('insurance', answers_snapshot['insurance'])
            if legacy_after_copy:
                # The old page can sign this course without overwriting insurance copied from another one.
                previous_answers = saved_section_answers(member, waiver_document, 'insurance')
                changes = [
                    key for key in SHARED_FIELDS
                    if (existing_insurance.get(key) or '') != (insurance_data.get(key) or '')
                ]
                updated_answers = answers_snapshot['insurance'].get('answers', {})
                would_clear_signature = member.waiver_completed_at and not waiver_agreed
                if (would_clear_signature or any(existing_insurance.get(key) for key in changes)
                        or any(value not in (None, '', []) and updated_answers.get(key) != value
                               for key, value in previous_answers.items())):
                    return Response({'error': STALE_FORM}, status=409)
                # Signer details still belong to this waiver even if insurance has already been submitted.
                if (any(not key.startswith(('waiver_', 'guardian_')) for key in changes)
                        or updated_answers != previous_answers) and insurance_submission_locked(member):
                    return Response({'error': STALE_FORM}, status=409)
            existing_experience = member.pre_course_answers.get('experience')
            if existing_experience is not None:
                answers_snapshot['experience'] = existing_experience
            if 'experience_assessment' in request.data and experience_assessment_enabled(tenant):
                from .pre_course_questions import validate_experience_assessment
                try:
                    experience = validate_experience_assessment(request.data['experience_assessment'])
                    selected_skills = {'snowboard': snowboard_skills, 'ski': ski_skills}
                    if experience['finished'] and any(not selected_skills[board] for board in experience['boards']):
                        raise ValueError('請完成所選板種的程度自評')
                    answers_snapshot['experience'] = experience
                except ValueError as exc:
                    return Response({'error': str(exc)}, status=400)
            uses_handwritten_form = bool(questions) or any(key in request.data for key in (
                'waiver_signature_ink', 'experience_assessment',
            ))
            if waiver_agreed and not uses_handwritten_form and member.waiver_completed_at:
                uses_handwritten_form = member.online_waiver_signatures.filter(signed_at=member.waiver_completed_at).exists()
            guardian_id_missing = (uses_handwritten_form and tenant.internal_code == 'snowland'
                                   and requires_guardian and not guardian_id_number)
            if exempt:
                insurance_complete = insurance_details_complete(
                    insurance_data, insurance_exempt=True,
                    experience_complete=not experience_assessment_enabled(tenant) or answers_snapshot.get('experience', {}).get('finished'),
                )
            else:
                insurance_complete = not cutoff_closed and insurance_details_complete(
                    insurance_data, require_valid_id=snowland_insurance,
                ) and required_answers_complete(answers_snapshot['insurance']['questions'], answers)
            signing_questions = section_questions(waiver_document, 'waiver') if cutoff_closed or exempt else questions
            if waiver_agreed and not required_answers_complete(signing_questions, answers):
                return Response({'error': '請先填寫課前表單中的必填題目'}, status=400)
            media_consent = str(request.data.get('media_consent') or '')
            if waiver_agreed and signer_role == 'guardian' and (not guardian_name or not guardian_relationship):
                return Response({'error': '請填寫法定代理人姓名及與學員的關係'}, status=400)
            if waiver_agreed and not waiver_signature:
                return Response({'error': '請輸入聲明書簽署姓名'}, status=400)
            if waiver_agreed and age is None:
                return Response({'error': '請先填寫出生日期，以確認聲明書簽署身分'}, status=400)
            if waiver_agreed and media_consent not in {'agree', 'decline'}:
                return Response({'error': '請選擇是否同意宣傳影像授權'}, status=400)

            signed_at = timezone.now() if waiver_agreed else None
            kept_existing_signature = False
            if waiver_agreed and uses_handwritten_form:
                from .models import MemberWaiverSignature
                from .waiver_signatures import validate_signature_strokes
                ink = request.data.get('waiver_signature_ink')
                identity_fields = (
                    'full_name', 'birth_date', 'waiver_signer_role', 'guardian_name', 'guardian_relationship', 'guardian_id_number',
                )
                previous_insurance = member.insurance_data or {}
                can_keep_signature = (
                    member.waiver_completed_at and not member.waiver_resign_required
                    and member.waiver_signature == waiver_signature
                    and member.waiver_document_version == submitted_version
                    and member.media_consent == media_consent
                    and (not questions or all(answers_snapshot[key] == member.pre_course_answers.get(key) for key in ('insurance', 'waiver')))
                    and all((previous_insurance.get(key) or '') == (insurance_data.get(key) or '') for key in identity_fields)
                )
                if ink is None and can_keep_signature:
                    signed_at = member.waiver_completed_at
                    kept_existing_signature = True
                else:
                    if tenant.internal_code == 'snowland' and not answers_snapshot.get('experience', {}).get('finished'):
                        return Response({'error': '請先完成程度自評再簽署聲明書，沒有經驗也可以選「沒有」。'}, status=400)
                    if guardian_id_missing:
                        return Response({'error': '請填寫法定代理人身分證統一編號後再簽署'}, status=400)
                    expected_signer = guardian_name if signer_role == 'guardian' else insurance_data['full_name']
                    if not expected_signer or waiver_signature != expected_signer:
                        return Response({'error': '簽署人須與學員或法定代理人姓名相符'}, status=400)
                    try:
                        strokes = validate_signature_strokes(ink)
                    except ValueError as exc:
                        return Response({'error': str(exc)}, status=400)
                    previous = member.online_waiver_signatures.filter(signed_at=member.waiver_completed_at).first() if can_keep_signature else None
                    if previous and previous.strokes == strokes:
                        signed_at = previous.signed_at
                    else:
                        MemberWaiverSignature.objects.create(
                            member=member, signer=request.user, signer_name=waiver_signature,
                            signer_role=signer_role, signed_at=signed_at, document_version=submitted_version,
                            document_snapshot=waiver_document['body'], course_revision=revision,
                            media_consent=media_consent, strokes=strokes,
                            form_snapshot={'title': waiver_document['title'], 'insurance': answers_snapshot['insurance'], 'waiver': answers_snapshot['waiver']},
                        )

            if not exempt and guardian_id_missing and not (kept_existing_signature and member.insurance_completed_at):
                insurance_complete = False
            member.age_range = age_range
            member.snowboard_skills = snowboard_skills
            member.ski_skills = ski_skills
            member.insurance_data = insurance_data
            for key in (PENDING_KEY, FORM_VERSION_KEY):
                if key in (member.pre_course_answers or {}):
                    answers_snapshot[key] = member.pre_course_answers[key]
            if legacy_after_copy:
                answers_snapshot[FORM_VERSION_KEY] = current_form_version + 1
            member.pre_course_answers = preserve_insurance_intake(member, answers_snapshot)
            member.waiver_signature = waiver_signature if waiver_agreed else ''
            member.waiver_document_version = waiver_document['version'] if waiver_agreed else ''
            member.waiver_document_snapshot = waiver_document['body'] if waiver_agreed else ''
            member.media_consent = media_consent if waiver_agreed else ''
            if not exempt:
                member.insurance_completed_at = (member.insurance_completed_at or timezone.now()) if insurance_complete else None
            member.waiver_completed_at = signed_at
            if waiver_agreed:
                member.waiver_resign_required = False
            update_fields = [
                'age_range', 'snowboard_skills', 'ski_skills', 'insurance_data', 'pre_course_answers',
                'waiver_signature', 'insurance_completed_at', 'waiver_completed_at',
                'waiver_document_version', 'waiver_document_snapshot', 'media_consent', 'waiver_resign_required',
            ]
            if document_changed:
                member.pre_course_answers = record_insurance_processing(member, member.pre_course_answers, 'checking')
                if member.insurance_processing_status == 'processing':
                    member.insurance_processing_status = 'checking'
                member.insurance_processing_updated_at = timezone.now()
                member.insurance_processing_updated_by = request.user
                update_fields.extend((
                    'insurance_processing_status', 'insurance_processing_updated_at', 'insurance_processing_updated_by',
                ))
            member.save(update_fields=update_fields)
            insurance_sync = sync_order_insurance(
                member, request.user, apply_to,
                source_complete=insurance_complete and not (
                    first_covered_lesson and eligibility and eligibility['reason'] == 'under_15'
                ),
                guardian_id_required=uses_handwritten_form and snowland_insurance,
                first_covered_lesson=first_covered_lesson,
            )
            return Response({
                'message': '課前資料已儲存',
                'insurance_sync': insurance_sync,
                'insurance_completed': insurance_complete,
                'waiver_completed': waiver_agreed,
                **({'insurance_eligibility': eligibility, 'insurance_eligibility_reference_date': eligibility_date}
                   if snowland_insurance else {}),
            })

        if action == 'submit_satisfaction':
            evaluation = CourseEvaluation.objects.filter(
                Q(member__user=request.user) | Q(member__guardian=request.user),
                member__is_active=True,
                id=request.data.get('evaluation_id'),
                booking__reservation__group__client=tenant,
            ).select_related('booking__reservation').first()
            if not evaluation:
                return Response({'error': '找不到可評價的課程'}, status=404)
            booking = evaluation.booking
            if (
                booking.reservation.status != 'completed'
                or lesson_ends_at(booking, course_timezone(booking.reservation)) > timezone.now()
            ):
                return Response({'error': '課程尚未完成，暫時無法評分'}, status=400)
            raw_rating = request.data.get('rating')
            # JSON booleans/floats and non-ASCII numeric characters are not
            # selections from the five-star control. Never coerce them to a score.
            rating_text = str(raw_rating).strip() if isinstance(raw_rating, (int, str)) and not isinstance(raw_rating, bool) else ''
            if rating_text not in ('1', '2', '3', '4', '5'):
                return Response({'error': '請選擇 1 到 5 分'}, status=400)
            rating = int(rating_text)
            evaluation.self_assessment = {
                **(evaluation.self_assessment or {}),
                'satisfaction_rating': rating,
                'satisfaction_feedback': str(request.data.get('feedback') or '').strip()[:1000],
                'submitted_at': timezone.now().isoformat(),
            }
            evaluation.save(update_fields=['self_assessment', 'updated_at'])
            return Response({'message': '感謝您的課後回饋'})

        group_id = request.data.get('quick_rebook_group_id')
        raw_id = str(group_id or '')
        if (isinstance(group_id, bool) or not raw_id.isascii() or not raw_id.isdecimal()
                or len(raw_id) > 19 or not 0 < int(raw_id) <= 9223372036854775807):
            return Response({'error': '請提供有效的訂單編號'}, status=400)
        try:
            group = ReservationGroup.objects.live().select_related('campus').prefetch_related(
                'reservations__bookings__course_template__course_type', 'reservations__preferred_coach',
                'reservations__resort', 'reservations__course_type__category', 'reservations__course_template',
            ).get(id=group_id, client=tenant, user=request.user)
        except (TenantResolutionError, ReservationGroup.DoesNotExist):
            return Response({'error': '找不到可再次預約的訂單'}, status=404)
        cart = []
        from .rebooking import rebook_source_details
        for reservation in group.reservations.live().exclude(status='deleted'):
            is_shared_class = bool(reservation.course_template and reservation.course_template.shared_class_enabled)
            specified_coach = reservation.preferred_coach if reservation.is_preferred_coach and not is_shared_class else None
            equipment_option = {
                'rentWithoutyourself': 'self_rent',
                'ownWithoutAssistance': 'own_equipment',
                'assistDuringCourse': 'class_time_help',
                'purchaseAssistanceTime': 'extra_time_help',
            }.get(reservation.equipment)
            courses = []
            for booking in reservation.bookings.live().order_by('date', 'start_time', 'id'):
                template = booking.course_template or reservation.course_template
                kind = template.course_type if template else reservation.course_type
                courses.append({
                    'date': str(booking.date), 'courseTypeId': kind.pk if kind else None,
                    'courseTypeName': kind.name if kind else '',
                    'courseTemplateId': template.pk if template else None,
                    'courseTemplateName': template.name if template else '',
                    'sharedClassEnabled': bool(template and template.shared_class_enabled),
                    'durationHours': template.duration_hours if template else 0,
                    'timeSlotId': 0, 'timeSlotStart': str(booking.start_time)[:5],
                    'timeSlotEnd': str(booking.end_time)[:5], 'price': None,
                })
            cart.append({
                'id': f'rebook-{reservation.id}',
                'serviceType': reservation.course_type.category.service_type if reservation.course_type else 'ski',
                'rebookSource': rebook_source_details(reservation, request.user),
                'coach': specified_coach.pk if specified_coach else 'any',
                'coachName': '由學校安排' if is_shared_class else (specified_coach.name if specified_coach else '不指定'),
                'peopleCount': reservation.number_of_people,
                'abilityLevel': reservation.max_ability_level or 'no_exp',
                'abilityLevelName': reservation.get_max_ability_level_display() if reservation.max_ability_level else '無經驗',
                'abilityLevelCounts': reservation.ability_level_counts or {
                    reservation.max_ability_level or 'no_exp': reservation.number_of_people,
                },
                'equipment': reservation.need_equipment,
                'equipmentOption': equipment_option,
                'equipmentAssistanceTimeSlotId': reservation.equipment_assistance_time_slot_id,
                'equipmentAssistanceTimeLabel': reservation.equipment_assistance_time_label,
                'language': reservation.language,
                'resort': reservation.resort.name if reservation.resort else '',
                'resortName': reservation.resort.display_name if reservation.resort else '',
                'campusId': group.campus_id or 0,
                'campusName': group.campus.name if group.campus else '',
                'courseCategory': reservation.course_type.category.name if reservation.course_type else '',
                'courseFee': 0, 'coachFee': 0, 'languageFee': 0, 'equipmentRentalFee': 0,
                'courses': courses,
                'totalPrice': None,
            })
        return Response({'cart': cart, 'message': '已複製上次設定，請先確認新日期與價格'})


class ParticipantInvitationAPI(APIView):
    def tenant(self, request, client_code):
        if not request.user.is_authenticated:
            return None, Response({'error': '請先登入再確認綁定'}, status=401)
        try:
            return resolve_tenant_client(client_code), None
        except TenantResolutionError as exc:
            return None, Response({'error': str(exc)}, status=404)

    def get(self, request, token, client_code=None):
        tenant, error = self.tenant(request, client_code)
        if error is not None:
            return error
        invitation = ParticipantInvitation.objects.select_related(
            'member__reservation__group', 'member__reservation__resort',
        ).filter(token=token, member__is_active=True, member__reservation__group__client=tenant).first()
        if not invitation:
            return Response({'error': '找不到邀請連結，可能已撤銷或重新產生'}, status=404)
        try:
            check_invitation(invitation, request.user)
        except InvitationError as exc:
            return Response({'error': str(exc)}, status=exc.status)
        member = invitation.member
        reservation = member.reservation
        return Response({
            'student_number': reservation.members.live().filter(pk__lte=member.pk).count(),
            'resort': reservation.resort.display_name if reservation.resort else '雪場安排中',
            'dates': [str(value) for value in reservation.bookings.live().order_by('date').values_list('date', flat=True)],
            'accepted': bool(invitation.accepted_at),
            'reservation_id': reservation.pk,
            'expires_at': invitation.expires_at.isoformat(),
        })

    def post(self, request, token, client_code=None):
        tenant, error = self.tenant(request, client_code)
        if error is not None:
            return error
        if request.data.get('confirmed') is not True:
            return Response({'error': '請先確認這是您本人或子女的學員名額'}, status=400)
        role = request.data.get('role')
        if not isinstance(role, str):
            return Response({'error': '請選擇學員本人或家長／監護人'}, status=400)
        try:
            invitation = accept_invitation(tenant, request.user, token, role)
        except InvitationError as exc:
            return Response({'error': str(exc)}, status=exc.status)
        return Response({'message': '綁定完成，您可以填寫自己的課前資料',
                         'reservation_id': invitation.member.reservation_id})


def member_notification_queryset(tenant, user):
    member_groups = evidence_members().filter(
        Q(user=user) | Q(guardian=user), reservation__group__client=tenant,
    ).exclude(reservation__status='deleted').values('reservation__group_id')
    return NotificationDelivery.objects.filter(
        template__client=tenant, status='sent', recipient=str(user.pk),
    ).filter(
        Q(template__channel='in_app') | Q(payload__in_app_mirror_of__isnull=False),
    ).filter(
        Q(group__client=tenant, group__user=user) | Q(group__client=tenant, group_id__in=member_groups)
        | Q(group__isnull=True, template__event='manual', template__manual_key__isnull=False),
    )


def notification_unread_count(queryset):
    return queryset.filter(Q(payload__read_at__isnull=True) | Q(payload__read_at=None)).count()


class MemberNotificationsAPI(APIView):
    def get(self, request, client_code=None):
        if not request.user.is_authenticated:
            return Response({'error': '請先登入'}, status=401)
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        queryset = member_notification_queryset(tenant, request.user)
        pagination = PageNumberPagination()
        pagination.page_size = 20
        rows = pagination.paginate_queryset(queryset.select_related('template', 'group__client').order_by('-sent_at', '-pk'), request, view=self)
        from .notification_recipients import COURSE_RECIPIENT_EVENTS, course_notification_recipients
        from .class_group_qr import group_qr_url
        contexts = {}
        group_urls = {}
        results = []
        for delivery in rows:
            payload = delivery.payload if isinstance(delivery.payload, dict) else {}
            group = delivery.group
            if delivery.template.event == 'manual':
                notice_active=True
                action_path = '/membership/orders' if group else ''
                reminder_reservation = payload.get('insurance_reminder_reservation_id')
                if reminder_reservation and group:
                    visible_course = Reservation.objects.live().filter(pk=reminder_reservation, group=group).exclude(status__in=['cancelled','deleted'])
                    if group.user_id != request.user.pk:
                        visible_course = visible_course.filter(
                            Q(members__user=request.user) | Q(members__guardian=request.user),
                            members__is_deleted=False,
                        )
                    notice_active = visible_course.exists()
                    action_path = f'/membership/pre-course-forms?reservation={reminder_reservation}' if notice_active else ''
                    if not notice_active:
                        links = live_origins().filter(original_reservation_id=reminder_reservation, revision__group=group)
                        if group.user_id != request.user.pk:
                            links = links.filter(Q(original_member__user=request.user) | Q(original_member__guardian=request.user))
                        linked_courses = set(links.values_list('booking__reservation_id', flat=True))
                        if linked_courses:
                            notice_active = True
                            action_path = '/membership/pre-course-forms'
                            if len(linked_courses) == 1:
                                action_path += f'?reservation={next(iter(linked_courses))}'
                if payload.get('amendment_notice'):
                    from .amendment_notifications import amendment_delivery_is_current
                    notice_active=amendment_delivery_is_current(delivery)
                    if group and group.user_id == request.user.pk:
                        action_path = payload.get('in_app_action_path')
                results.append({
                    'id': delivery.pk, 'event': 'manual', 'subject': (payload.get('in_app_subject') or 'SnowLand 通知') if notice_active else '訂單通知（狀態已更新）',
                    'body': (payload.get('in_app_body') or '') if notice_active else '此通知的狀態或訂購人已更新，請以最新訂單資料為準。', 'sent_at': delivery.sent_at.isoformat(),
                    'read_at': payload.get('read_at'), 'legacy': False, 'active': notice_active,
                    'action_path': action_path, 'line_group_url': '',
                })
                continue
            if delivery.template.event in COURSE_RECIPIENT_EVENTS:
                key = (delivery.template_id, delivery.group_id)
                if key not in contexts:
                    contexts[key] = course_notification_recipients(group, delivery.template, channel='in_app')
                active = str(request.user.pk) in contexts[key]
            else:
                active = group.user_id == request.user.pk
            legacy = 'in_app_body' not in payload
            subject = (payload.get('in_app_subject') or 'SnowLand 通知') if active else delivery.template.get_event_display()
            body = (payload.get('in_app_body') or '這是舊通知，當時內容未保存。請查看最新課程資料。') if active else '此提醒已不適用，請以最新課程資料為準。'
            if active and group.pk not in group_urls:
                group_urls[group.pk] = paid_class_group_url(group)
            current_group_url = group_urls.get(group.pk, '') if active else ''
            snapshot_group_url = payload.get('in_app_group_url') or group.line_group_url
            if snapshot_group_url and snapshot_group_url != current_group_url:
                # Keep the receipt/history, but do not expose stale invitation links as usable actions.
                replacement = '（群組連結已更新或停止提供，請查看最新課程）'
                subject = subject.replace(snapshot_group_url, replacement)
                body = body.replace(snapshot_group_url, replacement)
            results.append({
                'id': delivery.pk, 'event': delivery.template.event,
                'subject': subject, 'body': body,
                'sent_at': delivery.sent_at.isoformat() if delivery.sent_at else None,
                'read_at': payload.get('read_at'), 'legacy': legacy, 'active': active,
                'action_path': '/membership/orders' if active else '',
                'line_group_url': current_group_url if delivery.template.event in COURSE_RECIPIENT_EVENTS else '',
                'line_group_qr_url': group_qr_url(group) if (
                    active and delivery.template.event == 'line_group' and group.line_group_qr
                    and payload.get('in_app_group_qr_name') == group.line_group_qr.name
                ) else '',
            })
        return Response({'results': results, 'count': pagination.page.paginator.count,
                         'unread_count': notification_unread_count(queryset),
                         'page': pagination.page.number, 'has_next': pagination.page.has_next(), 'has_previous': pagination.page.has_previous()})


class MemberNotificationReadAPI(APIView):
    @transaction.atomic
    def post(self, request, delivery_id, client_code=None):
        if not request.user.is_authenticated:
            return Response({'error': '請先登入'}, status=401)
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        delivery = NotificationDelivery.objects.select_for_update().filter(pk=delivery_id,
            template__client=tenant, status='sent', recipient=str(request.user.pk)).first()
        queryset = member_notification_queryset(tenant, request.user)
        if not delivery or not queryset.filter(pk=delivery.pk).exists():
            return Response({'error': '找不到您的通知'}, status=404)
        payload = dict(delivery.payload) if isinstance(delivery.payload, dict) else {}
        if not payload.get('read_at'):
            payload['read_at'] = timezone.now().isoformat()
            delivery.payload = payload
            delivery.save(update_fields=['payload'])
        return Response({'message': '已標為已讀', 'read_at': payload['read_at'], 'unread_count': notification_unread_count(queryset)})


class CourseMediaFileAPI(APIView):
    permission_key = 'evaluations'

    def get(self, request, media_id, client_code=None):
        if not request.user.is_authenticated:
            return Response({'error': '請先登入'}, status=401)
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError:
            return Response({'error': '找不到課程附件'}, status=404)
        media = get_object_or_404(CourseMedia.objects.select_related(
            'evaluation__member', 'evaluation__coach',
            'evaluation__booking__reservation__group__client',
            'evaluation__booking__reservation__preferred_coach',
        ), CourseEvaluation.live_filter('evaluation'),
            pk=media_id, evaluation__booking__reservation__group__client=tenant,
        )
        if not media.file:
            return Response({'error': '找不到課程附件'}, status=404)
        evaluation = media.evaluation
        reservation = evaluation.booking.reservation
        member = evaluation.member
        allowed = bool(member and member.is_active and request.user.pk in {member.user_id, member.guardian_id})
        coach = evaluation.coach
        allowed = allowed or bool(
            coach and coach.user_id == request.user.pk and reservation.status == 'completed'
            and reservation.preferred_coach_id == coach.pk
        )
        profile = staff_profile(request.user, tenant)
        if not allowed and (request.user.is_superuser or (profile and profile.is_manager)):
            from API.admin_views import IsTenantManager
            if IsTenantManager().has_permission(request, self):
                allowed = request.can_view_all_campuses and request.selected_campus_id is None
                allowed = allowed or reservation.group.campus_id in request.campus_ids
        if not allowed:
            return Response({'error': '找不到課程附件'}, status=404)
        try:
            return private_file_response(media, request.headers.get('Range'))
        except OSError:
            return Response({'error': '找不到課程附件'}, status=404)


class GuestAmendmentTopupAPI(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'no-referrer'
        return response

    def get(self, request, client_code, group_id, amendment_id):
        from django.shortcuts import get_object_or_404
        from Client.tenant_settings import order_refund_charge_enabled
        from .amendment_workflow import cash_amount, topup_is_payable, valid_topup_token
        from .models import OrderAmendment

        unavailable = Response({'error': '補款連結無效、已到期或差額已停止收款，請聯絡客服'}, status=404)
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError:
            return unavailable
        token = request.headers.get('X-Amendment-Access', '')
        if not order_refund_charge_enabled(tenant) or not valid_topup_token(tenant, group_id, amendment_id, token):
            return unavailable
        with transaction.atomic():
            group = get_object_or_404(
                ReservationGroup.objects.live().select_for_update(),
                pk=group_id, client=tenant, user__isnull=True, is_test=False,
            )
            row = get_object_or_404(OrderAmendment.objects.select_related('revision'), pk=amendment_id, group=group)
            if not topup_is_payable(row):
                return unavailable
            currency, amount = cash_amount(row)
            return Response({'currency': currency, 'amount': amount, 'bank': row.bank_snapshot,
                             **({'is_resort_negotiated': True} if row.is_resort_negotiated else {})})


class MemberAmendmentsAPI(APIView):
    def initial(self,request,*args,**kwargs):
        super().initial(request,*args,**kwargs)
        from django.middleware.csrf import get_token
        from rest_framework.authentication import SessionAuthentication
        if request.method in ('GET','HEAD','OPTIONS'):get_token(request._request)
        else:SessionAuthentication().enforce_csrf(request)

    def _group(self,request,client_code,group_id):
        from django.shortcuts import get_object_or_404
        if not request.user.is_authenticated:return None,Response({'error':'請先登入'},status=401)
        try:tenant=resolve_tenant_client(client_code)
        except TenantResolutionError:return None,Response({'error':'找不到您的訂單'},status=404)
        return get_object_or_404(ReservationGroup.objects.live(),pk=group_id,client=tenant,user=request.user),None

    def get(self,request,client_code,group_id):
        from .amendment_balances import group_balances
        group,error=self._group(request,client_code,group_id)
        if error is not None:return error
        return Response({'items':[] if group.is_test else group_balances(group)})

    def post(self,request,client_code,group_id):
        from .amendment_balances import BalanceActionInput, balance_data, process_balance
        group,error=self._group(request,client_code,group_id)
        if error is not None:return error
        serializer=BalanceActionInput(data=request.data);serializer.is_valid(raise_exception=True)
        row,duplicate,event=process_balance(group,request.user,serializer.validated_data)
        from .amendment_notifications import deliver_amendment_notice
        deliver_amendment_notice(row,event)
        return Response({'data':balance_data(row),'duplicate':duplicate,'message':'資料已回報，待 SnowLand 核對；系統沒有執行轉帳。'})


class MemberCancellationAPI(APIView):
    """A member may request cancellation of their own paid order; staff approves it later."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from django.middleware.csrf import get_token
        from rest_framework.authentication import SessionAuthentication
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            get_token(request._request)
        else:
            SessionAuthentication().enforce_csrf(request)

    def _group(self, request, client_code, group_id):
        if not request.user.is_authenticated:
            return None, Response({'error': '請先登入'}, status=401)
        try:
            tenant = resolve_tenant_client(client_code)
            group = ReservationGroup.objects.live().get(pk=group_id, client=tenant, user=request.user)
        except (TenantResolutionError, ReservationGroup.DoesNotExist):
            return None, Response({'error': '找不到您的訂單'}, status=404)
        payment = group.payments.live().order_by('-created_at').first()
        if not payment or payment.status != 'paid':
            return None, Response({'error': '目前僅已付款訂單可申請退款，其他情況請聯絡客服'}, status=400)
        return group, None

    def get(self, request, client_code, group_id):
        from decimal import Decimal, ROUND_HALF_UP
        from .operations import calculate_refund

        group, error = self._group(request, client_code, group_id)
        if error:
            return error
        existing = group.cancellation_requests.order_by('-created_at').first()
        preview = calculate_refund(group)
        if existing and existing.currency_snapshot and existing.status in {'requested','approved','refunded'}:
            from .currency import public_cancellation_settlement
            preview.update({'settlement':public_cancellation_settlement(existing),'original_amount':existing.original_amount,
                'refund_amount':None if existing.requires_cash_review and existing.actual_received_amount is None else existing.refund_amount,
                'requires_cash_review':existing.requires_cash_review,'refund_percent':existing.refund_percent,
                'handling_fee_percent':existing.handling_fee_percent,'days_before':existing.days_before})
        payment = group.payments.live().order_by('-created_at').first()
        return Response({
            **preview,
            'requires_bank_account': preview['requires_cash_review'] or payment.payment_method not in ('newebpay', 'credit_card', 'apple_pay', 'google_pay'),
            'request_status': existing.status if existing else None,
            'can_request': not preview['course_started'] and (existing is None or existing.status == 'rejected'),
            'handling_fee_amount': None if preview['requires_cash_review'] else int(
                (Decimal(preview['original_amount']) * Decimal(preview['handling_fee_percent']) / 100)
                .quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            ),
        })

    def post(self, request, client_code, group_id):
        from .operations import request_cancellation

        group, error = self._group(request, client_code, group_id)
        if error:
            return error
        reason = request.data.get('reason')
        if reason not in ('schedule', 'health', 'weather', 'duplicate', 'other'):
            return Response({'error': '請選擇取消原因'}, status=400)
        try:
            cancellation = request_cancellation(
                group, reason=reason,
                reason_note=request.data.get('reason_note') or '',
                bank={key: request.data.get(key, '') for key in ('bank_name', 'account_number', 'account_holder','overseas_details')},
                user=request.user,
                expected_user_id=request.user.pk, expected_client_id=group.client_id, require_paid=True,
                currency=request.data.get('currency'),expected_refund_amount=request.data.get('expected_refund_amount'),
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response({**({'settlement':cancellation.currency_snapshot} if cancellation.currency_snapshot else {}),'id': cancellation.id, 'status': cancellation.status,
            'requires_cash_review':cancellation.requires_cash_review,
            'refund_amount':None if cancellation.requires_cash_review else cancellation.refund_amount}, status=201)


class SuperScheduleAPI(APIView):
    """
    POST /api/super-schedule/
    進階排課：將多天課程拆分為單日單元，允許不同教練教不同天

    用於當常規排課失敗時，嘗試更靈活的排課方式
    """

    @collect_scheduling_metrics
    @transaction.atomic
    def post(self, request, client_code=None):
        try:
            request_user = get_request_user_or_none(request)
            if request_user is None:
                return Response({'code':401,'msg':'請先登入會員，再送出訂單'},status=401)
            if request.data.get('accepted_policy') is not True:
                return Response({'code':400,'msg':'請先閱讀並同意取消及更改政策'},status=400)
            if request.data.get('staff_link'):
                raise ValueError('代客訂課連結請依原連結內容下單，不能改用進階拆課')
            contact_info = normalize_contact_info(request)
            contact_info['policy_accepted_at']=timezone.now().isoformat()
            cart_data = request.data.get('cart', [])
            if not isinstance(cart_data,list) or any(not isinstance(item,dict) for item in cart_data):
                raise ValueError('購物車格式錯誤，請重新選擇課程')

            if not cart_data:
                return Response({
                    'code': 400,
                    'msg': '購物車為空'
                }, status=status.HTTP_400_BAD_REQUEST)

            if not contact_info.get('phone'):
                return Response({
                    'code': 400,
                    'msg': '請填寫聯絡電話'
                }, status=status.HTTP_400_BAD_REQUEST)
            if not contact_info.get('messenger_type') or not contact_info.get('messenger_id'):
                return Response({
                    'code': 400,
                    'msg': '請選擇通訊軟體並填寫聯繫 ID'
                }, status=status.HTTP_400_BAD_REQUEST)

            # The accepted fallback removes the specified-coach fee before discount allocation.
            cart_data=[{**item,'coach':'any'} for item in cart_data]
            from .models import Payment
            from snowland.settings import PAYMENT_HOST

            # 解析 tenant client(永不回 None;失敗會 raise TenantResolutionError)
            tenant_client = resolve_tenant_client(client_code)
            if not module_enabled(tenant_client, 'booking'):
                return Response({'error':'此學校目前未開放新增預約'},status=503)
            tenant_client = type(tenant_client).objects.select_for_update().get(pk=tenant_client.pk)
            if not User.objects.select_for_update().filter(pk=request_user.pk, is_active=True).exists():
                return Response({'msg': '會員帳號已停用，請重新登入'}, status=403)
            require_open_booking_resorts((item.get('resort') for item in cart_data), client=tenant_client)
            try:
                contact_info['policy_acceptance'] = accepted_checkout_policies(tenant_client, request.data.get('policy_acceptance'))
            except ValueError as exc:
                return Response({'code': 400, 'msg': str(exc)}, status=400)
            conflicts = checkout_slot_conflicts(tenant_client, cart_data, split_reservations=True)
            if conflicts:
                return Response(slot_conflict_response(conflicts), status=409)
            discount_code = request.data.get('discount_code') or request.data.get('discountCode') or ''
            rebuild_discount_usage(tenant_client)
            discount_summary = calculate_cart_discount_summary(
                cart_data,
                tenant_client,
                user=request_user,
                contact_info=contact_info,
                discount_code=discount_code,
                locale=request.data.get('checkout_locale'),
            )
            if discount_code and discount_summary.get('discount_code_error'):
                return Response({
                    'code': 400,
                    'msg': discount_summary['discount_code_error']
                }, status=status.HTTP_400_BAD_REQUEST)

            # Keep each cart item's campus/contact ownership, just like ordinary booking.
            created_groups=[]
            from .loyalty import start_order_loyalty
            loyalty_revision, loyalty_rules, reward_allocations, _ = quote_reservation_rewards(
                request, tenant_client, request_user, discount_summary,
            )

            created_reservations = []
            reservation_discount_rules = {}
            item_discounts = discount_summary.get('item_discount_amounts') or []
            applied_discount_details = discount_summary.get('applied_discount_details') or []

            # 拆分邏輯：將每個購物車項目的每一天課程都創建為獨立的Reservation
            from .learning_portal import booking_profile_choices
            learner_choices = booking_profile_choices(request, cart_data)
            for item_index, item in enumerate(cart_data):
                courses = item.get('courses') or []
                if not isinstance(courses,list) or not courses or any(not isinstance(course,dict) for course in courses):
                    raise ValueError('請至少選擇一堂有效課程')
                item_discount_amount = item_discounts[item_index] if item_index < len(item_discounts) else 0
                item_applied_discounts = [
                    discount for discount in applied_discount_details
                    if discount.get('allocations', {}).get(item_index, 0) > 0
                ]
                group = CreateReservationAPI()._create_order_group(
                    request_user, item, tenant_client, contact_info, applied_discounts=item_applied_discounts,
                )
                created_groups.append(group)
                reward = reward_allocations[item_index] if reward_allocations else {}
                if reward.get('discount'):
                    item_discount_amount += reward['discount']
                    item_applied_discounts.append({'name': '會員紅利／推薦折抵'})
                course_count = max(len(courses), 1)
                per_course_discount = item_discount_amount // course_count
                discount_remainder = item_discount_amount - (per_course_discount * course_count)
                daily_discounts = [per_course_discount + discount_remainder] + [per_course_discount] * (course_count - 1)
                course_discount = discount_summary['item_course_discounts'][item_index]
                if course_discount and course_count > 1:
                    pricing = discount_summary['item_pricing'][item_index]
                    daily_course_fees = dict(enumerate(pricing['course_fees']))
                    course_allocations = allocate_discount_amount(
                        course_discount, daily_course_fees, daily_course_fees, fill_remainder=True,
                    )
                    daily_remaining = {
                        index: fee - course_allocations.get(index, 0) for index, fee in daily_course_fees.items()
                    }
                    # Advanced scheduling charges equipment assistance on the first day.
                    daily_remaining[0] += pricing['equipment_fee']
                    other_allocations = allocate_discount_amount(
                        item_discount_amount - course_discount, daily_remaining, daily_remaining,
                        fill_remainder=True,
                    )
                    daily_discounts = [
                        course_allocations.get(index, 0) + other_allocations.get(index, 0)
                        for index in daily_course_fees
                    ]

                # 對每一天的課程創建獨立的Reservation
                item_reservations = []
                for course_index, course in enumerate(courses):
                    # 創建單日Reservation（強制不指定教練）
                    reservation = self._create_single_day_reservation(
                        group=group,
                        item=item,
                        course=course,
                        force_no_coach=True,  # 進階排課強制不指定教練
                        discount_amount=daily_discounts[course_index],
                        applied_discounts=item_applied_discounts,
                        charge_equipment_fee=(course_index == 0),
                        learner_choices=learner_choices[item_index],
                    )
                    created_reservations.append(reservation)
                    reservation_discount_rules[reservation.pk] = {
                        discount['id'] for discount in item_applied_discounts if 'id' in discount
                    }
                    item_reservations.append(reservation)
                if reward.get('discount') and (
                    sum(row.discount_amount for row in item_reservations) < item_discount_amount
                    or sum(row.payment_amount for row in item_reservations) <= 0
                ):
                    raise ValueError('拆課後部分課程無法套用全部紅利，請減少本次折抵')
                start_order_loyalty(group, loyalty_revision, loyalty_rules, **reward)

            from .currency import initialize_order_currency
            for created_group in created_groups:
                initialize_order_currency(created_group, request.data.get('currency', 'TWD'), expected_rate=request.data.get('currency_rate'))

            # 檢查哪些預約需要排課
            reservations_need_scheduling = []
            for resv in created_reservations:
                if resv.resort and resv.resort.auto_scheduling_enabled:
                    reservations_need_scheduling.append(resv)

            # 調用排課系統
            if reservations_need_scheduling:
                from .scheduler import assign_coachs, public_scheduling_conflict_details

                success, report = measure_scheduling(
                    tenant_client.pk, SchedulingSource.CHECKOUT, assign_coachs,
                    reservations_to_assign=reservations_need_scheduling, fallback=False,
                )

                if not success:
                    # 即使進階排課也失敗，刪除已創建的預約記錄
                    error_detail = report.get('error', '進階排課失敗')
                    conflict_info = public_scheduling_conflict_details(report)

                    # 刪除已創建的 ReservationGroup（會級聯刪除所有 Reservation 和 Booking）
                    transaction.set_rollback(True)

                    # 返回排課失敗信息和建議，但不保留任何資料庫記錄
                    return Response({
                        'code': 400,
                        'msg': '進階排課失敗，訂單已取消',
                        'scheduling_failed': True,
                        'conflict_details': conflict_info,
                        'requires_payment': False
                    }, status=status.HTTP_400_BAD_REQUEST)

            from .operations import record_order_revision,resolve_payment_account,payment_expiration_for,schedule_group_notifications
            for created_group in created_groups:record_order_revision(created_group,user=request_user,change_type='create',reason='客戶進階拆課訂單')
            group_ids=[created_group.pk for created_group in created_groups]
            # 創建付款記錄
            record_checkout_discount_usage(tenant_client, reservation_discount_rules)
            if has_pending_coach_confirmation(created_reservations):
                return Response({
                    'code': 200,
                    'msg': PENDING_COACH_CONFIRMATION_MESSAGE,
                    'reservation_group_id': group.id,
                    'reservation_group_ids': group_ids,
                    'scheduling_failed': False,
                    'pending_coach_confirmation': True,
                    'requires_payment': False,
                }, status=status.HTTP_200_OK)

            payment_urls=[]
            for created_group in created_groups:
                Payment.objects.create(
                    reservation_group=created_group,user=request_user,status='unpaid',payment_method='TT',
                    payment_account=resolve_payment_account(created_group),expires_at=payment_expiration_for(created_group),
                    DataJSON={'contact':created_group.booking_contact},
                )
                schedule_group_notifications(created_group,'order_created')
                payment_urls.append({'reservation_group_id':created_group.pk,'payment_url':payment_url_for_group(PAYMENT_HOST,created_group)})
            result={
                'code':200,'msg':f'進階排課成功！已將課程拆分為 {len(created_reservations)} 個獨立預約，由不同教練授課',
                'reservation_group_id':group_ids[0],'reservation_group_ids':group_ids,
                'scheduling_failed':False,'requires_payment':True,'payment_urls':payment_urls,
            }
            if len(payment_urls)==1:result['payment_url']=payment_urls[0]['payment_url']
            return Response(result,status=status.HTTP_200_OK)

        except (PriceCalculationError, ValueError, TenantResolutionError) as e:
            transaction.set_rollback(True)
            return Response({
                'code': 400,
                'msg': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            transaction.set_rollback(True)
            return Response({
                'code': 500,
                'msg': f'進階排課失敗: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def _create_single_day_reservation(
        self,
        group,
        item,
        course,
        force_no_coach=False,
        discount_amount=0,
        applied_discounts=None,
        charge_equipment_fee=True,
        learner_choices=None,
    ):
        """為單天課程創建Reservation"""
        from .models import Reservation, Booking

        # 獲取雪場和課程類型
        try:
            resort = Resorts.objects.get(client=group.client,name=item['resort'])
            course_type = CourseType.objects.get(id=course['courseTypeId'],category__client=group.client)
        except (Resorts.DoesNotExist, CourseType.DoesNotExist) as e:
            raise ValueError(f"資料查詢失敗: {str(e)}")

        # 進階排課強制不指定教練
        coach_instance = None
        is_preferred = False

        # 映射裝備選項
        equipment_mapping = {
            'self_rent': 'rentWithoutyourself',
            'own_equipment': 'ownWithoutAssistance',
            'class_time_help': 'assistDuringCourse',
            'extra_time_help': 'purchaseAssistanceTime',
        }
        equipment_value = None
        if item.get('equipmentOption'):
            equipment_value = equipment_mapping.get(item['equipmentOption'])

        # 後端權威算價:單天課 → bookings_count=1。進階排課強制無指定教練,coach_fee 必為 0
        people_count = parse_people_count(item)
        ability_level_counts = normalize_student_level_counts(item, people_count)
        course_template = CourseTemplate.objects.select_related('course_type').prefetch_related(
            'resorts',
            'allowed_coaches',
        ).filter(id=course.get('courseTemplateId'),course_type__category__client=group.client,is_active=True).first()
        if not course_template:
            raise ValueError(f"找不到課程模板: {course.get('courseTemplateId')}")
        if course_template.shared_class_enabled:
            raise ValueError('團體湊班需由同一位教練授課，請使用原訂課流程，不能進階拆課')
        if course_template.course_type_id != course_type.id:
            raise ValueError('課程模板與課程類型不一致，請重新選擇課程')
        if course_template.resorts.exists() and not course_template.resorts.filter(id=resort.id).exists():
            raise ValueError('此課程模板不適用於選擇的雪場')
        selected_session_start = course.get('timeSlotStart')
        if not selected_session_start and course.get('timeSlotId'):
            session = CourseSession.objects.filter(id=course.get('timeSlotId')).first()
            selected_session_start = session.start_time if session else None
        equipment_time_slot = None
        equipment_time_label = ''
        if equipment_value == 'purchaseAssistanceTime' and charge_equipment_fee:
            equipment_time_slot, equipment_time_label = resolve_equipment_assistance_time_slot(
                resort,
                equipment_value,
                item.get('equipmentAssistanceTimeSlotId') or item.get('equipment_assistance_time_slot_id'),
                duration_hours=course_template.duration_hours if course_template else None,
                session_start_time=selected_session_start,
                course_template_id=course.get('courseTemplateId'),
            )
        course_fee = compute_course_price_authoritative(
            template_id=course.get('courseTemplateId'),
            resort_name=item['resort'],
            people_count=people_count,
            course_date=course['date'],
        )

        # 對帳:前端若有送單堂 price,必須一致(這裡只比課程費,因為 course.price 不含附加費)
        client_price = course.get('price')
        if client_price is not None and int(client_price) != course_fee:
            raise ValueError(
                f'價格不一致(顯示={client_price} / 後端={course_fee}),請重新整理頁面'
            )

        language_value = item.get('language', 'zh') or 'zh'
        coach_fee, language_fee, equipment_fee = compute_addon_fees_authoritative(
            resort=resort,
            coach=coach_instance,                    # 進階排課強制 None → coach_fee=0
            course_type=course_type,
            language=language_value,
            equipment_value=equipment_value if charge_equipment_fee else None,
            people_count=people_count,
            bookings_count=1,
        )

        backend_total = course_fee + coach_fee + language_fee + equipment_fee
        applied_discounts = applied_discounts or []
        discount_amount = min(int(discount_amount or 0), backend_total)
        discount_code = ', '.join([discount.get('code', '') for discount in applied_discounts if discount.get('code')])
        discount_name = ', '.join([discount.get('name', '') for discount in applied_discounts if discount.get('name')])

        # 創建預約
        reservation = Reservation.objects.create(
            group=group,
            is_preferred_coach=is_preferred,
            preferred_coach=coach_instance,
            need_equipment=item.get('equipment', False) if charge_equipment_fee else False,
            equipment=equipment_value if charge_equipment_fee else None,
            language=language_value,
            resort=resort,
            course_type=course_type,
            course_template=course_template,
            max_ability_level=max(ability_level_counts, key=ABILITY_LEVEL_KEYS.index),
            ability_level_counts=ability_level_counts,
            status='created',
            number_of_people=people_count,
            course_fee=course_fee,
            language_fee=language_fee,
            coach_fee=coach_fee,
            equipment_rental_fee=equipment_fee,
            discount_amount=discount_amount,
            discount_code=discount_code[:255],
            discount_name=discount_name[:255],
            equipment_assistance_time_slot=equipment_time_slot,
            equipment_assistance_time_label=equipment_time_label,
        )

        # 為這一天創建Booking
        booking_date = datetime.strptime(course['date'], '%Y-%m-%d').date()

        start_time = parse_booking_time(course['timeSlotStart'])
        end_time = parse_booking_time(course['timeSlotEnd'])

        seconds=lambda value:value.hour*3600+value.minute*60+value.second
        duration=seconds(end_time)-seconds(start_time)
        allowed={course_template.duration_hours*3600,*[seconds(session.end_time)-seconds(session.start_time) for session in course_template.sessions.filter(is_active=True)]}
        if duration<=0 or duration not in allowed:
            raise ValueError('課程時長與模板設定不符，追加時數請選擇已設定價格的課程')
        Booking.objects.create(
            reservation=reservation,
            course_template=course_template,
            fee_snapshot={'course': course_fee, 'coach': coach_fee},
            course_type=course.get('courseTypeName', ''),
            course_name=course.get('courseTemplateName', ''),
            date=booking_date,
            start_time=start_time,
            end_time=end_time,
            is_scheduled=False
        )

        from .learning_portal import set_checkout_learners
        from .participants import ensure_reservation_members
        from .rebooking import copy_rebook_learners
        ensure_reservation_members(reservation)
        set_checkout_learners(reservation, learner_choices, group.user)
        copy_rebook_learners(reservation, item.get('rebookSource'), group.user)
        return reservation


class CurrencyOptionsAPI(APIView):
    permission_classes = []

    def get(self, request, client_code=None):
        from decimal import Decimal
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error':str(exc)},status=404)
        from .currency import currency_settings_payload
        from Resorts.models import PaymentAccount
        config = currency_settings_payload(tenant)
        currencies = [{'code':'TWD','rate':'1.00000000'}]
        if config.get('foreign_reference_only'):
            reference_rates = {'JPY': config['jpy_per_twd'], **config.get('foreign_rates', {})}
            reference_currencies = [{'code': code, 'rate': rate} for code, rate in reference_rates.items()
                                    if rate and Decimal(rate) > 0]
            response = Response({'base_currency': 'TWD', 'currencies': currencies,
                                 'reference_currencies': reference_currencies})
            response['Cache-Control'] = 'no-store'
            return response
        complete_accounts = PaymentAccount.objects.filter(client=tenant,is_active=True)
        for field in ('bank_name','bank_branch','account_number','account_holder'):
            complete_accounts = complete_accounts.exclude(**{field:''})
        configured = {**({'JPY': config['jpy_per_twd']} if config['jpy_enabled'] else {}), **config.get('foreign_rates', {})}
        account_codes = set(complete_accounts.values_list('currency', flat=True))
        currencies.extend({'code': code, 'rate': rate} for code,rate in configured.items()
                          if code in account_codes and rate and Decimal(rate)>0)
        response = Response({'base_currency':'TWD','currencies':currencies})
        response['Cache-Control']='no-store'
        return response


class PaymentInfoAPI(APIView):
    """
    GET /api/payment-info/
    獲取付款資訊

    參數：
    - reservation_group: 預約群組 ID

    返回：
    {
        "reservation_group_id": number,
        "total_amount": number,
        "payment_status": "unpaid" | "paid" | "pending" | "expired",
        "order_details": [
            {
                "pk": number,
                "course_fee": number,
                "coach_fee": number,
                "equipment_rental_fee": number,
                "language_fee": number,
                "total_fee": number
            }
        ]
    }
    """
    permission_classes = []  # 公開 API（但建議加上權限檢查）

    def get(self, request, client_code=None):
        from django.middleware.csrf import get_token
        get_token(request._request)
        try:
            reservation_group_id = request.GET.get('reservation_group')

            if not reservation_group_id:
                return Response({
                    'error': '缺少預約群組ID'
                }, status=status.HTTP_400_BAD_REQUEST)

            try:
                tenant = resolve_tenant_client(client_code)
            except TenantResolutionError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_404_NOT_FOUND)

            # 獲取預約群組
            try:
                group = ReservationGroup.objects.live().get(pk=reservation_group_id, client=tenant)
            except (ReservationGroup.DoesNotExist, ValueError, TypeError):
                return Response({
                    'error': '找不到預約群組'
                }, status=status.HTTP_404_NOT_FOUND)

            if not can_access_payment(group, request.user, request.GET.get('access_token', '')):
                return Response({'error': '找不到預約群組'}, status=status.HTTP_404_NOT_FOUND)

            # 獲取付款記錄
            payment = group.payments.live().order_by('-created_at','-pk').first()
            payment_status = payment.status if payment else 'unpaid'

            # 獲取有效的預約（排除已刪除的）
            active_reservations = group.reservations.live().exclude(status='deleted')

            if not active_reservations.exists():
                return Response({
                    'error': '此預約群組沒有有效的預約項目',
                    'payment_status': 'no_active_reservations'
                }, status=status.HTTP_400_BAD_REQUEST)

            # 過濾掉已取消的預約
            reservations_to_pay = active_reservations.exclude(status='cancelled')

            if not reservations_to_pay.exists():
                return Response({
                    'error': '所有預約均已取消',
                    'payment_status': 'all_cancelled'
                }, status=status.HTTP_400_BAD_REQUEST)

            hold_message, hold_status = get_group_payment_hold(group, check_capacity=True)
            if hold_message:
                return payment_hold_response(hold_message, hold_status)

            # 計算訂單詳情和總金額
            order_details = []
            total_amount = 0

            for resv in reservations_to_pay:
                course_label = ' · '.join(part for part in (
                    resv.resort.display_name if resv.resort else '',
                    resv.course_template.name if resv.course_template else resv.get_course_type_display(),
                ) if part)
                detail = {
                    'pk': resv.pk,
                    'course_label': course_label or f'課程 #{resv.pk}',
                    'course_fee': resv.course_fee,
                    'coach_fee': resv.coach_fee,
                    'equipment_rental_fee': resv.equipment_rental_fee,
                    'equipment_assistance_time_label': resv.get_equipment_assistance_time_display(),
                    'language_fee': resv.language_fee,
                    'discount_amount': resv.discount_amount,
                    'discount_code': resv.discount_code,
                    'discount_name': resv.discount_name,
                    'original_total_fee': resv.total_fee,
                    'total_fee': resv.payment_amount,
                    'payment_amount': resv.payment_amount,
                }
                order_details.append(detail)
                total_amount += resv.payment_amount

            # 取得校區／雪場對應的收款帳戶，找不到時才回退公司舊設定。
            bank_info = {'bank_name': '', 'bank_branch': '', 'bank_account_number': '', 'bank_account_holder': ''}
            from .operations import get_operating_policy, resolve_payment_account
            account = resolve_payment_account(group)
            if account:
                bank_info = {
                    'bank_name': account.bank_name,
                    'bank_branch': account.bank_branch,
                    'bank_account_number': account.account_number,
                    'bank_account_holder': account.account_holder,
                    'overseas_details': account.overseas_details,
                }
            else:
                c = tenant
                if c:
                    bank_info = {
                        'bank_name': c.bank_name,
                        'bank_branch': c.bank_branch,
                        'bank_account_number': c.bank_account_number,
                        'bank_account_holder': c.bank_account_holder,
                    }
            from .currency import order_settlement
            settlement = order_settlement(group, base_amount=total_amount)
            if settlement['currency'] != 'TWD':
                bank_info = settlement['bank_info']
            payment_methods = []
            if not group.newebpay_form_issued and all(bank_info.get(field) for field in ('bank_name', 'bank_branch', 'bank_account_number', 'bank_account_holder')):
                payment_methods.append('bank_transfer')
            if settlement['currency'] == 'TWD' and order_card_allowed(group):
                _, credentials = order_gateway(group)
                if credentials and not (payment and payment.status == 'pending' and payment.payment_method == 'TT'):
                    payment_methods.append('newebpay')

            return Response({
                'reservation_group_id': int(reservation_group_id),
                'total_amount': total_amount,
                'settlement': settlement,
                'payment_status': payment_status,
                'order_details': order_details,
                'bank_info': bank_info,
                'payment_methods': payment_methods,
                'payment_expires_at': payment.expires_at if 'payment' in locals() and payment else None,
            }, status=status.HTTP_200_OK)

        except Exception as e:
            return Response({
                'error': f'獲取付款資訊失敗: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ReservationHistoryAPI(APIView):
    """
    GET /api/reservation-history/
    獲取用戶的預約歷史紀錄

    返回：
    {
        "history": [
            {
                "reservation_group_id": number,
                "created_at": "2025-01-15T10:30:00Z",
                "total_amount": number,
                "payment_status": "paid" | "unpaid" | "pending",
                "reservations": [
                    {
                        "id": number,
                        "resort": string,
                        "course_type": string,
                        "language": string,
                        "status": string,
                        "number_of_people": number,
                        "course_fee": number,
                        "coach_fee": number,
                        "equipment_rental_fee": number,
                        "language_fee": number,
                        "total_fee": number,
                        "bookings": [
                            {
                                "course_name": string,
                                "date": "2025-01-20",
                                "start_time": "09:00",
                                "end_time": "12:00"
                            }
                        ]
                    }
                ]
            }
        ]
    }
    """
    permission_classes = []  # 使用 session 認證，不需要 DRF 的 IsAuthenticated

    def get(self, request, client_code=None):
        try:
            # 檢查用戶是否通過 session 登入
            if not request.user.is_authenticated:
                return Response({
                    'detail': '請先登入',
                    'code': 401
                }, status=status.HTTP_401_UNAUTHORIZED)

            user = request.user

            # 獲取用戶的所有預約組（按創建時間倒序）
            tenant = resolve_tenant_client(client_code)
            reservation_groups = ReservationGroup.objects.live().filter(
                user=user, client=tenant
            ).order_by('-created_at')

            history_data = []

            for group in reservation_groups:
                # 獲取付款狀態
                try:
                    payment = Payment.objects.live().get(reservation_group=group)
                    payment_status = payment.status
                except Payment.DoesNotExist:
                    payment_status = 'unpaid'

                # 獲取該組的所有預約
                reservations = group.reservations.live().all()

                # 計算總金額
                total_amount = sum([
                    resv.payment_amount
                    for resv in reservations
                    if resv.status not in ['deleted', 'cancelled']
                ])

                # 組裝預約詳情
                reservation_details = []
                for resv in reservations:
                    # 獲取該預約的所有課程時段
                    bookings = Booking.objects.live().filter(reservation=resv).order_by('date', 'start_time')

                    booking_details = []
                    for booking in bookings:
                        booking_details.append({
                            'course_name': booking.course_name,
                            'date': booking.date.strftime('%Y-%m-%d'),
                            'start_time': booking.start_time.strftime('%H:%M'),
                            'end_time': booking.end_time.strftime('%H:%M')
                        })

                    # 狀態映射
                    status_map = {
                        'created': 'created',
                        'auto_assigned': 'auto_assigned',
                        'manually_assigned': 'manually_assigned',
                        'pending_coach_confirmation': 'pending_coach_confirmation',
                        'auto_assignment_failed': 'auto_assignment_failed',
                        'cancelled': 'cancelled',
                        'deleted': 'deleted',
                    }

                    reservation_details.append({
                        'id': resv.id,
                        'resort': resv.resort.display_name if resv.resort else '未指定',
                        'course_type': resv.course_type.name if resv.course_type else '未指定',
                        'language': resv.get_language_display() if resv.language else '中文',
                        'status': status_map.get(resv.status, resv.status),
                        'number_of_people': resv.number_of_people,
                        'course_fee': resv.course_fee,
                        'coach_fee': resv.coach_fee,
                        'equipment_rental_fee': resv.equipment_rental_fee,
                        'equipment_assistance_time_label': resv.get_equipment_assistance_time_display(),
                        'language_fee': resv.language_fee,
                        'discount_amount': resv.discount_amount,
                        'discount_code': resv.discount_code,
                        'discount_name': resv.discount_name,
                        'original_total_fee': resv.total_fee,
                        'total_fee': resv.payment_amount,
                        'payment_amount': resv.payment_amount,
                        'bookings': booking_details
                    })

                history_data.append({
                    'reservation_group_id': group.id,
                    'created_at': group.created_at.isoformat(),
                    'total_amount': total_amount,
                    'payment_status': payment_status,
                    'reservations': reservation_details
                })

            return Response({
                'history': history_data
            }, status=status.HTTP_200_OK)

        except Exception as e:
            return Response({
                'error': f'獲取歷史紀錄失敗: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ProcessPaymentAPI(APIView):
    """
    POST /api/process-payment/
    處理付款請求（藍新支付或銀行匯款）

    請求格式：
    {
        "reservation_group_id": number,
        "payment_type": "newebpay" | "bank_transfer",
        "sender_account": string (僅銀行匯款需要，後五碼)
    }

    返回（藍新支付）：
    {
        "payment_type": "newebpay",
        "html": "<form>...</form>"  // 自動提交的 HTML 表單
    }

    返回（銀行匯款）：
    {
        "payment_type": "bank_transfer",
        "message": "匯款資訊已提交"
    }
    """

    @transaction.atomic
    def post(self, request, client_code=None):
        if request.user.is_authenticated:
            from rest_framework.authentication import SessionAuthentication
            SessionAuthentication().enforce_csrf(request)
        try:
            reservation_group_id = request.data.get('reservation_group_id')
            payment_type = request.data.get('payment_type')

            if not reservation_group_id or not payment_type:
                return Response({
                    'error': '缺少必要參數'
                }, status=status.HTTP_400_BAD_REQUEST)

            try:
                tenant = resolve_tenant_client(client_code)
            except TenantResolutionError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_404_NOT_FOUND)

            # Match expiry/admin lock order so a transfer cannot race cancellation.
            type(tenant).objects.select_for_update().get(pk=tenant.pk)
            # 獲取預約群組
            try:
                group = ReservationGroup.objects.live().select_for_update().get(pk=reservation_group_id, client=tenant)
            except (ReservationGroup.DoesNotExist, ValueError, TypeError):
                return Response({
                    'error': '找不到預約群組'
                }, status=status.HTTP_404_NOT_FOUND)

            if not can_access_payment(group, request.user, request.data.get('access_token', '')):
                return Response({'error': '找不到預約群組'}, status=status.HTTP_404_NOT_FOUND)

            hold_message, hold_status = get_group_payment_hold(group, check_capacity=True)
            if hold_message:
                return payment_hold_response(hold_message, hold_status)

            if not group.reservations.live().exclude(status__in=['deleted', 'cancelled']).exists():
                return Response({'error': '此訂單已沒有可付款的課程'}, status=status.HTTP_400_BAD_REQUEST)

            current_payment = group.payments.live().order_by('-created_at', '-pk').first()
            if current_payment and current_payment.status not in {'unpaid','pending'}:
                message = {'paid':'此訂單已付款，請勿重複提交','expired':'付款期限已結束，請聯絡客服','refunded':'此訂單已退款，不能重新回報付款'}.get(current_payment.status,'付款狀態不允許回報，請聯繫客服')
                return Response({'error': message}, status=status.HTTP_400_BAD_REQUEST)

            from .currency import order_settlement
            settlement = order_settlement(group)
            if settlement['currency'] != 'TWD':
                if payment_type != 'bank_transfer':
                    return Response({'error':'外幣訂單僅提供原幣銀行匯款'}, status=400)
                if request.data.get('currency') != settlement['currency'] or type(request.data.get('expected_amount')) is not int or request.data['expected_amount'] != settlement['amount']:
                    return Response({'error':'請重新載入並確認原幣應付金額後回報匯款'}, status=409)

            if payment_type != 'bank_transfer' and not order_card_allowed(group):
                return Response({'error': '台灣地區訂單目前只提供銀行匯款'}, status=status.HTTP_400_BAD_REQUEST)

            if payment_type == 'newebpay':
                merchant, credentials = order_gateway(group)
                if not credentials:
                    return Response({'error': '信用卡付款尚未開放，請改用銀行匯款'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
                if current_payment and current_payment.status == 'pending' and current_payment.payment_method == 'TT':
                    return Response({'error': '已回報匯款，請先由客服核對，不可重複付款'}, status=409)
                return self._process_newebpay(request, group, merchant, credentials)
            elif payment_type == 'bank_transfer':
                if group.newebpay_form_issued:
                    return Response({'error': '本單已開啟刷卡付款，請先聯絡客服核對，避免重複付款'}, status=409)
                from .operations import resolve_payment_account
                account = resolve_payment_account(group)
                bank_fields = (
                    (account.bank_name, account.bank_branch, account.account_number, account.account_holder)
                    if account else
                    (tenant.bank_name, tenant.bank_branch, tenant.bank_account_number, tenant.bank_account_holder)
                )
                if settlement['currency'] != 'TWD':
                    snapshot_bank = settlement['bank_info']
                    bank_fields = tuple(snapshot_bank.get(key) for key in ('bank_name','bank_branch','bank_account_number','bank_account_holder'))
                if not all(bank_fields):
                    return Response({'error': '收款帳戶尚未設定完整，請聯繫客服'}, status=status.HTTP_400_BAD_REQUEST)
                return self._process_bank_transfer(request, group)
            else:
                return Response({
                    'error': '不支援的付款方式'
                }, status=status.HTTP_400_BAD_REQUEST)

        except Exception as e:
            return Response({
                'error': f'處理付款失敗: {str(e)}'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def _process_newebpay(self, request, group, merchant=None, credentials=None):
        """處理藍新支付"""
        # 獲取所有預約
        bookings = Booking.objects.live().filter(reservation__group_id=group.pk)

        # 構建商品名稱
        written_courses = set()
        product_name_parts = ["滑雪預約"]

        for booking in bookings:
            formatted_date = booking.date.strftime("%Y-%m-%d")
            course_key = (formatted_date, booking.course_name)
            if course_key not in written_courses:
                product_name_parts.append(f"{formatted_date} {booking.course_name}")
                written_courses.add(course_key)

        product_name = " / ".join(product_name_parts)

        # 計算總金額
        total_amount = sum([
            resv.payment_amount
            for resv in group.reservations.live().exclude(status__in=['deleted', 'cancelled'])
        ])

        # 準備藍新支付資料
        user = request.user if request.user.is_authenticated else group.user
        user_id = user.id if user else 0

        data = {
            "store": {
                **(credentials if credentials is not None else gateway_settings(group.client) or {}),
            },
            "environment": merchant.environment if merchant else 'production',
            "credit_only": merchant is not None or group.newebpay_override is True,
            "body": {
                "img": False,
                "OrderNo": str(group.pk),
                "price": str(total_amount),  # 正式環境用實際金額
                # "price": '1',  # 測試環境用 1 元
                "product": product_name,
                "NotifyURL": f"{RUN_HOST}/call_back/NewebPay/?user_id={user_id}&client_code={group.client.internal_code}"
                             + (f"&merchant_revision={merchant.pk}" if merchant else ''),
                "Email": user.email if user and hasattr(user, 'email') else ''
            },
        }

        # 生成付款表單 HTML
        html_form = neweb_pay_request(data)
        if not group.newebpay_form_issued:
            group.newebpay_form_issued = True
            group.newebpay_merchant = merchant
            group.save(update_fields=['newebpay_form_issued', 'newebpay_merchant'])

        return Response({
            "payment_type": "newebpay",
            "html": html_form
        }, status=status.HTTP_200_OK)

    @transaction.atomic
    def _process_bank_transfer(self, request, group):
        """處理銀行匯款"""
        sender_account = request.data.get('sender_account')

        if not isinstance(sender_account,str) or len(sender_account) != 5 or any(char not in '0123456789' for char in sender_account):
            return Response({
                'error': '請輸入正確的匯款帳戶後五碼'
            }, status=status.HTTP_400_BAD_REQUEST)

        # 更新付款記錄
        user = request.user if request.user.is_authenticated else group.user

        payment = group.payments.live().select_for_update().order_by('-created_at', '-pk').first()
        if payment and payment.status not in {'unpaid', 'pending'}:
            return Response({'error': '付款狀態已更新，請重新載入訂單後確認'}, status=status.HTTP_400_BAD_REQUEST)
        if payment is None:
            payment = Payment(reservation_group=group)

        payment_data = payment.DataJSON if isinstance(payment.DataJSON, dict) else {}
        if (payment.status != 'pending' or payment.payment_method != 'TT'
                or payment.bank_account != sender_account or 'transfer_report_rejected_at' in payment_data):
            payment.status = 'pending'
            payment.bank_account = sender_account
            payment.user = user
            payment.payment_method = 'TT'
            from .currency import order_settlement
            payment.DataJSON = {
                **payment_data,
                'settlement': order_settlement(group),
            }
            rejection = {
                key: payment.DataJSON.pop(key)
                for key in ('transfer_report_rejected_at', 'transfer_report_rejected_by_id')
                if key in payment.DataJSON
            }
            if rejection:
                payment.DataJSON['transfer_report_rejections'] = [
                    *payment_data.get('transfer_report_rejections', []), rejection,
                ]
            payment.save()

        from .order_management_notices import prepare_management_notice
        prepare_management_notice(group, event='transfer_reported', event_id=payment.pk,
                                  subject='匯款已回報，待對帳', instruction='請到後台訂單管理核對匯款。')

        return Response({
            "payment_type": "bank_transfer",
            "message": "匯款資訊已提交，請等待確認"
        }, status=status.HTTP_200_OK)


# 輔助函數：從舊的 views.py 提取
def get_booked_slots(coach_instance):
    """獲取教練的已預約時段（保留向後相容）"""
    busy = customer_coach_occupancy(coach_instance.client, {coach_instance.pk})
    return [
        {'date': day, 'start_time': start.strftime('%H:%M'), 'end_time': end.strftime('%H:%M')}
        for day, start, end in sorted(set(busy.get(coach_instance.pk, ())))
    ]


class MemberAuthAPI(APIView):
    """Email/password authentication used by the public SnowLand member area."""

    permission_classes = []

    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        action = str(request.data.get('action') or '').strip()
        email = str(request.data.get('email') or '').strip().lower()

        if action == 'register':
            password = str(request.data.get('password') or '')
            name = str(request.data.get('name') or '').strip()
            if 'name' in request.data and (not name or '@' in name or len(name) > 150):
                return Response({'error': '請填寫正確的會員姓名'}, status=400)
            if not email or '@' not in email:
                return Response({'error': '請輸入正確的電子郵件'}, status=400)
            if len(password) < 8:
                return Response({'error': '密碼至少需要 8 個字元'}, status=400)
            if User.objects.filter(email__iexact=email).exists():
                return Response({'error': '此電子郵件已註冊，請直接登入'}, status=400)
            with transaction.atomic():
                user = User.objects.create_user(username=email, email=email, password=password, first_name=name)
                school_member_profile(user, tenant)
            user.backend = 'django.contrib.auth.backends.ModelBackend'
            login(request, user)
            return Response({'member': self._member(user, tenant)}, status=201)

        if action == 'login':
            password = str(request.data.get('password') or '')
            user_record = User.objects.filter(email__iexact=email).first()
            user = authenticate(
                request,
                username=user_record.username if user_record else email,
                password=password,
            )
            if not user:
                return Response({'error': '電子郵件或密碼不正確'}, status=400)
            with transaction.atomic():
                if not User.objects.select_for_update().filter(pk=user.pk, is_active=True).exists():
                    return Response({'error': '電子郵件或密碼不正確'}, status=400)
                member = self._member(user, tenant)
                login(request, user)
            return Response({'member': member})

        if action == 'request_reset':
            user = User.objects.filter(email__iexact=email, is_active=True).first()
            if user:
                uid = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)
                try:
                    send_tenant_email(build_password_reset_message(
                        tenant.name, client_code, uid, token, user.email, client_id=tenant.pk,
                    ), client_id=tenant.pk)
                except Exception as exc:
                    record_email_failure(tenant.pk, 'password_reset', exc)
            return Response({'message': '已收到申請。若此信箱已註冊，請查看信箱中的密碼重設信。'})

        if action == 'reset_password':
            try:
                user = User.objects.get(pk=force_str(urlsafe_base64_decode(request.data.get('uid') or '')))
            except (TypeError, ValueError, OverflowError, User.DoesNotExist):
                user = None
            token = str(request.data.get('token') or '')
            password = str(request.data.get('password') or '')
            if not user or not user.is_active or not default_token_generator.check_token(user, token):
                return Response({'error': '重設連結已失效，請重新申請'}, status=400)
            if len(password) < 8:
                return Response({'error': '密碼至少需要 8 個字元'}, status=400)
            user.set_password(password)
            user.save(update_fields=['password'])
            return Response({'message': '密碼已更新，請使用新密碼登入'})

        return Response({'error': '不支援的會員操作'}, status=400)

    @staticmethod
    def _member(user, tenant):
        return {
            'email': user.email,
            'name': school_member_profile(user, tenant).display_name,
        }


def google_login_error(error_code, message, status, *, code=None):
    return Response({'code': status if code is None else code, 'msg': message, 'error_code': error_code}, status=status)


class GoogleLoginAPI(APIView):
    """
    POST /booking/<client_code>/api/google-login/
    Google 登入 API - 專門給預約系統前台使用

    與 Control 的 google-login API 不同：
    - 不檢查 is_manager 或 is_coach 權限
    - 允許所有 Google 用戶登入預約系統
    - 自動創建 UserProfile（預設無管理權限）

    請求格式：
    {
        "credential": "Google JWT token"
    }

    返回格式：
    {
        "code": 100,
        "msg": "登入成功",
        "data": {
            "email": "user@example.com",
            "name": "User Name",
            "picture": "https://...",
            "jwt": "token"
        }
    }
    """

    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        """檢查當前 session 是否有登入（給前端 useAuth 用）"""
        if not request.user.is_authenticated:
            return Response({'code': 401, 'msg': '未登入'}, status=status.HTTP_401_UNAUTHORIZED)

        # 拿 Google profile 圖片（如果有）
        picture = ''
        try:
            from allauth.socialaccount.models import SocialAccount
            sa = SocialAccount.objects.filter(user=request.user, provider='google').first()
            if sa:
                picture = (sa.extra_data or {}).get('picture', '')
        except Exception:
            pass

        return Response({
            'code': 200,
            'msg': 'OK',
            'user': {
                'email': request.user.email,
                'name': school_member_profile(request.user, tenant).display_name,
                'picture': picture,
            },
        })

    def post(self, request, client_code=None):
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'error': str(exc)}, status=404)
        import json
        from google.auth.exceptions import TransportError
        from django.contrib.auth.models import User
        from Control.models import UserProfile

        credential = None

        # 從 request body 獲取 credential
        if request.body:
            try:
                body = json.loads(request.body)
                if isinstance(body, dict):
                    credential = body.get('credential')
            except json.JSONDecodeError:
                pass

        # 方式 1: 前端發送 Google JWT credential
        if credential:
            if not isinstance(credential, str):
                return google_login_error('credential_rejected', 'Google 登入憑證格式不正確', 400)
            try:
                from snowland.google_auth import verify_google_oauth2_token

                # 驗證 Google JWT token
                configured_google_client_id = google_client_id(tenant)
                if not configured_google_client_id:
                    return google_login_error('configuration', 'Google 登入尚未完成設定', 503)

                try:
                    idinfo = verify_google_oauth2_token(credential, configured_google_client_id, timeout=4)
                except TransportError:
                    return google_login_error('verification_unavailable', 'Google 驗證服務暫時無法使用，請稍後重試', 503)
                except ValueError as error:
                    if 'audience' in str(error).lower():
                        return google_login_error('audience_mismatch', 'Google 登入設定與此學校不符，請聯絡客服', 400)
                    return google_login_error('credential_rejected', 'Google 登入憑證無法驗證，請重新登入', 400)

                # 獲取用戶資訊
                email = idinfo.get('email')
                name = idinfo.get('name')
                picture = idinfo.get('picture')

                if not email:
                    return google_login_error('credential_rejected', 'Google token 中缺少 email', 200, code=400)

                # 獲取或創建 Django User
                user, _ = User.objects.get_or_create(
                    email=email,
                    defaults={
                        'username': email,
                        'first_name': name.split()[0] if name else '',
                        'last_name': name.split()[-1] if name and len(name.split()) > 1 else '',
                    }
                )

                with transaction.atomic():
                    user = User.objects.select_for_update().get(pk=user.pk)
                    if not user.is_active:
                        return google_login_error('account_disabled', '會員帳號已停用', 403)
                    UserProfile.objects.get_or_create(user=user)
                    profile = school_member_profile(user, tenant)
                    user.backend = 'django.contrib.auth.backends.ModelBackend'
                    login(request, user)

                # 強制 save session（避免被 lazy save 跳過）
                request.session.save()
                request.session.modified = True

                # 生成 JWT token
                jwt_token = f'1|{email}'

                return Response({
                    'code': 100,
                    'msg': '登入成功',
                    'data': {
                        'email': email,
                        'name': profile.display_name,
                        'picture': picture,
                        'jwt': jwt_token,
                    },
                    'jwt': jwt_token,
                })

            except User.MultipleObjectsReturned:
                return google_login_error('account_conflict', '此 Google 帳號對應多筆會員資料，請聯絡客服核對', 409)
            except Exception as error:
                location = extract_tb(error.__traceback__, limit=-1)[0]
                logger.error('Google login could not establish a session (%s at %s:%s in %s)',
                             type(error).__name__, Path(location.filename).name, location.lineno, location.name)
                return google_login_error('session_unavailable', '無法建立登入工作階段，請稍後重試', 500)

        # 方式 2: 檢查是否已登入（Django allauth session）
        if request.user.is_authenticated:
            # 確保 UserProfile 存在
            user_profile, created = UserProfile.objects.get_or_create(
                user=request.user,
                defaults={
                    'is_manager': False,
                    'is_coach': False,
                }
            )

            # 獲取用戶資訊
            email = request.user.email
            name = request.user.get_full_name() or request.user.first_name or request.user.email

            # 獲取用戶頭像
            picture = ''
            if request.user.socialaccount_set.exists():
                social_account = request.user.socialaccount_set.first()
                picture = social_account.get_avatar_url()

            # 生成 JWT token
            jwt_token = f'1|{email}'

            return Response({
                'code': 200,
                'msg': '已登入',
                'user': {
                    'email': email,
                    'name': name,
                    'picture': picture,
                    'jwt': jwt_token,
                }
            })

        return Response({'code': 400, 'msg': '請先完成 Google 登入'})


# ==================== 取消失敗訂單（前台改日期時用）====================

class CancelFailedReservationsAPI(APIView):
    """
    POST /api/cancel-failed-reservations/
    body: { "reservation_group_ids": [int, ...] }

    使用者在排課失敗 modal 選「改其他日期」時呼叫，刪除剛才建立但尚未付款的失敗訂單。
    僅允許刪除：1) 屬於當前 user 的；2) 狀態為 auto_assignment_failed 的。
    """
    @transaction.atomic
    def post(self, request, client_code=None):
        if not request.user.is_authenticated:
            return Response({'code': 401, 'msg': '請先登入'}, status=status.HTTP_401_UNAUTHORIZED)

        ids = request.data.get('reservation_group_ids') or []
        if not ids:
            return Response({'code': 400, 'msg': '缺少 reservation_group_ids'}, status=status.HTTP_400_BAD_REQUEST)

        from .models import OrderLoyalty, ReservationGroup
        from .loyalty import release_unpaid_redemption
        from .order_archive import ArchiveError, archive_failed_order
        try:
            tenant = resolve_tenant_client(client_code)
        except TenantResolutionError as exc:
            return Response({'code': 404, 'msg': str(exc)}, status=404)
        Client.objects.select_for_update().get(pk=tenant.pk)
        groups = ReservationGroup.objects.live().select_for_update().filter(pk__in=ids, user=request.user, client=tenant)

        deleted_count = 0
        for g in groups:
            # 安全條件：必須所有 reservation 都是 auto_assignment_failed
            statuses = list(g.reservations.live().values_list('status', flat=True))
            if (statuses and all(s == 'auto_assignment_failed' for s in statuses) and not g.newebpay_form_issued
                    and not g.payments.live().filter(status__in=('paid','pending','refunded')).exists()):
                if OrderLoyalty.objects.filter(group=g).exists():
                    release_unpaid_redemption(g)
                    g.reservations.live().update(status='deleted')
                    g.payments.live().filter(status='unpaid').update(status='expired')
                else:
                    try:
                        archive_failed_order(tenant, request.user, g)
                    except ArchiveError as exc:
                        transaction.set_rollback(True)
                        return Response({'code': 409, 'msg': str(exc)}, status=409)
                deleted_count += 1
        if deleted_count:
            rebuild_discount_usage(tenant)

        return Response({
            'code': 200, 'msg': f'已取消 {deleted_count} 筆訂單',
            'deleted_count': deleted_count,
        })
