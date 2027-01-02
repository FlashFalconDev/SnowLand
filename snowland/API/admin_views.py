from Control.tenant_memberships import staff_profile, writable_staff_profile
"""
後台管理 API
所有後台用 ViewSet 都在這裡
URL 格式：/api/admin/<client_code>/<resource>/
"""
import copy

from rest_framework.viewsets import GenericViewSet, ModelViewSet, ReadOnlyModelViewSet
from rest_framework.mixins import DestroyModelMixin, RetrieveModelMixin, UpdateModelMixin
from rest_framework.permissions import IsAuthenticated, AllowAny, SAFE_METHODS
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, MethodNotAllowed, PermissionDenied, ValidationError, NotFound
from rest_framework.fields import CharField, IntegerField, ListField
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.conf import settings
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, DateField, Exists, F, Max, OuterRef, Prefetch, Q, Subquery, Sum, Value, When
from django.db.models import CharField as ModelCharField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Concat, Lower, Replace
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from django.shortcuts import get_object_or_404
from calendar import monthrange
from contextlib import nullcontext
from datetime import timedelta, datetime, date, time
from collections import Counter, defaultdict
from collections.abc import Mapping
from zoneinfo import ZoneInfo
import json
import logging
import re

from Client.models import Client, SiteContent
from Client.tenant_settings import (
    lesson_completion_first_lesson_date,
    booking_closures_enabled, order_import_enabled,
    coach_course_payroll_summary_enabled,
    evaluation_date_filter_defaults,
    insurance_eligibility_settings,
    manual_payment_posting_date_mode,
    order_refund_charge_enabled,
    order_source_override_enabled,
    staff_booking_link_edit_enabled,
    staff_booking_link_hold_enabled,
    test_order_financial_override_enabled, test_order_marking_enabled,
)
from .payroll_security import PayrollCsrfMixin
from . import referral_fees
from .coach_workload import (
    coach_workload, coach_workload_lessons, photography_booking_filter, resort_daily, workload_lessons, workload_resorts,
)
from .order_scheduling import (
    PaymentReopenConflict, console_schedule_choices, deferred_import_designation, designated_coach_assignment,
    designated_restore_eligible, import_manual_assignments, is_unassigned_designation,
    manual_assignment_failure, photography_reservations, save_reopened_payment,
)
from Coach.course_summary import summarize_course_payroll
from Coach.employment import CoachOutsideEmployment, is_employed_on, outside_employment_message
from Coach.models import Coach, CoachLeaveRequest, CoachPayRule, PayrollLine, PayrollStatement, StaffIncentiveRule
from Resorts.models import Resorts, Campus, PaymentAccount, OperatingPolicy
from Coursekit.models import CourseCategory, CourseType, CourseTemplate, CourseSession, CoursePricing, SeasonSetting, DiscountCode
from booking.insurance_cutoff import (
    INSURANCE_CUTOFF_MESSAGE, insurance_cutoff_date, insurance_intake_closed,
    preserve_insurance_intake, record_insurance_processing, with_insurance_history,
)
from booking.lesson_completion import (
    completion_evidence_mode, is_sealed_assessment, lesson_completion_evidence, required_completion_evidence,
)
from booking.split_history import legacy_completion_slots
from booking.lesson_member_origins import (
    current_origins, evidence_dates, evidence_members, live_origins, members_for_booking, prefetch_member_origins,
)
from booking.models import (
    ReservationGroup, Reservation, Booking, MemberDetail, Payment, SharedCourseClass,
    CancellationRequest, CourseEvaluation, NotificationTemplate, NotificationDelivery,
    StaffBookingLink, BookingClosure, InsuranceExtraDay,
)
from booking.payment_access import PAYMENT_LINK_MAX_AGE, payment_url_for_group
from booking.course_timing import course_timezone, course_timezone_settings, lesson_ends_at
from booking.operations import (
    COURSE_COMPLETION_STATUSES, UNREJECTED_TRANSFER_REPORT, CourseCompletionError, coach_course_reservations,
    completed_resort_block_reason, completed_resort_options, confirm_course_completion, correct_completed_resort, course_completion_block_reason,
    evaluation_draft_block_reason, evaluation_end_block_reason,
    reset_rescheduled_assessment, sync_pending_assessment_coach, transfer_report_rejection_data,
)
from booking.order_dates import effective_date_range, with_effective_ordered_at
from booking.order_recovery import pending_expiry_source, preview_recovery, recovery_base_amount, restore_order
from booking.order_testing import (
    FinancialHistoryTestOrderError, InsuranceLedgerTestOrderError, exclude_test_orders, financial_history_reasons,
    set_order_test_status,
)
from booking.course_documents import INSURANCE_RECHECK_STATUSES
from booking.insurance_extra_days import (
    ExtraDayError, addable_days, extra_days_by_order, locked_order_ids, order_class_dates, record_extra_days, set_extra_day,
)
from booking.insurance_order_sync import PENDING_KEY, bound_learner_id, clear_pending, lock_order
from booking.evaluation_display_names import set_evaluation_display_name
from booking.insurance_identity import (
    ID_CONFLICT, ID_LOCKED, ID_REQUIRED, ID_TYPES, identity_changes_locked, identity_deductions, identity_version,
    inferred_identity_fields_for_save, insurance_id_ready, mask_id_number, masked_correction_reason,
)
from booking.capacity import (
    Slot, active_staff_link_holds, booking_slot, snapshot_slot_coaches, lock_booking_resources,
    reschedule_capacity_conflicts, slot_conflict_response,
)
from booking.staff_link_holds import (
    create_holds, hold_slots_match, plan_holds, private_hold_slots, release_holds, update_hold_expiration,
)
from booking.staff_link_snapshot import public_staff_cart_snapshot
from booking.marketing_source import display_marketing_source
from booking.schedule_publication import visible_assignments
from booking.scheduling_metrics import (
    Source as SchedulingSource, collect_scheduling_metrics, measure_scheduling, scheduling_metrics,
)
from booking.assessment import RUBRIC_LOCATION, school_rubric, validate_rubric
from booking.legal_documents import INSURANCE_NOTICE_LOCATION_KEY, WAIVER_LOCATION_KEY, get_current_insurance_notice
from booking.coach_pre_course_summary import (
    COACH_SUMMARY_LOCATION, MAX_LABEL_LENGTH, configured_summary_fields, default_summary_fields, summary_settings,
)

from .finance_visibility import with_archived_lines
from .insurance_list_timing import (
    InsuranceListTiming, RESPONSE_HEADER as INSURANCE_TIMING_HEADER, ROUTE as INSURANCE_LIST_ROUTE,
)
from .payroll_display import PayrollConsoleStatementSerializer
from .admin_serializers import (
    BookingClosureAdminSerializer,
    SiteContentAdminSerializer,
    CoachAdminSerializer,
    CoachLeaveRequestAdminSerializer,
    ResortAdminSerializer,
    CourseCategoryAdminSerializer,
    CourseTypeAdminSerializer,
    CourseTemplateAdminSerializer,
    CoursePricingAdminSerializer,
    DiscountCodeAdminSerializer,
    SeasonSettingAdminSerializer,
    OrderAdminSerializer,
    CampusManagerOrderSerializer,
    CustomerAdminSerializer,
    BookingScheduleAdminSerializer,
    CampusAdminSerializer,
    PaymentAccountAdminSerializer,
    OperatingPolicyAdminSerializer,
    CancellationRequestAdminSerializer,
    CancellationRequestSummarySerializer,
    CourseEvaluationAdminSerializer,
    CoachCourseEvaluationSerializer,
    NotificationTemplateAdminSerializer,
    NotificationDeliveryAdminSerializer,
    CoachPayRuleAdminSerializer,
    StaffIncentiveRuleAdminSerializer,
    PayrollStatementAdminSerializer,
    OrderRevisionAdminSerializer,
    StaffBookingLinkAdminSerializer,
    InsuranceRecordAdminSerializer,
    insurance_record_access,
    InsuranceRecordDetailAdminSerializer,
    insurance_order_sn,
    InsuranceExtraDayInputSerializer,
    InsuranceProcessingInputSerializer,
    InsuranceIdentityCorrectionInputSerializer,
    reservation_course_category,
)
from .admin_permissions import (
    ADMIN_PERMISSION_DEFINITIONS,
    can_change_insurance_eligibility,
    can_correct_insurance_id,
    get_user_admin_permissions,
    normalize_admin_permissions,
    user_has_admin_permission,
)


# ==================== 權限 ====================

def _resolve_tenant(request, view):
    """
    從 URL kwargs 或 resolver_match 取出 client_code，查 Client 物件並掛到 request.tenant
    （這個 project 沒有 TenantMiddleware，所以要自己處理）
    """
    if getattr(request, 'tenant', None):
        return request.tenant

    # 1. ViewSet：從 view.kwargs 拿
    client_code = None
    if hasattr(view, 'kwargs') and view.kwargs:
        client_code = view.kwargs.get('client_code')

    # 2. FBV：從 request.resolver_match.kwargs 拿
    if not client_code and hasattr(request, 'resolver_match') and request.resolver_match:
        client_code = request.resolver_match.kwargs.get('client_code')

    if not client_code:
        return None

    try:
        from Client.models import Client
        tenant = Client.objects.get(internal_code=client_code, is_active=True)
        request.tenant = tenant
        return tenant
    except Exception:
        return None


HEADQUARTERS_ROLES = {'hq_admin', 'marketing', 'web_editor', 'insurance', 'assistant'}


def _staff_all_campuses(profile):
    explicit = getattr(profile, 'all_campuses', None)
    if explicit is not None:
        return explicit
    return profile.role in HEADQUARTERS_ROLES or (not profile.role and profile.admin_permissions is None)


def _campus_scope_for_user(user, tenant):
    if user.is_superuser:
        return Campus.objects.filter(client=tenant, is_active=True), True
    try:
        profile = staff_profile(user, tenant)
    except Exception:
        return Campus.objects.none(), False
    if profile is None:
        return Campus.objects.none(), False
    if profile.is_manager and profile.manager_client_id != tenant.id:
        return Campus.objects.none(), False
    if profile.is_coach and not profile.is_manager:
        coach = Coach.objects.filter(user=user, client=tenant).first()
        return (coach.campuses.filter(client=tenant, is_active=True) if coach else Campus.objects.none()), False
    # 舊管理員資料尚未設定 role；維持原本可管理全公司的行為，避免升級後全部 403。
    if _staff_all_campuses(profile):
        return Campus.objects.filter(client=tenant, is_active=True), True
    return profile.campuses.filter(client=tenant, is_active=True), False


def _resolve_campus_scope(request, tenant):
    accessible, can_view_all = _campus_scope_for_user(request.user, tenant)
    selected = request.headers.get('X-Campus-ID') or request.query_params.get('campus_id')
    if selected in (None, '', 'all'):
        request.campus_ids = list(accessible.values_list('id', flat=True))
        request.selected_campus_id = None
        request.can_view_all_campuses = can_view_all
        return bool(request.campus_ids) or can_view_all
    try:
        selected_id = int(selected)
    except (TypeError, ValueError):
        return False
    if not accessible.filter(id=selected_id).exists():
        return False
    request.campus_ids = [selected_id]
    request.selected_campus_id = selected_id
    request.can_view_all_campuses = can_view_all
    return True

class IsTenantManager(IsAuthenticated):
    """後台管理 API 權限：必須登入 + 是 manager（或 superuser） + 有 tenant"""
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False

        tenant = _resolve_tenant(request, view)
        if not tenant:
            return False

        # superuser 直接放行
        if request.user.is_superuser:
            return _resolve_campus_scope(request, tenant)

        # 一般 user 必須有 UserProfile.is_manager
        try:
            profile = staff_profile(request.user, getattr(request, 'tenant', None))
            if not profile.is_manager:
                return False
        except Exception:
            return False

        permission_key = getattr(view, 'permission_key', None)
        allowed = getattr(view, 'permission_keys', ())
        if permission_key:
            allowed = (*allowed, permission_key)
        if request.method in SAFE_METHODS and allowed:
            allowed = (*allowed, *getattr(view, 'read_permission_keys', ()))
        if allowed:
            permissions = frozenset(get_user_admin_permissions(request.user, tenant))
            if not permissions.intersection(allowed):
                return False
            request.tenant_admin_permissions = permissions
        request.tenant_staff_profile = profile
        return _resolve_campus_scope(request, tenant)


class IsTenantAnalyticsManager(IsTenantManager):
    """IsTenantManager for an action that needs `analytics` instead of the view's own key."""

    def has_permission(self, request, view):
        proxy = copy.copy(view)
        proxy.permission_key = 'analytics'
        proxy.permission_keys = ()
        proxy.read_permission_keys = ()
        # Same rule as dashboard_stats (_require_admin_permission), incl. module switch.
        return super().has_permission(request, proxy) and user_has_admin_permission(
            request.user, 'analytics', getattr(request, 'tenant', None),
        )


class IsTenantCoach(IsAuthenticated):
    """
    教練視角 API 權限：必須登入 + 是 coach + 有 tenant
    用於 /coach/my-* 等個人視角端點
    """
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False

        tenant = _resolve_tenant(request, view)
        if not tenant:
            return False

        # superuser 也視為可進（方便 demo）
        if request.user.is_superuser:
            return True

        # 必須有 UserProfile.is_coach 並且有對應的 Coach 紀錄
        try:
            profile = staff_profile(request.user, getattr(request, 'tenant', None))
            if not profile.is_coach:
                return False
        except Exception:
            return False

        # 確認此 user 真的有 Coach 紀錄關聯
        if not Coach.objects.filter(user=request.user, client=tenant).exists():
            return False

        return True


# ==================== 標準回應包裝 ====================

def wrap_list(queryset, serializer_class, request, context=None):
    serializer = serializer_class(queryset, many=True, context=context or {'request': request})
    return Response({
        'code': 200, 'msg': 'OK',
        'data': {'list': serializer.data, 'total': len(serializer.data)},
    })


def _permission_forbidden(permission_key):
    return Response({
        'code': 403,
        'msg': '沒有此功能權限',
        'data': {'permission': permission_key},
    }, status=403)


def _require_admin_permission(request, permission_key):
    if user_has_admin_permission(request.user, permission_key, getattr(request, 'tenant', None)):
        return None
    return _permission_forbidden(permission_key)


def _campus_ids(request):
    return getattr(request, 'campus_ids', [])


def _is_headquarters(request):
    if request.user.is_superuser:
        return True
    profile = staff_profile(request.user, request.tenant)
    return bool(getattr(request, 'can_view_all_campuses', False) and profile and profile.role == 'hq_admin')


def _may_adjust_lesson_coach_fee(request):
    from .admin_permissions import can_negotiate_resort_difference
    return _is_headquarters(request) and can_negotiate_resort_difference(request.user, request.tenant)


def _require_headquarters(request):
    if not _is_headquarters(request):
        raise PermissionDenied('只有總部管理員可以變更校區架構')


def _parse_date_query(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _query_date_bounds(request, start_key='start', end_key='end'):
    values = []
    for key in (start_key, end_key):
        raw = request.query_params.get(key)
        parsed = _parse_date_query(raw)
        if raw and parsed is None:
            raise ValidationError({key: '請使用有效日期（YYYY-MM-DD）'})
        values.append(parsed)
    start, end = values
    if start and end and end < start:
        raise ValidationError({end_key: '結束日期不得早於開始日期'})
    return start, end


def _format_calendar_time(value):
    if not value:
        return ''
    return value.strftime('%H:%M:%S') if hasattr(value, 'strftime') else str(value)


def _reservation_user_alias(reservation):
    try:
        user = reservation.group.user
        return (user.first_name or '學員') if user else (reservation.group.name or '學員')
    except Exception:
        return '學員'


def _equipment_assistance_calendar_item(reservation, booking, include_coach=True):
    slot = reservation.equipment_assistance_time_slot
    if not slot or not slot.start_time or not slot.end_time:
        return None

    event_date = booking.date - timedelta(days=1) if slot.day_type == 'previous_day' else booking.date
    relative_label = '課程前一日' if slot.day_type == 'previous_day' else '課程當日'
    time_label = reservation.get_equipment_assistance_time_display() or slot.display_label()

    item = {
        'id': -(booking.id * 100000 + slot.id),
        'reservation_id': reservation.id,
        'group_id': reservation.group_id,
        'order_number': reservation.group.order_number,
        'sn': (
            f'{reservation.group.created_at:%Y%m%d}-{reservation.group_id:04d}'
            if reservation.group.created_at else f'00000000-{reservation.group_id:04d}'
        ),
        'date': str(event_date),
        'start_time': _format_calendar_time(slot.start_time),
        'end_time': _format_calendar_time(slot.end_time),
        'course_name': f'裝備協助（{relative_label}）',
        'course_type': reservation.course_type.name if reservation.course_type else '',
        'ability_level': reservation.max_ability_level or '',
        'language': reservation.language or '',
        'language_label': reservation.get_language_display() if reservation else '',
        'equipment': reservation.equipment or '',
        'equipment_label': reservation.get_equipment_display() if reservation.equipment else '',
        'is_preferred_coach': bool(reservation.is_preferred_coach),
        'user_name': _reservation_user_alias(reservation),
        'resort': reservation.resort.display_name if reservation.resort else '',
        'campus_name': reservation.group.campus.name if reservation.group.campus else '',
        'campus_is_active': reservation.group.campus.is_active if reservation.group.campus else True,
        'number_of_people': reservation.number_of_people if reservation else 0,
        'is_scheduled': booking.is_scheduled,
        'status': 'equipment_assistance',
        'event_type': 'equipment_assistance',
        'equipment_assistance_time_label': time_label,
        'equipment_assistance_day_type': slot.day_type,
        'linked_course_date': str(booking.date),
        'linked_course': {
            'booking_id': booking.pk,
            'course_name': booking.course_name,
            'start_time': _format_calendar_time(booking.start_time),
            'end_time': _format_calendar_time(booking.end_time),
        },
    }
    if include_coach:
        item['coach_name'] = reservation.preferred_coach.name if reservation.preferred_coach else ''
        item['coach_id'] = reservation.preferred_coach_id
    return item


SCHEDULED_RESERVATION_STATUSES = [
    'auto_assigned',
    'manually_assigned',
    'pending_coach_confirmation',
    'completed',
    'form_filled',
]

BOOKING_EDIT_RESET_STATUSES = ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation')

COACH_VISIBLE_PAYMENT_STATUSES = ['pending', 'paid']


def _with_current_schedule_payment(queryset, group_field, *, unpaid_scope=None):
    latest = Payment.objects.live().filter(reservation_group_id=OuterRef(group_field)).order_by('-created_at', '-pk')
    visible = Q(_schedule_payment_status__in=COACH_VISIBLE_PAYMENT_STATUSES)
    if unpaid_scope is not None:
        visible |= Q(_schedule_payment_status='unpaid') & unpaid_scope
    return queryset.alias(_schedule_payment_status=Subquery(latest.values('status')[:1])).filter(visible)


def _equipment_assistance_calendar_items(
    *,
    tenant=None,
    campus_ids=None,
    coach=None,
    start_date=None,
    end_date=None,
    include_coach=True,
    scheduled_only=False,
    completed_orders_only=False,
    require_booking_scheduled=True,
):
    qs = Reservation.objects.live().filter(
        equipment='purchaseAssistanceTime',
        equipment_assistance_time_slot__isnull=False,
        preferred_coach__isnull=False,
    ).exclude(status__in=['deleted', 'cancelled']).select_related(
        'equipment_assistance_time_slot',
        'preferred_coach',
        'resort',
        'course_type',
        'group__user',
        'group__campus',
    ).prefetch_related('bookings')

    if tenant:
        qs = qs.filter(group__client=tenant)
    if campus_ids is not None:
        qs = qs.filter(group__campus_id__in=campus_ids)
    if coach:
        qs = qs.filter(visible_assignments(), preferred_coach=coach)
    if completed_orders_only:
        qs = _with_current_schedule_payment(qs, 'group_id')
    if scheduled_only:
        qs = qs.filter(status__in=SCHEDULED_RESERVATION_STATUSES)
    if start_date:
        qs = qs.filter(bookings__is_deleted=False, bookings__date__gte=start_date)
    if end_date:
        qs = qs.filter(bookings__is_deleted=False, bookings__date__lte=end_date + timedelta(days=1))

    items = []
    for reservation in qs.distinct():
        for booking in reservation.bookings.live().all():
            if scheduled_only and require_booking_scheduled and not booking.is_scheduled:
                continue
            item = _equipment_assistance_calendar_item(reservation, booking, include_coach=include_coach)
            if not item:
                continue
            item_date = _parse_date_query(item['date'])
            if start_date and item_date and item_date < start_date:
                continue
            if end_date and item_date and item_date > end_date:
                continue
            items.append(item)
    return items


def _sort_calendar_items(items):
    return sorted(items, key=lambda item: (
        item.get('date') or '',
        item.get('start_time') or '',
        item.get('course_name') or '',
        str(item.get('id') or ''),
    ))


def _calendar_date_keys(start_date, end_date):
    if not start_date or not end_date or end_date < start_date:
        return []
    days = []
    current = start_date
    while current <= end_date:
        days.append(current)
        current += timedelta(days=1)
    return days


def _calendar_approved_leave_ranges(coach_ids, start_date, end_date):
    if not start_date or not end_date or end_date < start_date:
        return []
    leaves = CoachLeaveRequest.objects.filter(
        coach_id__in=coach_ids, status='approved',
        start_date__lte=end_date, end_date__gte=start_date,
    ).order_by('coach_id', 'start_date', 'pk').values_list('coach_id', 'start_date', 'end_date')
    # Calendar access does not grant access to medical or other private leave reasons.
    return [(coach_id, {
        'start_date': max(leave_start, start_date).isoformat(),
        'end_date': min(leave_end, end_date).isoformat(),
    }) for coach_id, leave_start, leave_end in leaves]


def _calendar_employed_coaches(*, tenant, start_date, end_date, campus_ids):
    coaches = Coach.objects.filter(
        Q(employment_start__isnull=True) | Q(employment_start__lte=end_date),
        Q(employment_end__isnull=True) | Q(employment_end__gte=start_date),
        client=tenant, availability_status__in=['active', 'passive'],
    )
    if campus_ids is not None:
        coaches = coaches.filter(campuses__id__in=campus_ids).distinct()
    return coaches


def _calendar_coach_roster(*, tenant, start_date, end_date, campus_ids=None):
    if not tenant or not start_date or not end_date or end_date < start_date:
        return [], []
    coaches = _calendar_employed_coaches(tenant=tenant, start_date=start_date, end_date=end_date, campus_ids=campus_ids)
    roster = list(coaches.order_by('name', 'pk').values('id', 'name'))
    coach_names = {row['id']: row['name'] for row in roster}
    return roster, [{
        'coach_id': coach_id, 'coach_name': coach_names[coach_id], **dates,
    } for coach_id, dates in _calendar_approved_leave_ranges(coach_names, start_date, end_date)]


def _daily_coach_availability_summary(*, tenant, start_date, end_date, campus_ids=None):
    if not tenant or not start_date or not end_date:
        return []

    coaches = list(
        _calendar_employed_coaches(tenant=tenant, start_date=start_date, end_date=end_date, campus_ids=campus_ids)
        .only('id', 'employment_start', 'employment_end')
    )
    coach_ids = {coach.pk for coach in coaches}

    booked_by_date = defaultdict(set)
    if coach_ids:
        booking_rows = Booking.objects.live().filter(
            reservation__group__client=tenant,
            reservation__preferred_coach_id__in=coach_ids,
            reservation__status__in=SCHEDULED_RESERVATION_STATUSES,
            date__gte=start_date,
            date__lte=end_date,
        )
        booking_rows = _with_current_schedule_payment(booking_rows, 'reservation__group_id')
        if campus_ids is not None:
            booking_rows = booking_rows.filter(reservation__group__campus_id__in=campus_ids)
        booking_rows = booking_rows.values('date', 'reservation__preferred_coach_id').distinct()
        for row in booking_rows:
            coach_id = row.get('reservation__preferred_coach_id')
            if row.get('date') and coach_id:
                booked_by_date[row['date']].add(coach_id)

        equipment_reservations = Reservation.objects.live().filter(
            group__client=tenant,
            equipment='purchaseAssistanceTime',
            equipment_assistance_time_slot__isnull=False,
            preferred_coach_id__in=coach_ids,
            status__in=SCHEDULED_RESERVATION_STATUSES,
        )
        equipment_reservations = _with_current_schedule_payment(equipment_reservations, 'group_id')
        if campus_ids is not None:
            equipment_reservations = equipment_reservations.filter(group__campus_id__in=campus_ids)
        equipment_reservations = equipment_reservations.select_related(
            'equipment_assistance_time_slot',
        ).prefetch_related('bookings')

        for reservation in equipment_reservations.distinct():
            slot = reservation.equipment_assistance_time_slot
            if not slot:
                continue
            for booking in reservation.bookings.live().all():
                event_date = booking.date - timedelta(days=1) if slot.day_type == 'previous_day' else booking.date
                if start_date <= event_date <= end_date:
                    booked_by_date[event_date].add(reservation.preferred_coach_id)

    leave_by_date = defaultdict(set)
    if coach_ids:
        leaves = CoachLeaveRequest.objects.filter(
            coach_id__in=coach_ids,
            status='approved',
            start_date__lte=end_date,
            end_date__gte=start_date,
        )
        for leave in leaves:
            leave_start = max(leave.start_date, start_date)
            leave_end = min(leave.end_date, end_date)
            for day in _calendar_date_keys(leave_start, leave_end):
                leave_by_date[day].add(leave.coach_id)

    summary = []
    for day in _calendar_date_keys(start_date, end_date):
        employed_ids = {coach.pk for coach in coaches if is_employed_on(coach, day)}
        booked_ids = employed_ids & booked_by_date.get(day, set())
        leave_ids = employed_ids & leave_by_date.get(day, set())
        free_ids = employed_ids - booked_ids - leave_ids
        summary.append({
            'date': day.isoformat(),
            'total_coaches': len(employed_ids),
            'booked_coaches': len(booked_ids),
            'leave_coaches': len(leave_ids),
            'free_coaches': len(free_ids),
        })
    return summary


def _coach_visible_window(coach, today=None):
    if _coach_can_view_full_schedule(coach):
        return None, None
    today = today or timezone.localdate(timezone=ZoneInfo('Asia/Taipei'))
    days = 14 if coach.schedule_visibility == 'fourteen_days' else 10
    return None, today + timedelta(days=days)


def _coach_can_view_full_schedule(coach):
    return coach.schedule_visibility == 'full'


def _coach_schedule_visibility_mode(coach):
    return {
        'fourteen_days': 'recent_14_days',
        'full': 'full',
    }.get(coach.schedule_visibility, 'recent_10_days')


def _booking_in_date_range(booking, start_date=None, end_date=None):
    if start_date and booking.date < start_date:
        return False
    if end_date and booking.date > end_date:
        return False
    return True


# ==================== Site Content ====================

class SiteContentAdminViewSet(ModelViewSet):
    serializer_class = SiteContentAdminSerializer
    permission_classes = [IsTenantManager]
    permission_keys = (
        'site_home', 'site_courses', 'site_photography', 'site_guides', 'site_news',
        'site_about', 'site_coaches', 'site_campaigns', 'site_reviews', 'site_media',
        'site_tracking', 'site_structure', 'course_documents', 'checkout_policies',
    )

    @action(detail=False, methods=['get'], url_path='article-image-config')
    def article_image_config(self, request, *args, **kwargs):
        if 'site_guides' not in self._content_permissions():
            raise PermissionDenied('沒有攻略文章的管理權限')
        from .article_image_storage import UPLOAD_DISABLED, article_image_bucket

        enabled = bool(article_image_bucket())
        return Response({'code': 200, 'data': {
            'enabled': enabled,
            'max_bytes': settings.COACH_PHOTO_MAX_BYTES,
            'message': '' if enabled else UPLOAD_DISABLED,
        }})

    @action(detail=False, methods=['post'], url_path='upload-article-image', parser_classes=[MultiPartParser])
    def upload_article_image(self, request, *args, **kwargs):
        if 'site_guides' not in self._content_permissions():
            raise PermissionDenied('沒有攻略文章的管理權限')
        from .article_image_storage import ArticleImageUnavailable, upload_article_image
        from .coach_photo_storage import CoachPhotoError

        try:
            url = upload_article_image(request.FILES.get('image'), tenant_id=request.tenant.pk)
        except CoachPhotoError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        except ArticleImageUnavailable as exc:
            return Response({'code': 503, 'msg': str(exc)}, status=503)
        return Response({'code': 200, 'data': {'url': url}})

    @action(detail=False, methods=['get'], url_path='waiver-current')
    def waiver_current(self, request, *args, **kwargs):
        denied = _require_admin_permission(request, 'course_documents')
        if denied is not None:
            return denied
        from booking.legal_documents import get_current_waiver
        return Response({'code':200,'data':get_current_waiver(request.tenant)})

    @action(detail=False, methods=['get'], url_path='insurance-notice-current')
    def insurance_notice_current(self, request, *args, **kwargs):
        denied = _require_admin_permission(request, 'course_documents')
        if denied is not None:
            return denied
        return Response({'code': 200, 'data': get_current_insurance_notice(request.tenant)})

    @action(detail=False, methods=['get'], url_path='coach-pre-course-summary')
    def coach_pre_course_summary(self, request, *args, **kwargs):
        denied = _require_admin_permission(request, 'course_documents')
        if denied is not None:
            return denied
        setting = summary_settings(request.tenant.pk).order_by('pk').first()
        return Response({'code': 200, 'data': {
            'id': setting.pk if setting else None,
            'location_key': COACH_SUMMARY_LOCATION,
            'label_max_length': MAX_LABEL_LENGTH,
            'available_fields': default_summary_fields(),
            'fields': configured_summary_fields(setting),
        }})

    @action(detail=False, methods=['get'], url_path='join-schema')
    def join_schema(self, request, *args, **kwargs):
        denied = _require_admin_permission(request, 'site_about')
        if denied is not None:
            return denied
        from Client.about_pages import about_schema
        return Response({'code': 200, 'data': about_schema('join-us')})

    @action(detail=False, methods=['get'], url_path='about-schema')
    def about_schema(self, request, *args, **kwargs):
        denied = _require_admin_permission(request, 'site_about')
        if denied is not None:
            return denied
        from Client.about_pages import about_schema
        return Response({'code': 200, 'data': about_schema()})

    @action(detail=False, methods=['get'], url_path='photography-schema')
    def photography_schema(self, request, *args, **kwargs):
        denied = _require_admin_permission(request, 'site_photography')
        if denied is not None:
            return denied
        from Client.photography_pages import photography_schema
        try:
            schema = photography_schema(request.query_params.get('season', ''))
        except ValueError as exc:
            raise ValidationError({'season': str(exc)})
        return Response({'code': 200, 'data': schema})

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in SAFE_METHODS:
            from django.middleware.csrf import get_token
            get_token(request._request)
        else:
            from rest_framework.authentication import SessionAuthentication
            SessionAuthentication().enforce_csrf(request)

    def _review_content_groups(self):
        groups = [
            {'id': 'homepage', 'label': '首頁', 'description': '學生評價', 'locations': [
                {'key': 'homepage.reviews', 'label': '學生評價', 'hint': '首頁的評論卡片', 'type': 'review'}]},
            {'id': 'photography', 'label': '攝影作品', 'description': '公開攝影作品', 'locations': [
                {'key': 'photography.gallery', 'label': '攝影作品', 'hint': '攝影作品集圖片與連結', 'type': 'media'}]},
        ]
        structure = SiteContent.objects.filter(client=self.request.tenant, content_type='setting', location_key='cms.structure').first()
        metadata = structure.metadata if structure and isinstance(structure.metadata, dict) else {}
        configured = metadata.get('groups', [])
        for group in configured if isinstance(configured, list) else []:
            entries = group.get('locations', []) if isinstance(group, dict) else []
            locations = []
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                key, kind = entry.get('key'), entry.get('type')
                if isinstance(key, str) and key and not key.startswith('cms.') and kind in ('review', 'media'):
                    locations.append({field: entry.get(field, '') for field in ('key', 'label', 'hint', 'type')})
            if locations:
                clean = {field: group.get(field, '') for field in ('id', 'label', 'description')}
                clean['locations'] = locations
                groups = [existing for existing in groups if existing['id'] != clean['id']]
                groups.append(clean)
        return groups

    def _custom_locations(self):
        if not hasattr(self, '_location_groups'):
            structure = SiteContent.objects.filter(client=self.request.tenant, location_key='cms.structure',
                                                   content_type='setting').first()
            groups = (structure.metadata or {}).get('groups', []) if structure and isinstance(structure.metadata, dict) else []
            self._location_groups = {}
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict) or not isinstance(group.get('locations'), list):
                    continue
                for item in group['locations']:
                    if isinstance(item, dict) and isinstance(item.get('key'), str) and isinstance(item.get('type'), str):
                        self._location_groups.setdefault((item['type'], item['key']), group.get('id'))
        return self._location_groups

    def _content_permission(self, kind, location):
        exact = {
            'homepage.reviews': 'site_reviews', 'photography.gallery': 'site_media',
            'homepage.offers': 'site_campaigns', 'site.tracking': 'site_tracking',
            'site.footer': 'site_home', 'cms.structure': 'site_structure', 'coach.profiles': 'site_coaches',
            WAIVER_LOCATION_KEY: 'course_documents', INSURANCE_NOTICE_LOCATION_KEY: 'course_documents',
            COACH_SUMMARY_LOCATION: 'course_documents',
            'news.offers': 'site_campaigns',
            'news.social': 'site_campaigns', 'news.instagram': 'site_campaigns',
            'news.facebook': 'site_campaigns',
        }
        required_type = {'homepage.reviews': 'review', 'photography.gallery': 'media', 'cms.structure': 'setting'}
        if location in required_type and kind != required_type[location]:
            return None
        if location in exact:
            return exact[location]
        by_prefix = {
            'homepage': 'site_home', 'course': 'site_courses', 'photography': 'site_photography',
            'guides': 'site_guides', 'news': 'site_news', 'about': 'site_about',
            'offers': 'site_campaigns', 'policy': 'checkout_policies', 'coaches': 'site_coaches',
        }
        group = self._custom_locations().get((kind, location))
        if group is not None and kind in ('review', 'media'):
            return 'site_reviews' if kind == 'review' else 'site_media'
        if location.partition('.')[0] in by_prefix:
            return by_prefix[location.partition('.')[0]]
        if group is not None:
            return by_prefix.get('course' if group == 'courses' else group, 'site_structure') if isinstance(group, str) else 'site_structure'
        return 'site_structure'

    @staticmethod
    def _internal_site_content(location):
        return location.startswith(('internal.', 'booking.form.'))

    def _content_permissions(self):
        if not hasattr(self, '_site_permissions'):
            self._site_permissions = set(get_user_admin_permissions(self.request.user, self.request.tenant))
        return self._site_permissions

    @action(detail=False, methods=['get'], url_path='review-locations')
    def review_locations(self, request, *args, **kwargs):
        allowed = self._content_permissions()
        groups = self._review_content_groups()
        for group in groups:
            group['locations'] = [
                entry for entry in group['locations']
                if self._content_permission(entry['type'], entry['key']) in allowed
            ]
        return Response({'code': 200, 'data': {'groups': [group for group in groups if group['locations']]}})

    @action(detail=False, methods=['get'], url_path='review-coaches')
    def review_coaches(self, request, *args, **kwargs):
        if 'site_reviews' not in self._content_permissions():
            raise PermissionDenied('需要網站評論權限')
        coaches = Coach.objects.filter(client=request.tenant)
        if not request.can_view_all_campuses:
            coaches = coaches.filter(campuses__id__in=_campus_ids(request)).distinct()
        rows = list(coaches.order_by('name', 'pk').values('id', 'name', 'website_enabled'))
        return Response({'code':200,'data':{'list':rows}})

    def _check_requested_location(self, request, instance=None):
        location = request.data.get('location_key', getattr(instance, 'location_key', ''))
        kind = request.data.get('content_type', getattr(instance, 'content_type', ''))
        if isinstance(location, str) and isinstance(kind, str):
            self._require_content_write(kind, location)

    def _check_content_scope(self, serializer):
        instance = serializer.instance
        kind = serializer.validated_data.get('content_type', getattr(instance, 'content_type', ''))
        location = serializer.validated_data.get('location_key', getattr(instance, 'location_key', ''))
        self._require_content_write(kind, location)
        if instance is not None:
            self._require_content_write(instance.content_type, instance.location_key)

    def _require_content_write(self, kind, location):
        permission = self._content_permission(kind, location)
        allowed = self._content_permissions()
        if self._internal_site_content(location) or permission not in allowed:
            if allowed and allowed <= {'site_reviews', 'site_media'}:
                raise ValidationError({'location_key': '此帳號僅可管理已授權的評價與攝影作品位置'})
            raise PermissionDenied('沒有此官網分頁的管理權限')
        if permission in ('checkout_policies', 'site_tracking'):
            _require_headquarters(self.request)

    def perform_create(self, serializer):
        self._check_content_scope(serializer)
        super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_content_scope(serializer)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._require_content_write(instance.content_type, instance.location_key)
        if instance.location_key in (WAIVER_LOCATION_KEY, INSURANCE_NOTICE_LOCATION_KEY):
            with transaction.atomic():
                Client.objects.select_for_update().get(pk=instance.client_id)
                return super().perform_destroy(instance)
        super().perform_destroy(instance)

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return SiteContent.objects.none()

        qs = SiteContent.objects.filter(client=tenant).exclude(location_key=RUBRIC_LOCATION)
        permissions = self._content_permissions()
        locations_by_type = {}
        for kind, location in qs.order_by().values_list('content_type', 'location_key').distinct():
            if not self._internal_site_content(location) and self._content_permission(kind, location) in permissions:
                locations_by_type.setdefault(kind, []).append(location)
        allowed = Q(pk__in=[])
        editor_permissions = set(self.permission_keys) - {'site_reviews', 'site_media'}
        if self.action == 'list' and permissions.intersection(editor_permissions):
            allowed |= Q(location_key='cms.structure', content_type='setting')
        for kind, locations in locations_by_type.items():
            allowed |= Q(content_type=kind, location_key__in=locations)
        qs = qs.filter(allowed)
        content_type = (self.request.query_params.get('content_type') or '').strip()
        location_key = (self.request.query_params.get('location_key') or '').strip()
        status_filter = (self.request.query_params.get('status') or '').strip()
        search = (self.request.query_params.get('search') or '').strip()

        if content_type:
            qs = qs.filter(content_type=content_type)
        if location_key:
            qs = qs.filter(location_key=location_key)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if search:
            qs = qs.filter(
                Q(title__icontains=search) |
                Q(subtitle__icontains=search) |
                Q(summary__icontains=search) |
                Q(body__icontains=search) |
                Q(location_key__icontains=search)
            )

        return qs.order_by('content_type', 'location_key', '-is_pinned', 'display_order', '-created_at')

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['request'] = self.request
        return ctx

    def list(self, request, *args, **kwargs):
        return wrap_list(
            self.filter_queryset(self.get_queryset()),
            self.get_serializer_class(),
            request,
            self.get_serializer_context(),
        )

    def create(self, request, *args, **kwargs):
        self._check_requested_location(request)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response({'code': 200, 'msg': '官網內容已建立', 'data': serializer.data},
                        status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        self._check_requested_location(request, instance)
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response({'code': 200, 'msg': '官網內容已更新', 'data': serializer.data})

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response({'code': 200, 'msg': '官網內容已刪除'})


# ==================== Coach ====================

class CoachAdminViewSet(ModelViewSet):
    serializer_class = CoachAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'coach_directory'

    def _require_exclusive_campus(self, coach):
        if getattr(self.request, 'can_view_all_campuses', False):
            return
        allowed = set(_campus_ids(self.request))
        assigned = set(coach.campuses.values_list('id', flat=True))
        if not assigned or not assigned.issubset(allowed):
            raise PermissionDenied('這位教練也屬於其他校區，請由總部管理員修改')

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return Coach.objects.none()
        qs = Coach.objects.filter(client=tenant)
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(campuses__id__in=_campus_ids(self.request)).distinct()
        return qs.order_by('-id')

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['request'] = self.request
        return ctx

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request,
                         self.get_serializer_context())

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response({'code': 200, 'msg': '教練建立成功', 'data': serializer.data},
                        status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='employment-end-preview')
    def employment_end_preview(self, request, *args, **kwargs):
        coach = self.get_object()
        self._require_exclusive_campus(coach)
        try:
            employment_end = serializers.DateField().run_validation(request.data.get('employment_end'))
        except ValidationError as exc:
            raise ValidationError({'employment_end': exc.detail}) from exc

        now = timezone.localtime()
        bookings = Booking.objects.live().filter(
            Q(date__gt=now.date()) | Q(date=now.date(), start_time__gt=now.time()),
            Q(is_scheduled=True) | Q(reservation__status__in=SCHEDULED_RESERVATION_STATUSES)
            | Q(reservation__is_preferred_coach=True),
            reservation__group__client=request.tenant, reservation__preferred_coach=coach,
            date__gt=employment_end,
        ).exclude(
            reservation__status__in=['cancelled', 'deleted', 'completed'],
        ).exclude(reservation__shared_course_class__status='cancelled')
        campus_limited = not request.can_view_all_campuses
        if campus_limited:
            bookings = bookings.filter(reservation__group__campus_id__in=_campus_ids(request))

        scheduled = {}
        pending_designated = {}
        for row in bookings.order_by('date', 'start_time', 'pk').values(
            'id', 'date', 'start_time', 'end_time', 'course_name', 'is_scheduled', 'reservation__is_preferred_coach',
            'reservation__course_template__name', 'reservation__resort__display_name',
            'reservation__group__order_number', 'reservation__shared_course_class_id',
        ):
            class_id = row['reservation__shared_course_class_id']
            key = ('class', class_id, row['date'], row['start_time'], row['end_time']) if class_id else ('booking', row['id'])
            lessons = pending_designated if row['reservation__is_preferred_coach'] and not row['is_scheduled'] else scheduled
            if key not in lessons:
                lessons[key] = {
                    'date': row['date'].isoformat(),
                    'start_time': row['start_time'].isoformat(timespec='minutes'),
                    'end_time': row['end_time'].isoformat(timespec='minutes'),
                    'course_name': row['course_name'] or row['reservation__course_template__name'] or '課程',
                    'resort_name': row['reservation__resort__display_name'] or '',
                    'order_numbers': [],
                }
            order_number = row['reservation__group__order_number']
            if order_number and order_number not in lessons[key]['order_numbers']:
                lessons[key]['order_numbers'].append(order_number)
        return Response({'code': 200, 'data': {
            'lesson_count': len(scheduled), 'lessons': list(scheduled.values()),
            'pending_designated_count': len(pending_designated), 'pending_designated_lessons': list(pending_designated.values()),
            'campus_limited': campus_limited,
        }})

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        instance = self.get_object()
        self._require_exclusive_campus(instance)
        instance = Coach.objects.select_for_update().get(pk=instance.pk, client=request.tenant)
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response({'code': 200, 'msg': '教練資料已更新', 'data': serializer.data})

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        self._require_exclusive_campus(instance)
        if (Reservation.objects.live().filter(preferred_coach=instance).exists()
                or instance.payroll_statements.exists()
                or CoachLeaveRequest.objects.filter(coach=instance).exists()):
            raise ValidationError('教練已有課程、請假或薪資紀錄，請改設為「不可接課」保留歷史資料')
        self.perform_destroy(instance)
        return Response({'code': 200, 'msg': '教練已刪除'})


# ==================== Coach Leave Request ====================

class CoachLeaveAdminViewSet(PayrollCsrfMixin, UpdateModelMixin, ReadOnlyModelViewSet):
    serializer_class = CoachLeaveRequestAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'coach_leaves'

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return CoachLeaveRequest.objects.none()
        qs = CoachLeaveRequest.objects.filter(coach__client=tenant).select_related(
            'coach', 'reviewed_by',
        ).prefetch_related('coach__campuses')
        if not (self.request.can_view_all_campuses and self.request.selected_campus_id is None):
            qs = qs.filter(coach__campuses__id__in=_campus_ids(self.request))
        return qs.distinct().order_by('-created_at', '-id')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)

    def _can_create_special(self):
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        return self.request.user.is_superuser or not (profile and profile.role == 'assistant')

    @action(detail=False, methods=['get'], url_path='special-options')
    def special_options(self, request, *args, **kwargs):
        can_create = self._can_create_special()
        coaches = []
        if can_create:
            for coach in Coach.objects.filter(client=request.tenant).prefetch_related('campuses').order_by('name', 'id'):
                candidate = CoachLeaveRequest(coach=coach, status='pending')
                if not self.get_serializer().get_review_block_reason(candidate):
                    coaches.append({'id': coach.pk, 'name': coach.name})
        return Response({'code': 200, 'data': {'can_create': can_create, 'coaches': coaches}})

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        if not self._can_create_special():
            raise PermissionDenied('行政小幫手僅能查看請假紀錄')
        if request.data.get('confirm_special_leave') is not True:
            return Response({'code': 400, 'msg': '請確認這是主管特別核准的休假，且會略過一般請假限制'}, status=400)
        data = {key: request.data.get(key) for key in ('coach', 'start_date', 'end_date', 'reason')}
        if not isinstance(data['reason'], str) or not data['reason'].strip() or len(data['reason']) > 1000:
            return Response({'code': 400, 'msg': '請填寫特批原因，最多1000字'}, status=400)
        data['reason'] = data['reason'].strip()
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        coach = Coach.objects.select_for_update().get(pk=serializer.validated_data['coach'].pk)
        if coach.client_id != request.tenant.pk:
            raise PermissionDenied('不能設定其他公司的教練休假')
        candidate = CoachLeaveRequest(coach=coach, status='pending')
        reason = self.get_serializer().get_review_block_reason(candidate)
        if reason:
            raise PermissionDenied(reason)
        start = serializer.validated_data['start_date']
        end = serializer.validated_data['end_date']
        if start < timezone.localdate() or end < start:
            return Response({'code': 400, 'msg': '請選擇今天以後的有效休假日期區間'}, status=400)
        if CoachLeaveRequest.objects.filter(coach=coach, status__in=['pending', 'approved'],
                start_date__lte=end, end_date__gte=start).exists():
            return Response({'code': 409, 'msg': '這段日期已有待審核或已批准的請假，請先查看原紀錄'}, status=409)
        leave = serializer.save(status='approved', reviewed_by=request.user,
                                reviewed_at=timezone.now(), processing_result='主管特別核准休假')
        leave.affected_reservations.set(Reservation.objects.live().filter(
            preferred_coach=coach, group__client=request.tenant,
            bookings__is_deleted=False, bookings__date__gte=start, bookings__date__lte=end,
        ).exclude(status__in=['deleted', 'cancelled']).distinct())
        return Response({'code': 201, 'msg': '特別核准休假已建立；受影響課程需另外處理',
                         'data': self.get_serializer(leave).data}, status=201)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        visible = self.get_object()
        Coach.objects.select_for_update().get(pk=visible.coach_id)
        instance = CoachLeaveRequest.objects.select_for_update().get(pk=visible.pk)
        # Recheck the current scope after acquiring locks, not a cached row.
        if not self.get_queryset().filter(pk=instance.pk).exists():
            raise NotFound('此請假不在目前可見校區')
        if instance.status != 'pending':
            return Response({'code': 409, 'msg': '此申請已處理，請重新載入，不能重複審核'}, status=409)
        reason = self.get_serializer(instance).data['review_block_reason']
        if reason:
            raise PermissionDenied(reason)
        new_status = request.data.get('status')
        note = request.data.get('processing_result', '')
        if not isinstance(note, str) or len(note) > 1000:
            return Response({'code': 400, 'msg': '處理備註須為文字，最多1000字'}, status=400)
        note = note.strip()
        if new_status == 'rejected' and not note:
            return Response({'code': 400, 'msg': '請填寫拒絕原因，方便教練了解結果'}, status=400)
        if new_status in ('approved', 'rejected'):
            instance.status = new_status
            instance.processing_result = note
            instance.reviewed_by = request.user
            instance.reviewed_at = timezone.now()
            instance.save()
            serializer = self.get_serializer(instance)
            return Response({'code': 200, 'msg': '已更新請假狀態', 'data': serializer.data})
        return Response({'code': 400, 'msg': '無效的狀態'}, status=status.HTTP_400_BAD_REQUEST)


# ==================== Resorts ====================

class CampusAdminViewSet(ModelViewSet):
    serializer_class = CampusAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'campuses'
    read_permission_keys = ('staff',)

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return Campus.objects.none()
        qs = Campus.objects.filter(client=tenant).prefetch_related('resorts', 'staff_profiles', 'coaches')
        if not getattr(self.request, 'can_view_all_campuses', False):
            qs = qs.filter(id__in=_campus_ids(self.request))
        return qs.order_by('display_order', 'id')

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'request': self.request}

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()), self.get_serializer_class(), request, self.get_serializer_context())

    def perform_create(self, serializer):
        _require_headquarters(self.request)
        serializer.save()

    def perform_update(self, serializer):
        _require_headquarters(self.request)
        serializer.save()

    def perform_destroy(self, instance):
        _require_headquarters(self.request)
        in_use = any(relation.exists() for relation in (
            instance.reservation_groups,
            instance.staff_profiles,
            instance.coaches,
            instance.payment_accounts,
            instance.payroll_statements,
            instance.staff_incentive_rules,
            instance.notification_templates,
            instance.shared_course_classes,
            instance.staff_booking_links,
        ))
        if in_use:
            raise PermissionDenied('這個校區已有訂單、人員或營運設定，請改為「停用」，不能刪除')
        instance.delete()


class PaymentAccountAdminViewSet(ModelViewSet):
    serializer_class = PaymentAccountAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'payment_accounts'

    @action(detail=False, methods=['get'], url_path='scope-options')
    def scope_options(self, request, client_code=None):
        campuses = Campus.objects.filter(client=request.tenant)
        if not request.can_view_all_campuses or request.selected_campus_id is not None:
            campuses = campuses.filter(id__in=_campus_ids(request))
        resorts = _visible_course_resorts_for_request(request, request.tenant)
        resort_ids = set(resorts.values_list('id', flat=True))
        campuses = campuses.prefetch_related('resorts').order_by('display_order', 'id')
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'campuses': [{
                'id': campus.id,
                'name': campus.name,
                'is_active': campus.is_active,
                'resort_ids': [resort.id for resort in campus.resorts.all() if resort.id in resort_ids],
            } for campus in campuses],
            'resorts': list(resorts.order_by('id').values('id', 'display_name')),
        }})

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        return super().destroy(request, *args, **kwargs)

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return PaymentAccount.objects.none()
        qs = PaymentAccount.objects.filter(client=tenant).prefetch_related('campuses', 'resorts')
        if self.request.method in {'PUT','PATCH','DELETE'}:
            qs = qs.select_for_update()
        if not getattr(self.request, 'can_view_all_campuses', False):
            qs = qs.filter(campuses__id__in=_campus_ids(self.request)).distinct()
        return qs.order_by('display_order', 'id')

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'request': self.request}

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()), self.get_serializer_class(), request, self.get_serializer_context())

    def perform_destroy(self, instance):
        if not getattr(self.request, 'can_view_all_campuses', False):
            allowed_ids = set(_campus_ids(self.request))
            account_ids = set(instance.campuses.values_list('id', flat=True))
            if not account_ids or not account_ids.issubset(allowed_ids):
                raise PermissionDenied('此帳戶也適用其他校區，請由總部管理員刪除')
        instance.delete()


class OperatingPolicyAdminViewSet(ModelViewSet):
    serializer_class = OperatingPolicyAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'campuses'

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return OperatingPolicy.objects.none()
        qs = OperatingPolicy.objects.filter(client=tenant).select_related('campus')
        if not getattr(self.request, 'can_view_all_campuses', False):
            qs = qs.filter(Q(campus_id__in=_campus_ids(self.request)) | Q(campus__isnull=True))
        return qs.order_by('campus_id', 'id')

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'request': self.request}

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()), self.get_serializer_class(), request, self.get_serializer_context())

    def perform_destroy(self, instance):
        if instance.campus_id is None:
            raise PermissionDenied('全公司預設不可刪除')
        if not getattr(self.request, 'can_view_all_campuses', False) and instance.campus_id not in _campus_ids(self.request):
            raise PermissionDenied('只能重設自己管理的校區規則')
        instance.delete()


class ResortAdminViewSet(ModelViewSet):
    serializer_class = ResortAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'resorts'
    read_permission_keys = ('coach_directory',)

    @action(detail=False, methods=['get'], url_path='campus-options', read_permission_keys=('campuses',))
    def campus_options(self, request, client_code=None):
        resorts = _visible_course_resorts_for_request(request, request.tenant)
        options = list(resorts.order_by('id').values('id', 'display_name'))
        return Response({'code': 200, 'msg': 'OK', 'data': {'list': options, 'total': len(options)}})

    @action(detail=False, methods=['get'], url_path='course-template-options')
    def course_template_options(self, request, client_code=None):
        visible_resorts = Resorts.objects.filter(client=request.tenant)
        if _campus_ids(request) and (
            not request.can_view_all_campuses or request.selected_campus_id is not None
        ):
            visible_resorts = visible_resorts.filter(campuses__id__in=_campus_ids(request))
        visible_resort_ids = set(visible_resorts.values_list('id', flat=True))
        templates = CourseTemplate.objects.filter(
            course_type__category__client=request.tenant,
            resorts__id__in=visible_resort_ids,
        ).distinct().select_related('course_type').prefetch_related('resorts').order_by('id')
        options = [{
            'id': template.id,
            'name': template.name,
            'course_type_name': template.course_type.name,
            'duration_hours': template.duration_hours,
            'resorts': [resort.id for resort in template.resorts.all() if resort.id in visible_resort_ids],
        } for template in templates]
        return Response({'code': 200, 'msg': 'OK', 'data': {'list': options, 'total': len(options)}})

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return Resorts.objects.none()
        qs = Resorts.objects.filter(client=tenant)
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(campuses__id__in=_campus_ids(self.request)).distinct()
        return qs.prefetch_related(
            'campuses',
            'equipment_pricing_tiers',
            'equipment_rental_items',
            'equipment_assistance_time_slots',
            'equipment_assistance_time_slots__course_templates',
        ).order_by('id')

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['request'] = self.request
        return ctx

    def perform_create(self, serializer):
        if getattr(self.request, 'can_view_all_campuses', False):
            serializer.save()
            return
        campus_ids = _campus_ids(self.request)
        if len(campus_ids) != 1:
            raise ValidationError('請先在右上角選擇一個校區，再新增雪場')
        with transaction.atomic():
            resort = serializer.save()
            Campus.objects.get(id=campus_ids[0], client=self.request.tenant).resorts.add(resort)

    def _require_unshared_resort(self, resort):
        if not getattr(self.request, 'can_view_all_campuses', False) and resort.campuses.filter(is_active=True).count() != 1:
            raise PermissionDenied('共用雪場只能由總部管理員修改；請聯絡總部')

    def perform_update(self, serializer):
        self._require_unshared_resort(serializer.instance)
        serializer.save()

    def perform_destroy(self, instance):
        self._require_unshared_resort(instance)
        if (Reservation.objects.filter(Q(resort=instance) | Q(billing_resort=instance)).exists()
                or instance.shared_course_classes.exists()
                or instance.courses.exists()):
            raise ValidationError('此雪場已有訂單或課程紀錄，無法刪除；請保留雪場以維持歷史資料')
        instance.delete()

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request,
                         self.get_serializer_context())

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response({'code': 200, 'msg': '雪場建立成功', 'data': serializer.data},
                        status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response({'code': 200, 'msg': '雪場已更新', 'data': serializer.data})

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response({'code': 200, 'msg': '雪場已刪除'})


# ==================== Course Categories / Types / Templates ====================

def _pricing_resorts_for_request(request, tenant):
    resorts = Resorts.objects.filter(client=tenant)
    if getattr(request, 'can_view_all_campuses', False):
        return resorts
    shared_ids = resorts.annotate(campus_count=Count(
        'campuses', filter=Q(campuses__is_active=True), distinct=True,
    )).filter(
        campus_count__gt=1,
    ).values('id')
    return resorts.filter(campuses__id__in=_campus_ids(request)).exclude(id__in=shared_ids).distinct()


def _course_template_resorts_for_request(request, tenant):
    resorts = Resorts.objects.filter(client=tenant)
    if getattr(request, 'can_view_all_campuses', False) and not getattr(request, 'selected_campus_id', None):
        return resorts
    shared_ids = resorts.annotate(campus_count=Count(
        'campuses', filter=Q(campuses__is_active=True), distinct=True,
    )).filter(
        campus_count__gt=1,
    ).values('id')
    return resorts.filter(campuses__id__in=_campus_ids(request)).exclude(id__in=shared_ids).distinct()


def _course_templates_for_request(request, tenant):
    templates = CourseTemplate.objects.filter(course_type__category__client=tenant)
    if getattr(request, 'can_view_all_campuses', False) and not getattr(request, 'selected_campus_id', None):
        return templates
    allowed = _course_template_resorts_for_request(request, tenant)
    return templates.filter(resorts__in=allowed).exclude(
        resorts__in=Resorts.objects.filter(client=tenant).exclude(id__in=allowed.values('id'))
    ).distinct()


def _visible_course_templates_for_request(request, tenant):
    templates = CourseTemplate.objects.filter(course_type__category__client=tenant)
    if getattr(request, 'can_view_all_campuses', False) and not getattr(request, 'selected_campus_id', None):
        return templates
    return templates.filter(resorts__campuses__id__in=_campus_ids(request)).distinct()


def _visible_course_resorts_for_request(request, tenant):
    resorts = Resorts.objects.filter(client=tenant)
    if getattr(request, 'can_view_all_campuses', False) and not getattr(request, 'selected_campus_id', None):
        return resorts
    return resorts.filter(campuses__id__in=_campus_ids(request)).distinct()


def _course_types_for_request(request, tenant):
    resorts = _visible_course_resorts_for_request(request, tenant)
    templates = _visible_course_templates_for_request(request, tenant).prefetch_related(
        'resorts__campuses', 'allowed_coaches__campuses', 'sessions',
    )
    return CourseType.objects.filter(category__client=tenant).prefetch_related(
        Prefetch('available_resorts', queryset=resorts),
        Prefetch('templates', queryset=templates),
    ).order_by('display_order', 'id')


class BookingClosureAdminViewSet(DestroyModelMixin, GenericViewSet):
    serializer_class = BookingClosureAdminSerializer
    permission_classes = [IsTenantManager]
    permission_keys = ('resorts', 'course_types')

    def _scope(self):
        request, tenant = self.request, self.request.tenant
        permissions = get_user_admin_permissions(request.user, tenant)
        resorts = _visible_course_resorts_for_request(request, tenant)
        templates = CourseTemplate.objects.filter(course_type__category__client=tenant)
        if not (_is_headquarters(request) and request.selected_campus_id is None):
            exclusive_ids = Resorts.objects.filter(client=tenant).annotate(campus_count=Count(
                'campuses', filter=Q(campuses__client=tenant, campuses__is_active=True),
            )).filter(campus_count=1).values('pk')
            resorts = resorts.filter(pk__in=exclusive_ids)
            templates = templates.annotate(closure_campus_count=Count(
                'resorts__campuses',
                filter=Q(resorts__campuses__client=tenant, resorts__campuses__is_active=True),
                distinct=True,
            )).filter(closure_campus_count=1, resorts__in=resorts).exclude(
                resorts__in=Resorts.objects.exclude(pk__in=resorts),
            ).distinct()
        return permissions, resorts, templates

    def get_queryset(self):
        permissions, resorts, templates = self._scope()
        scope = Q(pk__in=[])
        if 'resorts' in permissions:
            scope |= Q(resort__in=resorts, course_template__isnull=True)
        if 'course_types' in permissions:
            scope |= Q(resort__isnull=True, course_template__in=templates)
        if set(self.permission_keys).issubset(permissions):
            scope |= Q(resort__in=resorts, course_template__course_type__category__client=self.request.tenant)
        return BookingClosure.objects.live().filter(
            scope, client=self.request.tenant,
        ).select_related('resort', 'course_template').order_by('date_from', 'pk')

    @action(detail=False, methods=['get'])
    def options(self, request, client_code=None):
        permissions, resorts, templates = self._scope()
        resort_options = resorts.order_by('display_name', 'pk') if 'resorts' in permissions else resorts.none()
        template_ids = set(templates.values_list('pk', flat=True)) if 'course_types' in permissions else set()
        resort_ids = {resort.pk for resort in resort_options}
        template_options = CourseTemplate.objects.filter(course_type__category__client=request.tenant).filter(
            Q(pk__in=template_ids) | Q(resorts__in=resort_ids),
        ).distinct().prefetch_related(
            'resorts',
            Prefetch('sessions', queryset=CourseSession.objects.filter(is_active=True).order_by('start_time', 'pk')),
        ).order_by('name', 'pk')
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'enabled': booking_closures_enabled(request.tenant),
            'can_manage_templates': 'course_types' in permissions,
            'resorts': [{'id': resort.pk, 'name': resort.display_name} for resort in resort_options],
            'templates': [{
                'id': template.pk, 'name': template.name, 'can_close_all_resorts': template.pk in template_ids,
                'resorts': list(resort_ids.intersection(resort.pk for resort in template.resorts.all())),
                'sessions': [{
                    'id': session.pk,
                    'start_time': session.start_time.isoformat(),
                    'end_time': session.end_time.isoformat(),
                } for session in template.sessions.all()],
            } for template in template_options],
        }})

    def list(self, request, *args, **kwargs):
        rules = self.get_queryset()
        for field in ('resort', 'course_template'):
            value = request.query_params.get(field)
            if value:
                identifier = IntegerField(min_value=1).run_validation(value)
                rules = rules.filter(**{field: identifier})
        start, end = _query_date_bounds(request, 'date_from', 'date_to')
        day, _ = _query_date_bounds(request, 'date', 'date')
        if day:
            rules = rules.filter(date_from__lte=day, date_to__gte=day)
        if start:
            rules = rules.filter(date_to__gte=start)
        if end:
            rules = rules.filter(date_from__lte=end)
        return wrap_list(rules, self.get_serializer_class(), request)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        resort, template = values.get('resort'), values.get('course_template')
        permissions, resorts, templates = self._scope()
        if (
            (resort and ('resorts' not in permissions or not resorts.filter(pk=resort.pk).exists()))
            or (template and ('course_types' not in permissions or (
                not resort and not templates.filter(pk=template.pk).exists()
            )))
        ):
            raise PermissionDenied('沒有權限管理這個範圍的停收規則。共用範圍請由總部在全部校區管理。')

        covering = BookingClosure.objects.live().filter(
            Q(resort__isnull=True) | Q(resort=resort),
            Q(course_template__isnull=True) | Q(course_template=template),
            client=request.tenant, date_from__lte=values['date_from'], date_to__gte=values['date_to'],
        )
        times = Q(start_time__isnull=True)
        if values.get('start_time') is not None:
            times |= Q(start_time__lte=values['start_time'], end_time__gte=values['end_time'])
        warning = '此範圍已被既有停收規則涵蓋，仍已新增。' if covering.filter(times).exists() else ''
        serializer.save(client=request.tenant, created_by=request.user)
        return Response({
            'code': 200, 'msg': '停收規則已新增', 'data': serializer.data, 'warning': warning,
        }, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.deleted_at = timezone.now()
        instance.deleted_by = self.request.user
        instance.save(update_fields=['is_deleted', 'deleted_at', 'deleted_by'])


class HeadquartersCourseStructureWriteMixin:
    def create(self, request, *args, **kwargs):
        _require_headquarters(request)
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        _require_headquarters(request)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        _require_headquarters(request)
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        if isinstance(instance, CourseCategory):
            course_types = CourseType.objects.filter(category=instance)
        else:
            course_types = CourseType.objects.filter(pk=instance.pk)
        if Reservation.objects.filter(
            Q(course_type__in=course_types) | Q(course_template__course_type__in=course_types)
        ).exists() or SharedCourseClass.objects.filter(template__course_type__in=course_types).exists():
            raise ValidationError({'msg': '已有訂單或合班紀錄使用此課程，不能刪除；請保留原設定以維持歷史資料'})
        instance.delete()

class CourseCategoryAdminViewSet(HeadquartersCourseStructureWriteMixin, ModelViewSet):
    serializer_class = CourseCategoryAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'course_types'
    read_permission_keys = ('coach_directory',)

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return CourseCategory.objects.none()
        return CourseCategory.objects.filter(client=tenant).prefetch_related(
            Prefetch('available_resorts', queryset=_visible_course_resorts_for_request(self.request, tenant)),
            Prefetch('types', queryset=_course_types_for_request(self.request, tenant)),
        ).order_by('display_order', 'id')

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['request'] = self.request
        return ctx

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request,
                         self.get_serializer_context())


class CourseTypeAdminViewSet(HeadquartersCourseStructureWriteMixin, ModelViewSet):
    serializer_class = CourseTypeAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'course_types'
    read_permission_keys = ('coach_directory',)

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return CourseType.objects.none()
        return _course_types_for_request(self.request, tenant)

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)


class CourseTemplateAdminViewSet(ModelViewSet):
    serializer_class = CourseTemplateAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'course_types'

    @action(detail=True, methods=['get', 'patch'], url_path='lesson-coach-fee')
    @transaction.atomic
    def lesson_coach_fee(self, request, *args, **kwargs):
        from Client.models import ModuleSetting
        from booking.lesson_coach_fees import POLICY_KEY, policy_for, template_waives

        tenant = request.tenant
        if request.method == 'PATCH':
            Client.objects.select_for_update().get(pk=tenant.pk)
        template = self.get_object()
        policy = policy_for(tenant)
        enabled = bool(policy is not None and _may_adjust_lesson_coach_fee(request)
                       and _course_templates_for_request(request, tenant).filter(pk=template.pk).exists())
        if request.method == 'PATCH':
            if not enabled:
                raise PermissionDenied('此課程模板不可調整指定費預設')
            if not isinstance(request.data, dict) or set(request.data) != {'mode'} or request.data['mode'] not in ('inherit', 'waive'):
                raise ValidationError({'mode': '請選擇沿用或免收'})
            module_setting = ModuleSetting.objects.select_for_update().get(
                client=tenant, module__module_sid='booking', module__is_active=True, is_active=True,
            )
            templates = policy.get('templates', {})
            templates = dict(templates) if isinstance(templates, dict) else {}
            if request.data['mode'] == 'waive':
                templates[str(template.pk)] = 'waive'
            else:
                templates.pop(str(template.pk), None)
            policy = {**policy, 'templates': templates}
            module_setting.settings = {**module_setting.settings, POLICY_KEY: policy}
            module_setting.save(update_fields=['settings'])
        return Response({'enabled': enabled, 'mode': 'waive' if enabled and template_waives(policy, template.pk)
                         else 'inherit'}, headers={'Cache-Control': 'no-store'})

    @action(detail=False, methods=['get'], url_path='editor-options')
    def editor_options(self, request, client_code=None):
        tenant = request.tenant
        scoped = not request.can_view_all_campuses or request.selected_campus_id is not None
        allowed = set(_campus_ids(request)) if scoped else None
        resorts = _visible_course_resorts_for_request(request, tenant).prefetch_related('campuses')
        coaches = Coach.objects.filter(client=tenant).prefetch_related('campuses')
        if scoped:
            coaches = coaches.filter(campuses__id__in=allowed).distinct()

        def option(instance, campus_ids):
            selectable = allowed is None or (bool(campus_ids) and set(campus_ids).issubset(allowed))
            return {'id': instance.id, 'name': instance.name, 'can_select': selectable}

        resort_options = []
        for resort in resorts:
            campus_ids = [campus.id for campus in resort.campuses.all() if campus.is_active]
            row = option(resort, campus_ids)
            row['display_name'] = resort.display_name
            row['can_select'] = row['can_select'] and (allowed is None or len(campus_ids) == 1)
            resort_options.append(row)
        coach_options = [
            option(coach, [campus.id for campus in coach.campuses.all()]) for coach in coaches
        ]
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'resorts': resort_options, 'coaches': coach_options,
            'shared_class_available': settings.SHARED_CLASS_FEATURE_ENABLED,
        }})

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return CourseTemplate.objects.none()
        qs = _visible_course_templates_for_request(self.request, tenant)
        return qs.prefetch_related(
            'resorts__campuses',
            'allowed_coaches__campuses',
            'sessions',
        ).order_by(
            'course_type__category__display_order',
            'course_type__display_order',
            'display_order',
            'duration_hours',
            'id',
        )

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        if not _course_templates_for_request(request, request.tenant).filter(pk=instance.pk).exists():
            raise PermissionDenied('共用雪場的課程模板請由總部在全部校區範圍修改')
        return super().update(request, *args, **kwargs)

    def perform_destroy(self, instance):
        if not _course_templates_for_request(self.request, self.request.tenant).filter(pk=instance.pk).exists():
            raise PermissionDenied('共用雪場的課程模板請由總部在全部校區範圍刪除')
        if instance.reservations.exists() or instance.shared_course_classes.exists():
            raise ValidationError({'msg': '已有訂單或合班紀錄使用此模板，不能刪除；請保留原設定以維持歷史資料'})
        instance.delete()


class CourseSessionAdminViewSet(ModelViewSet):
    permission_key = 'course_types'
    """課程時段 CRUD（直接附屬於 template）"""
    permission_classes = [IsTenantManager]

    def get_serializer_class(self):
        from .admin_serializers import CourseSessionAdminSerializer
        return CourseSessionAdminSerializer

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return CourseSession.objects.none()
        return CourseSession.objects.filter(template__in=_visible_course_templates_for_request(
            self.request, tenant,
        )).order_by('id')

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        if not _course_templates_for_request(request, request.tenant).filter(pk=instance.template_id).exists():
            raise PermissionDenied('共用雪場的課程時段請由總部在全部校區範圍修改')
        return super().update(request, *args, **kwargs)

    def _validate_template_scope(self, serializer):
        template = serializer.validated_data.get('template', getattr(serializer.instance, 'template', None))
        if not template or not _course_templates_for_request(self.request, self.request.tenant).filter(pk=template.pk).exists():
            raise PermissionDenied('只能設定目前校區可管理的課程時段')

    def perform_create(self, serializer):
        self._validate_template_scope(serializer)
        serializer.save()

    def perform_update(self, serializer):
        self._validate_template_scope(serializer)
        serializer.save()

    def perform_destroy(self, instance):
        if not _course_templates_for_request(self.request, self.request.tenant).filter(pk=instance.template_id).exists():
            raise PermissionDenied('共用雪場的課程時段請由總部在全部校區範圍刪除')
        instance.delete()

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)


class CoursePricingAdminViewSet(ModelViewSet):
    permission_key = 'pricing'
    """
    課程定價 CRUD:一筆規則綁多個 template + 一個 resort。
    多租戶過濾走 templates 上溯 client。

    注意:CoursePricing 是「策略表」,改價會立即影響後續所有新訂單(舊訂單已寫入快照不受影響)。
    """
    serializer_class = CoursePricingAdminSerializer
    permission_classes = [IsTenantManager]

    @action(detail=False, methods=['get'], url_path='catalog')
    def catalog(self, request, client_code=None):
        visible_resorts = list(_pricing_resorts_for_request(request, request.tenant).order_by('id').values('id', 'display_name'))
        visible_resort_ids = [resort['id'] for resort in visible_resorts]
        visible_ids = set(visible_resort_ids)
        can_view_all = request.can_view_all_campuses
        categories = []
        for category in CourseCategory.objects.filter(client=request.tenant).prefetch_related(
            'types__templates__resorts',
        ).order_by('display_order', 'id'):
            types = []
            for course_type in category.types.all():
                templates = []
                for template in course_type.templates.all():
                    resort_ids = [resort.id for resort in template.resorts.all() if resort.id in visible_ids]
                    if not can_view_all and not resort_ids:
                        continue
                    templates.append({
                        'id': template.id,
                        'name': template.name,
                        'duration_hours': template.duration_hours,
                        'max_capacity': template.max_capacity,
                        'billing_mode': template.billing_mode,
                        'resorts': resort_ids,
                        'booking_open_date': template.booking_open_date,
                        'booking_close_date': template.booking_close_date,
                        'course_start_date': template.course_start_date,
                        'course_end_date': template.course_end_date,
                    })
                if templates or can_view_all:
                    types.append({'id': course_type.id, 'name': course_type.name, 'templates': templates})
            if types or can_view_all:
                categories.append({'id': category.id, 'name': category.name, 'types': types})
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'list': categories, 'total': len(categories),
            'resort_ids': visible_resort_ids, 'resorts': visible_resorts,
        }})

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return CoursePricing.objects.none()
        # 只回傳「templates 至少有一個屬於本租戶」的定價規則
        qs = CoursePricing.objects.filter(
            templates__course_type__category__client=tenant, resort__client=tenant,
        )
        if not getattr(self.request, 'can_view_all_campuses', False):
            qs = qs.filter(resort__in=_pricing_resorts_for_request(self.request, tenant))
        return qs.prefetch_related('people_tiers').distinct().order_by('resort__display_name', 'id')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response({'code': 200, 'msg': '定價已建立', 'data': serializer.data},
                        status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response({'code': 200, 'msg': '定價已更新', 'data': serializer.data})

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response({'code': 200, 'msg': '定價已刪除'})


class DiscountCodeAdminViewSet(ModelViewSet):
    permission_key = 'discounts'
    """優惠折扣碼 CRUD。只管理設定；實際套用到付款需由預約流程另行呼叫驗證。"""
    serializer_class = DiscountCodeAdminSerializer
    permission_classes = [IsTenantManager]

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return DiscountCode.objects.none()
        return DiscountCode.objects.filter(client=tenant).order_by('-is_active', '-created_at', 'code')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response({'code': 200, 'msg': '折扣碼已建立', 'data': serializer.data},
                        status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response({'code': 200, 'msg': '折扣碼已更新', 'data': serializer.data})

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response({'code': 200, 'msg': '折扣碼已刪除'})


class SeasonSettingAdminViewSet(ModelViewSet):
    permission_key = 'pricing'
    """
    旺/淡季區間 CRUD。SeasonSetting 是全域表(沒有 client FK),所以不分租戶。
    若未來要分租戶,需在模型加 client 欄位 + migration。
    """
    serializer_class = SeasonSettingAdminSerializer
    permission_classes = [IsTenantManager]

    def get_queryset(self):
        return SeasonSetting.objects.all().order_by('start_date', 'id')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.filter_queryset(self.get_queryset()),
                         self.get_serializer_class(), request)

    def create(self, request, *args, **kwargs):
        _require_headquarters(request)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response({'code': 200, 'msg': '季節區間已建立', 'data': serializer.data},
                        status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        _require_headquarters(request)
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response({'code': 200, 'msg': '季節區間已更新', 'data': serializer.data})

    def destroy(self, request, *args, **kwargs):
        _require_headquarters(request)
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response({'code': 200, 'msg': '季節區間已刪除'})


# ==================== Orders ====================

class ManualPaymentStatusChange:
    """後台手動改付款狀態的驗證與儲存（訂單編輯與銀行對帳套用共用）。

    呼叫端須已在 transaction 內鎖定租戶與訂單（同 OrderAdminViewSet.update 的鎖順序）。
    validate() 回傳錯誤 Response 或 None；通過後再呼叫 save()。
    """

    def __init__(self, instance, *, user, tenant, payment_status, data, reject_transfer=False):
        self.instance = instance
        self.user = user
        self.tenant = tenant
        self.payment_status = payment_status
        self.data = data
        self.reject_transfer = reject_transfer
        self.posting_date_supplied = 'bank_posted_date' in data
        self.payment = None
        self.reopening_payment = False
        self.was_paid = False
        self.expiry = None
        self.recovery_hint = False
        self.bank_posted_date = None
        self.foreign_receipt = None

    def validate(self, *, payment_only=False):
        instance, payment_status, data = self.instance, self.payment_status, self.data
        payment = None
        if payment_status:
            # A group may retain historical attempts. Lock and validate the same record we update.
            payment = instance.payments.live().select_for_update().order_by('-created_at', '-pk').first()
        self.payment = payment
        if self.reject_transfer:
            if (payment_status != 'unpaid' or not payment
                    or not instance.payments.live().filter(UNREJECTED_TRANSFER_REPORT, pk=payment.pk).exists()):
                return Response({'code': 409, 'msg': '目前沒有可駁回的匯款回報，請重新載入核對'}, status=409)
        self.reopening_payment = (payment is not None and payment.status == 'expired'
                                  and payment_status in ('unpaid', 'pending'))
        was_paid = self.was_paid = bool(payment and payment.status == 'paid')
        expiry = self.expiry = pending_expiry_source(instance, payment) if payment_status == 'paid' else None
        self.recovery_hint = bool(expiry and not was_paid)
        if was_paid and payment_status != 'paid':
            from booking.amendment_workflow import active_refunds
            if active_refunds(instance).exists():
                raise ValidationError('請先完成或駁回差額退款，再變更原訂單付款狀態')
        bank_posted_date = payment.bank_posted_date if payment else None
        if payment_status == 'paid':
            mode = manual_payment_posting_date_mode(self.tenant)
            if self.posting_date_supplied:
                if mode == 'disabled':
                    return Response({'code': 400, 'msg': '此租戶已停用入帳日期輸入'}, status=400)
                value = data['bank_posted_date']
                try:
                    bank_posted_date = None if value is None or value == '' else date.fromisoformat(value)
                    if bank_posted_date and bank_posted_date.isoformat() != value:
                        raise ValueError
                except (TypeError, ValueError):
                    return Response({'code': 400, 'msg': '請輸入有效的入帳日期（YYYY-MM-DD）'}, status=400)
                if bank_posted_date and bank_posted_date > timezone.localdate(timezone=ZoneInfo('Asia/Taipei')):
                    return Response({'code': 400, 'msg': '入帳日期不可晚於今天（台北時間）'}, status=400)
            if mode == 'required' and bank_posted_date is None:
                return Response({'code': 400, 'msg': '核對為已付款時，請填寫入帳日期'}, status=400)
        self.bank_posted_date = bank_posted_date
        if payment_only and was_paid and payment_status == 'paid' and self.posting_date_supplied:
            return None

        if payment_status:
            from booking.models import OrderLoyalty
            loyalty = OrderLoyalty.objects.filter(group=instance).first()
            if loyalty and (
                (loyalty.paid_base is not None and payment_status != 'paid')
                or (payment_status == 'paid' and not expiry
                    and not instance.reservations.live().exclude(status__in=('cancelled', 'deleted')).exists())
            ):
                return Response({'code':400,'msg':'此訂單已結算會員紅利或已取消，請使用正式退款流程核對'}, status=400)
        from booking.currency import foreign_currency
        if payment_status == 'paid' and foreign_currency((instance.currency_snapshot or {}).get('currency')):
            if not was_paid:
                from booking.currency import order_settlement
                expected=order_settlement(instance, base_amount=recovery_base_amount(instance, expiry) if expiry else None)
                if data.get('payment_currency') != expected['currency'] or type(data.get('payment_received_amount')) is not int or data['payment_received_amount'] != expected['amount']:
                    return Response({'code':400,'msg':'請核對銀行實收原幣金額，確認幣別及金額與本單相同後再標記已付款'},status=400)
                self.foreign_receipt={**expected,'confirmed_at':timezone.now().isoformat(),'confirmed_by_id':self.user.pk}
        collecting = instance.reservations.live().filter(shared_course_class__status='collecting')
        if payment_status and (collecting.exclude(pk__in=expiry['previous_statuses']) if expiry else collecting).exists():
            return Response({'code': 400, 'msg': '團體班仍在湊班中，成班後才能修改付款狀態'}, status=400)
        return None

    def save(self, *, payment_only=False):
        instance, payment_status = self.instance, self.payment_status
        payment, was_paid, expiry = self.payment, self.was_paid, self.expiry
        if not payment_status:
            return
        current = payment if payment is not None else Payment(reservation_group=instance, user=instance.user)
        current.status = payment_status
        if self.reject_transfer:
            current.DataJSON = transfer_report_rejection_data(current, self.user)
        if self.posting_date_supplied:
            current.bank_posted_date = self.bank_posted_date
        receipt = self.foreign_receipt
        if payment_status == 'paid' and not was_paid and receipt is None:
            from booking.currency import settlement_summary
            receipt = {**settlement_summary(instance, base_amount=recovery_base_amount(instance, expiry) if expiry else None),
                       'confirmed_at': timezone.now().isoformat(),
                       'confirmed_by_id': self.user.pk}
        if receipt is not None:
            payload=current.DataJSON if isinstance(current.DataJSON,dict) else {}
            confirmations=list(payload.get('settlement_confirmations',[]))
            confirmations.append(receipt)
            current.DataJSON={**payload,'settlement':receipt,'settlement_confirmations':confirmations}
        if self.reopening_payment:
            save_reopened_payment(instance, current)
        else:
            current.save()
        # Bank reconciliation allows this transition only after checking these side effects.
        if payment_only:
            return current
        if payment_status == 'paid' and not was_paid and not expiry:
            from booking.capacity import record_paid_capacity_conflict
            record_paid_capacity_conflict(instance, current, user=self.user)
        if payment_status == 'paid' and not expiry and not (was_paid and self.posting_date_supplied):
            from booking.currency import settlement_summary
            from booking.loyalty import sync_order_loyalty
            sync_order_loyalty(instance, confirmed_base=settlement_summary(instance)['base_amount'])
            from booking.operations import schedule_group_notifications
            schedule_group_notifications(
                instance, 'payment_confirmed', payment_was_already_confirmed=was_paid,
                payment_confirmed_at=datetime.fromisoformat(receipt['confirmed_at'])
                if receipt and not was_paid else None,
            )
        return current


class OrderAdminViewSet(ModelViewSet):

    """訂單管理：列表 / 詳情 / 編輯（指派教練、改付款、觸發排課）"""
    serializer_class = OrderAdminSerializer
    permission_classes = [IsTenantManager]

    def get_permissions(self):
        self.permission_keys = ()
        if self.action in ('list', 'retrieve'):
            view = self.request.query_params.get('workflow')
            self.permission_key = {'edit': 'order_edit', 'payments': 'order_payments', 'refunds': 'order_refunds'}.get(view, 'order_view')
        elif self.action == 'update' or self.action == 'partial_update':
            self.permission_key = None
            self.permission_keys = ('order_edit', 'order_payments')
        else:
            self.permission_key = {
                'export': 'order_export',
                'monthly_report': 'order_export',
                'referral': referral_fees.PERMISSION,
                'referral_report': referral_fees.PERMISSION,
                'payment_link': 'order_payments',
                'reject_transfer_report': 'order_payments',
                'amendment_balances': 'order_payments',
                'amendment_workflow': 'order_payments',
                'refund_preview': 'order_refunds',
                'cancel_order': 'order_refunds',
                'revision_history': 'order_view',
            }.get(self.action, 'order_edit')
        return super().get_permissions()

    @transaction.atomic
    def perform_destroy(self, instance):
        raise ValidationError('訂單須保留帳務及附件紀錄，請使用取消流程')

    @action(detail=True, methods=['get', 'put'], url_path='card-payment')
    @transaction.atomic
    def card_payment(self, request, *args, **kwargs):
        from django.middleware.csrf import get_token
        from rest_framework.authentication import SessionAuthentication
        from booking.api_views import get_group_payment_hold
        from booking.currency import order_settlement
        from booking.newebpay_settings import order_card_allowed, order_gateway

        if request.method == 'PUT':
            SessionAuthentication().enforce_csrf(request)
            Client.objects.select_for_update().get(pk=request.tenant.pk)
        else:
            get_token(request._request)
        group = self.get_object()
        if request.method == 'PUT':
            group = ReservationGroup.objects.live().select_for_update().get(pk=group.pk, client=request.tenant)
        payment = group.payments.live().order_by('-created_at', '-pk').first()
        hold, _ = get_group_payment_hold(group)
        settlement = order_settlement(group)
        eligible = bool(
            payment and payment.status == 'unpaid' and not hold
            and not group.newebpay_form_issued
            and settlement['currency'] == 'TWD' and settlement['amount'] > 0
            and group.reservations.live().exclude(status__in=('cancelled', 'deleted')).exists()
        )
        _, credentials = order_gateway(group)
        if request.method == 'PUT':
            if not isinstance(request.data, dict) or type(request.data.get('enabled')) is not bool or set(request.data) != {'enabled'}:
                raise ValidationError('請指定是否開放刷卡')
            if not eligible or (request.data['enabled'] and not credentials):
                return Response({'code': 409, 'msg': '本單不可變更刷卡。請檢查訂單付款狀態及藍新商店設定。'}, status=409)
            group.newebpay_override = request.data['enabled']
            group.save(update_fields=['newebpay_override'])
        return Response({'code': 200, 'data': {
            'enabled': order_card_allowed(group) and bool(credentials),
            'can_change': eligible,
            'gateway_ready': bool(credentials),
        }})

    def _covers_every_course(self, group):
        """True only when the actor's existing scope covers every live course line of this order.

        Existing authority is order_edit plus campus/resort/course visibility (no finer per-course grant exists).
        A partly covered multi-course order, or one with no course line to check, is refused.
        """
        tenant = self.request.tenant
        lines = list(group.reservations.live().exclude(status__in=('cancelled', 'deleted')))
        if not lines:
            return False
        resort_ids = set(_visible_course_resorts_for_request(self.request, tenant).values_list('pk', flat=True))
        template_ids = set(_visible_course_templates_for_request(self.request, tenant).values_list('pk', flat=True))
        for line in lines:
            if line.resort_id is None or line.resort_id not in resort_ids:
                return False
            if line.course_template_id is not None and line.course_template_id not in template_ids:
                return False
        return True

    @action(detail=True, methods=['get', 'put', 'delete'], url_path='payment-recipient-name')
    def payment_recipient_name(self, request, *args, **kwargs):
        """Staff confirm, per order, that the shown name is the person who actually receives the payment Email."""
        from django.middleware.csrf import get_token
        from rest_framework.authentication import SessionAuthentication
        from booking import payment_confirmation_fields as managed
        from booking.models import PaymentRecipientNameConfirmation
        from Client.email_policy import bcc_for

        def data(group):
            state = managed.confirmation_state(group)
            row = state['confirmation']
            return {
                'name': state['name'], 'address': state['address'],
                'address_source': managed.ADDRESS_SOURCES.get(state['address_source'], ''),
                'can_confirm': bool(state['name'] and state['address'] and not state['other_person']),
                'version': state['version'],
                'confirmed': state['valid'],
                'needs_reconfirm': bool(row and not state['valid']),
                'confirmed_at': row.confirmed_at if state['valid'] else None,
                'confirmed_by': (row.confirmed_by.get_full_name() or row.confirmed_by.get_username()) if state['valid'] and row.confirmed_by_id else '',
                'copy_recipients_present': bool(bcc_for(group.client_id, managed.EVENT, state['address'])),
            }

        denied = Response({'code': 403, 'msg': '您的權限未涵蓋本訂單的所有課程，無法查看或確認收件人姓名。'}, status=403)
        reading = request.method == 'GET'
        if reading:
            get_token(request._request)
        else:
            SessionAuthentication().enforce_csrf(request)
        with transaction.atomic():
            group = self.get_object()
            # Serialize staff confirmation with payment writes that can change the recipient.
            orders = ReservationGroup.objects.live().select_for_update()
            if not reading:
                # Membership merge takes the tenant lock before acquiring account and order locks.
                Client.objects.select_for_update().get(pk=request.tenant.pk)
                orders = orders.select_related('user')
            group = get_object_or_404(
                orders, pk=group.pk, client=request.tenant,
            )
            if not self._covers_every_course(group):
                return denied
            if reading:
                return Response({'code': 200, 'data': data(group)}, headers={'Cache-Control': 'no-store'})
            if request.method == 'DELETE':
                PaymentRecipientNameConfirmation.objects.filter(group=group).delete()
                return Response({'code': 200, 'data': data(group), 'msg': '已撤銷收件人姓名確認。'})
            body = request.data if isinstance(request.data, dict) else {}
            if set(body) != {'name', 'address', 'version', 'confirm'} or body.get('confirm') is not True:
                raise ValidationError('請勾選確認後再送出')
            state = managed.confirmation_state(group)
            if not state['name'] or not state['address']:
                return Response({'code': 409, 'msg': '本單沒有可確認的姓名或有效收件地址。'}, status=409)
            if (body.get('name') != state['name'] or str(body.get('address') or '').strip().casefold() != state['address']
                    or body.get('version') != state['version']):
                return Response({'code': 409, 'msg': '收件人資料已變動，請重新整理並重新確認。', 'data': data(group)}, status=409)
            if state['other_person']:
                return Response({'code': 409, 'msg': '收件地址來自與訂單帳號不同姓名的聯絡人，無法確認帳號姓名就是收件本人。', 'data': data(group)}, status=409)
            managed.ensure_identity_row(group)
            PaymentRecipientNameConfirmation.objects.update_or_create(group=group, defaults={
                'confirmed_name': state['name'], 'confirmed_address': state['address'],
                'confirmed_address_source': state['address_source'],
                'confirmed_user': group.user, 'confirmed_by': request.user, 'confirmed_at': timezone.now(),
                'invalidated_at': None})
            return Response({'code': 200, 'data': data(group), 'msg': '已確認，之後符合條件的付款完成 Email 才會顯示此姓名。'})

    def _covers_lesson_fee_templates(self, group, changes):
        tenant = self.request.tenant
        visible = _visible_course_templates_for_request(self.request, tenant)
        template_ids = {course['template_id'] for change in changes for course in change['courses']}
        live = Booking.objects.live().filter(reservation__group=group).exclude(
            reservation__status__in=('cancelled', 'deleted'),
        )
        return (self._covers_every_course(group)
                and not live.exclude(course_template_id__in=visible.values('pk')).filter(course_template__isnull=False).exists()
                and visible.filter(pk__in=template_ids).count() == len(template_ids))

    @action(detail=True,methods=['post'],url_path='amendment-quote')
    def amendment_quote(self,request,*args,**kwargs):
        from rest_framework.authentication import SessionAuthentication
        from .order_amendments import (
            AmendmentQuoteInput, amendment_closure_warnings, amendment_discount_date_warnings,
            has_lesson_fee_input, quote_order_amendment, require_amendment_fee_permissions,
        )
        SessionAuthentication().enforce_csrf(request)
        require_amendment_fee_permissions(request, request.data)
        group=self.get_object()
        serializer=AmendmentQuoteInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        from .order_amendment_coach_conflicts import AmendmentCoachConflict, log_blocked_coaches
        changes = serializer.validated_data['changes']
        if has_lesson_fee_input(changes) and not self._covers_lesson_fee_templates(group, changes):
            raise PermissionDenied('訂單堂次超出可調整的校區或模板範圍')
        try:
            result=quote_order_amendment(group,serializer.validated_data,request.user)
        except AmendmentCoachConflict as error:
            log_blocked_coaches(phase='preview', actor_id=request.user.pk, order_id=group.pk, blocked=[error.blocked_coach])
            raise
        blocked = [
            {'coach_id': availability['conflict_coach_id'], 'lessons': availability['coach_conflicts']}
            for item in result['items'] if (availability := item['coach_availability']) and availability.get('coach_conflicts')
        ]
        log_blocked_coaches(phase='preview', actor_id=request.user.pk, order_id=group.pk, blocked=blocked)
        result['closure_warnings'] = amendment_closure_warnings(group, result['items'])
        result['discount_date_warnings'] = amendment_discount_date_warnings(group, result['items'])
        from .fee_backfill_mask import can_view_fee_backfill, mask_quote
        if not can_view_fee_backfill(request.user, request.tenant):
            mask_quote(result, group)
        return Response({'code':200,'msg':'價格預覽完成，尚未修改訂單','data':result})

    @action(detail=True,methods=['get','post'],url_path='amendment-balances')
    def amendment_balances(self,request,*args,**kwargs):
        from .admin_permissions import can_negotiate_resort_difference
        from booking.amendment_balances import BalanceActionInput, balance_data, group_balances, process_balance
        from rest_framework.authentication import SessionAuthentication
        group=self.get_object()
        include_negotiation = can_negotiate_resort_difference(request.user, request.tenant)
        if request.method=='GET':
            from django.middleware.csrf import get_token
            get_token(request._request)
            return Response({'code':200,'data':{'items':group_balances(group,staff=True,include_negotiation=include_negotiation)}})
        SessionAuthentication().enforce_csrf(request)
        serializer=BalanceActionInput(data=request.data);serializer.is_valid(raise_exception=True)
        row,duplicate,event=process_balance(group,request.user,serializer.validated_data,staff=True,scope=self.get_queryset())
        from booking.amendment_notifications import deliver_amendment_notice
        receipt = deliver_amendment_notice(row,event)
        message = ('已確認折讓／免補，原付款保留。' if event.action == 'waive_topup'
                   else '差額核對已留底；系統沒有執行轉帳。')
        if event.action == 'confirm_refund':
            message += {
                'skipped': '依本次選擇未寄送 Email。',
                'sent': '本機郵件測試通過。' if receipt['local_test'] else '郵件服務已接受回執。',
                'failed': 'Email 發送未確認，請核對發送紀錄，勿重複退款。',
                'not_configured': '會員未設定有效 Email，未寄送回執。',
                'queued': 'Email 等待發送。',
                'sending': 'Email 結果待確認，勿重複退款。',
                'cancelled': '舊回執已停止寄送。',
            }.get(receipt['email'], '')
        return Response({'code':200,'data':balance_data(row,staff=True,include_negotiation=include_negotiation),'duplicate':duplicate,'msg':message})

    @action(detail=True, methods=['get', 'post'], url_path='amendment-workflow')
    def amendment_workflow(self, request, *args, **kwargs):
        from .admin_permissions import can_negotiate_resort_difference
        from rest_framework.authentication import SessionAuthentication
        from booking.amendment_balances import balance_data, process_balance
        from booking.amendment_workflow import WorkflowInput, require_workflow_access, topup_path
        from booking.models import OrderAmendment
        from .order_amendments import WholeNumber

        if not order_refund_charge_enabled(request.tenant):
            raise PermissionDenied('此租戶尚未啟用訂單補款與退款工作流')
        group = self.get_object()
        if request.method == 'GET':
            require_workflow_access(request.user, request.tenant, 'order_charge_operate')
            amendment_id = WholeNumber(min_value=1).run_validation(request.query_params.get('amendment_id'))
            row = get_object_or_404(OrderAmendment.objects.select_related('group__client'), group=group, pk=amendment_id)
            return Response({'code': 200, 'data': {'path': topup_path(row)}}, headers={'Cache-Control': 'no-store'})
        SessionAuthentication().enforce_csrf(request)
        serializer = WorkflowInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        row, duplicate, _ = process_balance(
            group, request.user, serializer.validated_data, staff=True, scope=self.get_queryset(), workflow=True,
        )
        return Response({'code': 200, 'data': balance_data(
            row, staff=True, include_negotiation=can_negotiate_resort_difference(request.user, request.tenant),
        ), 'duplicate': duplicate})

    @action(detail=True,methods=['get'],url_path='amendment-options')
    def amendment_options(self,request,*args,**kwargs):
        from .admin_permissions import can_negotiate_resort_difference
        from .order_amendments import amendment_editor_options, negotiated_difference_block_reason

        group = self.get_object()
        from booking.lesson_coach_fees import policy_for
        can_override = _may_adjust_lesson_coach_fee(request) and self._covers_lesson_fee_templates(group, [])
        options = amendment_editor_options(group, request.user, show_lesson_fees=can_override)
        options['lesson_coach_fee_enabled'] = bool(can_override and policy_for(group.client) is not None)
        if can_negotiate_resort_difference(request.user, request.tenant):
            options['negotiated_difference_available'] = not negotiated_difference_block_reason(
                group, group.latest_live_payment(),
            )
        return Response({'code':200,'data':options}, headers={'Cache-Control': 'no-store'})

    @action(detail=True, methods=['get'], url_path='amendment-option-prices')
    def amendment_option_prices(self, request, *args, **kwargs):
        """Read-only price tags for the editor. Same gate as amendment-options and amendment-quote (order_edit)."""
        from .order_amendment_option_prices import amendment_option_prices
        from .order_amendments import WholeNumber

        group = self.get_object()
        from rest_framework import serializers

        from .order_amendment_option_prices import FIELDS

        reservation_id = WholeNumber(min_value=1).run_validation(request.query_params.get('reservation_id'))
        field = request.query_params.get('field')
        if field not in FIELDS:
            raise serializers.ValidationError({'field': '請指定要查價的選單'})
        booking_id = WholeNumber(min_value=1).run_validation(request.query_params.get('booking_id'))             if field == 'templates' else None
        coach_id = WholeNumber(min_value=1).run_validation(request.query_params.get('coach_id'))             if field == 'coach_reprice' else None
        reservation = get_object_or_404(group.reservations.live().select_related(
            'group', 'resort', 'course_type__category', 'course_template__course_type__category',
        ), pk=reservation_id)
        return Response({'code': 200, 'data': amendment_option_prices(
            group, reservation, request.user, field, booking_id, coach_id)})

    @action(detail=True,methods=['post'],url_path='amendment-confirm')
    def amendment_confirm(self,request,*args,**kwargs):
        from rest_framework.authentication import SessionAuthentication
        from .admin_permissions import can_negotiate_resort_difference
        from .order_amendment_commit import AmendmentConfirmInput, amendment_summary, confirm_order_amendment
        from .order_amendments import require_amendment_fee_permissions
        SessionAuthentication().enforce_csrf(request)
        require_amendment_fee_permissions(request, request.data)
        serializer=AmendmentConfirmInput(data=request.data);serializer.is_valid(raise_exception=True)
        from .order_amendment_coach_conflicts import AmendmentCoachConflict, log_blocked_coaches
        try:
            row,duplicate=confirm_order_amendment(
                request, kwargs['pk'], serializer.validated_data, self.get_queryset(),
                lesson_fee_scope=self._covers_lesson_fee_templates,
            )
        except AmendmentCoachConflict as error:
            log_blocked_coaches(phase='confirm', actor_id=request.user.pk, order_id=kwargs['pk'], blocked=[error.blocked_coach])
            raise
        from booking.amendment_notifications import deliver_amendment_notice
        deliver_amendment_notice(row)
        from .fee_backfill_mask import can_view_fee_backfill
        result = amendment_summary(row, duplicate, can_view_fee_backfill(request.user, request.tenant),
            include_equipment_coverage=can_negotiate_resort_difference(request.user, request.tenant))
        result['order'] = self.retrieve(request, *args, **kwargs).data['data']
        return Response({'code':200,'msg':'訂單修改已保存；差額另行處理，尚未收款或退款','data':result},status=200 if duplicate else 201)

    @action(detail=True, methods=['post'], url_path='partial-cancellation-quote')
    def partial_cancellation_quote(self, request, *args, **kwargs):
        from rest_framework.authentication import SessionAuthentication
        from .order_partial_cancellation import PartialCancellationQuoteInput, quote_partial_cancellation

        SessionAuthentication().enforce_csrf(request)
        group = self.get_object()
        form = PartialCancellationQuoteInput(data=request.data)
        form.is_valid(raise_exception=True)
        return Response({'code': 200, 'data': quote_partial_cancellation(group, form.validated_data, request.user)})

    @action(detail=True, methods=['post'], url_path='partial-cancellation-confirm')
    def partial_cancellation_confirm(self, request, *args, **kwargs):
        from rest_framework.authentication import SessionAuthentication
        from booking.amendment_notifications import deliver_amendment_notice
        from .order_amendment_commit import amendment_summary
        from .order_partial_cancellation import PartialCancellationConfirmInput, confirm_partial_cancellation

        SessionAuthentication().enforce_csrf(request)
        form = PartialCancellationConfirmInput(data=request.data)
        form.is_valid(raise_exception=True)
        row, duplicate = confirm_partial_cancellation(request, kwargs['pk'], form.validated_data, self.get_queryset())
        deliver_amendment_notice(row)
        return Response({'code': 200, 'data': amendment_summary(row, duplicate)}, status=200 if duplicate else 201)

    def _is_campus_manager(self):
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        return bool(profile and profile.role == 'campus_manager')

    def _campus_manager_lesson_range(self):
        if self._is_campus_manager():
            today = timezone.localdate()
            return today, today + timedelta(days=10)
        return None

    def _is_campus_order_viewer(self):
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        return bool(profile and profile.role in ('campus_manager', 'campus_principal'))

    def get_serializer_class(self):
        return CampusManagerOrderSerializer if self._is_campus_order_viewer() else OrderAdminSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self._is_campus_order_viewer() and (
            request.method not in SAFE_METHODS or self.action not in ('list', 'retrieve')
        ):
            raise PermissionDenied('校區人員只能查看所屬校區訂單摘要')

    def _order_scope(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return ReservationGroup.objects.none()
        qs = ReservationGroup.objects.live().filter(client=tenant)
        # Headquarters' "all campuses" order history includes disabled campuses.
        # New orders and campus staff access still use active-campus scope.
        all_headquarters_history = (
            getattr(self.request, 'can_view_all_campuses', False)
            and getattr(self.request, 'selected_campus_id', None) is None
        )
        if _campus_ids(self.request) and not all_headquarters_history:
            qs = qs.filter(campus_id__in=_campus_ids(self.request))
        manager_range = self._campus_manager_lesson_range()
        if manager_range:
            upcoming = Booking.objects.live().filter(date__range=manager_range)
            qs = qs.filter(pk__in=upcoming.values('reservation__group_id'))
        return qs

    def get_queryset(self):
        qs = self._order_scope()
        if self.action == 'list' and self.request.query_params.get('include_test') != '1':
            qs = exclude_test_orders(qs)
        if self.action == 'list':
            # 列表依有效訂購日期（補過原始訂購日期的舊單排在實際下單時間）排序；pk 當同時間的穩定次序。
            qs = with_effective_ordered_at(qs).order_by('-effective_ordered_at_value', '-pk')
        else:
            qs = qs.order_by('-created_at')
        qs = qs.select_related('user', 'campus').prefetch_related(
            Prefetch(
                'reservations',
                queryset=Reservation.objects.live().select_related(
                    'resort',
                    'course_type__category',
                    'course_template__course_type__category',
                    'preferred_coach',
                    'shared_course_class',
                    'equipment_assistance_time_slot',
                ).prefetch_related('bookings', 'members', 'rejected_coaches'),
                to_attr='live_order_reservations' if self.action in ('list', 'retrieve', 'restore_designated_coach') else None,
            ),
            Prefetch('payments', queryset=Payment.objects.live().order_by('-created_at', '-pk').annotate(
                unrejected_transfer_report=Case(When(UNREJECTED_TRANSFER_REPORT, then=True), default=False),
            ), to_attr='payments_by_recency'),
        )

        # 伺服端搜尋與過濾(分頁後前端只看得到當前頁,所以搜尋一定要在後端做)
        params = self.request.query_params

        search = (params.get('search') or '').strip()
        if search:
            # SN 是序列化器算出來的虛擬欄位(YYYYMMDD-NNNN),DB 無法直接查
            # 完整比對新格式、舊 SL 格式或純數字，避免把聯絡人電話尾碼當成訂單 ID。
            import re
            order_id_match = re.fullmatch(r'(?:\d{8}-|SL-\d{8}-)?(\d+)', search)
            if self._is_campus_order_viewer():
                search_q = (
                    Q(order_number__icontains=search)
                    | Q(user__first_name__icontains=search)
                    | Q(user__isnull=True, name__icontains=search)
                )
            else:
                members = MemberDetail.objects.live().filter(reservation__group_id=OuterRef('pk')).alias(
                    participant_name=Concat('user__first_name', Value(' '), 'user__last_name'),
                ).filter(
                    Q(insurance_data__full_name__icontains=search)
                    | Q(participant_name__icontains=search)
                    | Q(user__username__icontains=search, user__first_name='', user__last_name='')
                    | Q(learner__name__icontains=search, learner__client=self.request.tenant,
                        learner__owner_id=Coalesce('guardian_id', 'user_id'))
                )
                legacy_contacts = Payment.objects.live().filter(reservation_group_id=OuterRef('pk')).filter(
                    Q(DataJSON__contact__name__icontains=search)
                    | Q(DataJSON__contact__email__icontains=search)
                    | Q(DataJSON__contact__phone__icontains=search)
                )
                qs = qs.alias(orderer_name=Concat('user__first_name', Value(' '), 'user__last_name'))
                search_q = (
                    Q(order_number__icontains=search)
                    | Q(user__username__icontains=search)
                    | Q(user__first_name__icontains=search)
                    | Q(user__last_name__icontains=search)
                    | Q(orderer_name__icontains=search)
                    | Q(user__email__icontains=search)
                    | Q(name__icontains=search)
                    | Q(booking_contact__name__icontains=search)
                    | Q(booking_contact__email__icontains=search)
                    | Q(booking_contact__phone__icontains=search)
                    | (Q(booking_contact={}) & Exists(legacy_contacts))
                    | Exists(members)
                )
                if self.action in ('list', 'export') and re.fullmatch(r'[0-9]{5}', search):
                    latest_bank_account = Payment.objects.live().filter(reservation_group_id=OuterRef('pk')).order_by(
                        '-created_at', '-pk',
                    ).values('bank_account')[:1]
                    qs = qs.alias(order_bank_account=Subquery(latest_bank_account))
                    search_q |= Q(order_bank_account=search)
                if len(search) >= 3:
                    # 原匯入訂單編號（匯入檔 B 欄）存在付款 DataJSON，精確比對以免短字串誤撈。
                    # 原值可能是客人電話或信箱，與其他付款／聯絡資料一樣不開放校區人員搜尋。
                    search_q |= Exists(Payment.objects.live().filter(
                        reservation_group_id=OuterRef('pk'), DataJSON__source_order_number=search,
                    ))
            if order_id_match:
                try:
                    search_q |= Q(id=int(order_id_match.group(1)))
                except ValueError:
                    pass
            qs = qs.filter(search_q)

        discount_code = (params.get('discount_code') or '').strip()
        if discount_code and self.action == 'list' and not self._is_campus_order_viewer():
            discounted = Reservation.objects.live().filter(group_id=OuterRef('pk')).filter(
                Q(discount_code__iexact=discount_code)
                | Q(discount_code__istartswith=f'{discount_code}, ')
                | Q(discount_code__iendswith=f', {discount_code}')
                | Q(discount_code__icontains=f', {discount_code}, ')
            )
            qs = qs.filter(Exists(discounted))

        status_filter = (params.get('status') or '').strip()
        if status_filter and not self._is_campus_order_viewer():
            qs = qs.filter(pk__in=Reservation.objects.live().filter(status=status_filter).values('group_id'))

        manual_filter = params.get('manual_non_designated')
        if manual_filter not in (None, '', '0', '1'):
            raise ValidationError({'msg': '人工排定篩選須為 0 或 1'})
        if manual_filter == '1' and not self._is_campus_order_viewer():
            from .order_bulk_reschedule import manual_non_designated_orders
            qs = qs.filter(manual_non_designated_orders())

        payment_filter = (params.get('payment_status') or '').strip()
        if payment_filter and not self._is_campus_order_viewer():
            if payment_filter == 'topup_due':
                from booking.amendment_workflow import filter_unreported_topups
                qs = filter_unreported_topups(qs)
            else:
                qs = qs.filter(payments__is_deleted=False, payments__status=payment_filter).distinct()

        balance_filter = params.get('balance_status')
        if (balance_filter and self.action == 'list' and params.get('workflow') == 'payments'
                and not self._is_campus_order_viewer() and order_refund_charge_enabled(self.request.tenant)):
            from booking.amendment_workflow import workflow_filter
            qs = qs.filter(pk__in=workflow_filter(balance_filter).values('group_id'))

        return qs

    def list(self, request, *args, **kwargs):
        qs = self.filter_queryset(self.get_queryset())

        from .order_export import filter_orders_by_date, order_date_range

        basis, date_range = order_date_range(request.query_params)
        unassigned = request.query_params.get('unassigned_coach', '0')
        if unassigned not in ('0', '1'):
            raise ValidationError({'msg': '未指派教練篩選須為 0 或 1'})
        qs = filter_orders_by_date(
            qs, basis, date_range, unassigned_coach=unassigned == '1',
            visible_lesson_range=self._campus_manager_lesson_range(),
        )

        try:
            page = max(int(request.query_params.get('page', 1)), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(max(int(request.query_params.get('page_size', 10)), 1), 100)
        except (TypeError, ValueError):
            page_size = 10

        total = qs.count()
        total_pages = (total + page_size - 1) // page_size if total else 0
        if total_pages and page > total_pages:
            page = total_pages
        if not total_pages:
            page = 1
        start = (page - 1) * page_size
        items = qs[start:start + page_size]

        serializer = self.get_serializer(items, many=True)
        return Response({
            'code': 200, 'msg': 'OK',
            'data': {
                'list': serializer.data,
                'total': total,
                'page': page,
                'page_size': page_size,
                'total_pages': total_pages,
            },
        })

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        from django.middleware.csrf import get_token
        get_token(request._request)  # Issue the same-origin token used by QR uploads/removal.
        context = self.get_serializer_context()
        context['order_detail'] = True
        is_campus_viewer = self._is_campus_order_viewer()
        can_edit_scheduling = not is_campus_viewer and user_has_admin_permission(request.user, 'order_edit', request.tenant)
        context['can_edit_scheduling'] = can_edit_scheduling
        if not is_campus_viewer:
            coaches = Coach.objects.filter(client=instance.client_id)
            if not request.can_view_all_campuses:
                coaches = coaches.filter(campuses__id__in=_campus_ids(request)).distinct()
            context['candidate_coaches'] = coaches.order_by('name', 'pk')
        serializer = self.get_serializer(
            instance,
            context=context,
        )
        detail = serializer.data
        if not is_campus_viewer:
            detail['campus_code'] = instance.campus.code if instance.campus_id else ''
            detail['manual_payment_posting_date_mode'] = manual_payment_posting_date_mode(request.tenant)
            expiry = pending_expiry_source(instance, instance.latest_live_payment())
            if expiry:
                from booking.currency import settlement_summary
                detail['expired_course_recovery'] = {
                    'can_restore': self._can_restore_expired_order(request),
                    'payable': settlement_summary(instance, base_amount=recovery_base_amount(instance, expiry)),
                }
            if can_edit_scheduling:
                detail['can_schedule_unassigned'] = console_schedule_choices(instance, retry_saved_designation=True).exists()
            import_payment = instance.payments.live().filter(DataJSON__has_key='import_lesson_notes').first()
            if import_payment:
                detail['import_lesson_notes'] = import_payment.DataJSON['import_lesson_notes']
            can_check_test_status = (user_has_admin_permission(request.user, 'order_edit', request.tenant)
                                     and test_order_marking_enabled(request.tenant))
            detail['can_check_test_status'] = can_check_test_status
            detail['can_mark_test'] = can_check_test_status and _is_headquarters(request)
            detail['marketing_source_override'] = instance.marketing_source_override
            if (
                user_has_admin_permission(request.user, 'order_edit', request.tenant)
                and order_source_override_enabled(request.tenant)
            ):
                detail['marketing_source_options'] = _get_booking_form_options(request.tenant)['referral_source_options']
        detail.update(referral_fees.order_detail_fields(request, self._order_scope(), instance))
        if (not is_campus_viewer and not instance.is_test
                and user_has_admin_permission(request.user, 'order_payments', request.tenant)):
            detail['older_unrejected_transfer_reports'] = [
                {'id': payment.pk, 'bank_account': payment.bank_account, 'created_at': payment.created_at}
                for payment in instance.payments_by_recency[1:] if payment.unrejected_transfer_report
            ]
        return Response({'code': 200, 'msg': 'OK', 'data': detail})

    def _can_restore_expired_order(self, request):
        return _is_headquarters(request) and user_has_admin_permission(request.user, 'order_edit', request.tenant)

    @action(detail=True, methods=['post'], url_path=r'reservations/(?P<reservation_id>\d+)/restore-designated-coach')
    @transaction.atomic
    def restore_designated_coach(self, request, pk=None, reservation_id=None, **kwargs):
        from rest_framework.authentication import SessionAuthentication
        from booking.capacity import checkout_conflicts
        from booking.operations import PAYMENT_RECONCILIATION, record_order_revision, sync_group_payment_window
        from booking.split_history import was_manually_split
        from .split_coach_substitution import latest_substitution, original_designation, restore_split_updates, substitution_history

        SessionAuthentication().enforce_csrf(request)
        data = request.data
        if not isinstance(data, dict) or set(data) != {'coach_id'} or type(data['coach_id']) is not int:
            raise ValidationError({'msg': '請確認原指定教練'})

        Client.objects.select_for_update().get(pk=request.tenant.pk)
        group = get_object_or_404(self._order_scope().select_for_update(), pk=pk)
        reservation = get_object_or_404(group.reservations.live().select_for_update(), pk=reservation_id)
        bookings = list(reservation.bookings.live().select_for_update().order_by('pk'))
        split = bool(reservation.preferred_coach_id and was_manually_split(group))
        history = substitution_history(group) if split else []
        coach_id = reservation.preferred_coach_id
        if split:
            coach_id, _ = original_designation(reservation, latest_substitution(history, reservation, bookings))
        elif is_unassigned_designation(reservation):
            designation = deferred_import_designation(bookings, import_manual_assignments(group))
            coach_id = designation[0] if designation else None
        if not coach_id or coach_id != data['coach_id']:
            return Response({'code': 409, 'msg': '原指定教練已變更或無法確認，請重新核對訂單'}, status=409)

        slots = [slot for booking in bookings if (slot := booking_slot(booking))]
        lock_booking_resources(template_ids={slot.template.pk for slot in slots}, coach_ids={coach_id})
        coach = Coach.objects.filter(pk=coach_id, client_id=group.client_id).first()
        if coach is None:
            return Response({'code': 409, 'msg': '原指定教練不屬於此公司或已移除'}, status=409)
        payments = group.payments.live()
        locked_payments = list(payments.select_for_update().order_by('pk'))
        if not designated_restore_eligible(reservation, bookings):
            return Response({'code': 409, 'msg': '只有未開課且尚未排定的指定教練失敗課程可以指回原教練'}, status=409)
        payment = max(locked_payments, key=lambda row: (row.created_at, row.pk), default=None)
        if payment and (
            payment.status not in ('paid', 'unpaid')
            or (payment.status == 'unpaid' and (
                (payment.expires_at and payment.expires_at <= timezone.now())
                or payments.filter(PAYMENT_RECONCILIATION | Q(status='expired')).exists()
            ))
        ):
            return Response({'code': 409, 'msg': '付款保留期已結束或付款紀錄需核對，請先處理付款狀態'}, status=409)

        if split:
            response = self._save_order_changes(request, group, {
                'action': 'save', 'reservation_updates': restore_split_updates(group, reservation, coach_id, history),
                'substitution_version': group.revisions.order_by('-version').values_list('version', flat=True).first(),
            })
            if response.status_code == 200:
                response = self.retrieve(request, pk=pk)
                response.data['msg'] = ('已指回原指定教練，等待教練接受'
                                        if coach.availability_status == 'passive' else '已指回原指定教練')
            return response

        candidate = designated_coach_assignment(reservation, bookings, coach)
        if candidate.reason_slots:
            return Response(manual_assignment_failure(reservation, candidate.reason_slots, status=409), status=409)
        conflicts = checkout_conflicts(slots, exclude_reservation_ids=[reservation.pk], include_support=True)
        if conflicts:
            return Response(slot_conflict_response(conflicts), status=409)

        reservation.preferred_coach = coach
        reservation.status = 'pending_coach_confirmation' if coach.availability_status == 'passive' else 'manually_assigned'
        reservation.assignment_unpublished_until = None
        reservation.save(
            update_fields=['preferred_coach', 'status', 'assignment_unpublished_until'], recalculate_fees=False,
        )
        reservation.bookings.live().update(is_scheduled=True)
        sync_pending_assessment_coach(reservation)
        if not group.is_test and (payment is None or (payment.status == 'unpaid' and payment.expires_at is None)):
            sync_group_payment_window(group)
        message = '已指回原指定教練'
        record_order_revision(group, user=request.user, change_type='modify', reason=message)
        response = self.retrieve(request, pk=pk)
        response.data['msg'] = message
        return response

    @action(detail=True, methods=['get', 'post'], url_path='restore-expired')
    @transaction.atomic
    def restore_expired(self, request, *args, **kwargs):
        from rest_framework.authentication import SessionAuthentication

        if not self._can_restore_expired_order(request):
            raise PermissionDenied('只有具備修改與排課權限的總部管理員可復原逾期取消訂單')
        if request.method == 'GET':
            return Response({'code': 200, 'data': preview_recovery(self.get_object(), request.user)})

        SessionAuthentication().enforce_csrf(request)
        data = request.data
        if (not isinstance(data, dict) or set(data) - {'quote_token', 'legacy_verified'}
                or not isinstance(data.get('quote_token'), str) or not 0 < len(data['quote_token']) <= 2000
                or type(data.get('legacy_verified', False)) is not bool):
            raise ValidationError('請先取得復原預覽，再確認復原。')
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        group = get_object_or_404(self._order_scope().select_for_update(), pk=kwargs['pk'])
        result = restore_order(group, request.user, data['quote_token'], legacy_verified=data.get('legacy_verified', False))
        message = '此訂單的逾期課程已復原' if result.get('already_restored') else '已復原逾期取消的課程'
        return Response({'code': 200, 'msg': message, 'data': result})

    @action(detail=True, methods=['post'], url_path='test-status')
    @transaction.atomic
    def test_status(self, request, *args, **kwargs):
        from rest_framework.authentication import SessionAuthentication

        SessionAuthentication().enforce_csrf(request)
        is_headquarters = _is_headquarters(request)
        tenant = Client.objects.select_for_update().get(pk=request.tenant.pk)
        if not test_order_marking_enabled(tenant):
            raise PermissionDenied('此學校已停用測試訂單標記')
        data = request.data
        if (not isinstance(data, dict) or set(data) - {'is_test', 'reason', 'acknowledged_reasons'}
                or not {'is_test', 'reason'} <= set(data)
                or type(data['is_test']) is not bool or not isinstance(data['reason'], str)
                or len(data['reason'].strip()) > 1000 or (is_headquarters and not data['reason'].strip())):
            raise ValidationError({'msg': '請指定測試狀態，並填寫 1 至 1000 字的原因'})
        acknowledged_reasons = data.get('acknowledged_reasons')
        can_override = is_headquarters and test_order_financial_override_enabled(tenant)
        if 'acknowledged_reasons' in data:
            if not can_override:
                raise PermissionDenied('目前無權覆寫已有帳務的測試標記')
            if (not data['is_test'] or not isinstance(acknowledged_reasons, list) or not acknowledged_reasons
                    or not all(isinstance(code, str) for code in acknowledged_reasons)
                    or len(set(acknowledged_reasons)) != len(acknowledged_reasons)):
                raise ValidationError({'msg': '請確認要覆寫的帳務阻擋項目'})
        scoped = self.get_object()
        group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=scoped.pk, client=tenant)
        try:
            if not is_headquarters:
                if data['is_test'] and not group.is_test:
                    reasons = financial_history_reasons(group)
                    if reasons:
                        raise FinancialHistoryTestOrderError(reasons)
                raise PermissionDenied('只有具修改與排課權限的總部管理員可以變更測試標記')
            set_order_test_status(group, is_test=data['is_test'], actor=request.user, reason=data['reason'].strip(),
                                  acknowledged_reasons=acknowledged_reasons)
        except InsuranceLedgerTestOrderError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        except FinancialHistoryTestOrderError as exc:
            return Response({'code': 409, 'msg': str(exc), 'detail': str(exc), 'reasons': exc.reasons,
                             'can_override': can_override and bool(exc.reasons)}, status=409)
        except ValueError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        msg = '已標記為測試訂單' if group.is_test else '已取消測試標記'
        return Response({'code': 200, 'msg': msg, 'data': {'is_test': group.is_test}})

    @action(detail=True, methods=['put'], url_path='marketing-source')
    @transaction.atomic
    def marketing_source(self, request, *args, **kwargs):
        from rest_framework.authentication import SessionAuthentication

        SessionAuthentication().enforce_csrf(request)
        tenant = Client.objects.select_for_update().get(pk=request.tenant.pk)
        scoped_orders = self.filter_queryset(self.get_queryset()).select_related(None).prefetch_related(None)
        group = get_object_or_404(scoped_orders.select_for_update(), pk=kwargs['pk'])
        self.check_object_permissions(request, group)
        if not order_source_override_enabled(tenant):
            raise PermissionDenied('此租戶已停用客人來源補登')
        if not isinstance(request.data, dict) or set(request.data) != {'marketing_source_override'}:
            return Response({'code': 400, 'msg': '請指定要儲存的客人來源'}, status=400)
        value = request.data['marketing_source_override']
        if value is not None and (
            not isinstance(value, str)
            or value not in _get_booking_form_options(tenant)['referral_source_options']
        ):
            return Response({'code': 400, 'msg': '請從此租戶的客人來源選項選擇'}, status=400)

        old_value = group.marketing_source_override
        if old_value != value:
            group.marketing_source_override = value
            group.save(update_fields=['marketing_source_override'])
            LogEntry.objects.create(
                user=request.user,
                content_type=ContentType.objects.get_for_model(ReservationGroup),
                object_id=str(group.pk),
                object_repr=f'訂單 {group.order_number or group.pk}',
                action_flag=CHANGE,
                change_message=json.dumps({
                    'field': 'marketing_source_override', 'old': old_value, 'new': value,
                }, ensure_ascii=False),
            )
        return Response({'code': 200, 'msg': '客人來源已儲存', 'data': {'marketing_source_override': value}})

    @action(detail=True, methods=['get', 'put'], url_path='referral')
    def referral(self, request, *args, **kwargs):
        from django.middleware.csrf import get_token
        from rest_framework.authentication import SessionAuthentication

        if not referral_fees.can_manage_referrals(request):
            raise PermissionDenied('只有具教練現金介紹費權限的總部人員可以操作。')
        scope = self._order_scope()
        if request.method == 'GET':
            get_token(request._request)
            group = get_object_or_404(scope, pk=kwargs['pk'])
            return Response({'code': 200, 'data': referral_fees.order_referral_data(scope, group, include_candidates=True)})

        SessionAuthentication().enforce_csrf(request)
        if (not isinstance(request.data, dict) or set(request.data) != {'referral_user_id', 'reason'}
                or type(request.data['referral_user_id']) not in (int, type(None))
                or not isinstance(request.data['reason'], str)):
            return Response({'code': 400, 'msg': '請指定介紹人並填寫補登原因。'}, status=400)
        serializer = referral_fees.ReferralChangeInput(data=request.data)
        if not serializer.is_valid():
            return Response({'code': 400, 'msg': '請選擇介紹人並填寫 500 字以內的原因。'}, status=400)
        try:
            group = referral_fees.change_referrer(scope, request.tenant, kwargs['pk'], request.user,
                                                   serializer.validated_data['referral_user_id'], serializer.validated_data['reason'])
        except ValueError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        return Response({'code': 200, 'msg': '介紹人已儲存', 'data': referral_fees.order_referral_data(scope, group)})

    @action(detail=False, methods=['get'], url_path='referral-fees')
    def referral_report(self, request, *args, **kwargs):
        if not referral_fees.can_manage_referrals(request):
            raise PermissionDenied('只有具教練現金介紹費權限的總部人員可以查詢。')
        from itertools import islice

        filters = referral_fees.ReferralFilters(data=request.query_params)
        filters.is_valid(raise_exception=True)
        scope = self._order_scope()
        export = request.query_params.get('export') == 'csv'
        criteria = dict(filters.validated_data)
        if export:
            criteria.pop('before', None)
            return referral_fees.referral_csv(referral_fees.report_rows(scope, request.tenant, criteria))
        rows = referral_fees.report_rows(scope, request.tenant, criteria)
        try:
            records = list(islice(rows, 51))
        finally:
            rows.close()
        return Response({'code': 200, 'data': {
            'list': records[:50], 'next_before': records[49]['order_id'] if len(records) > 50 else None,
            'options': referral_fees.report_options(scope, request.tenant, request),
        }}, headers={'Cache-Control': 'no-store'})

    @action(detail=False, methods=['get'], url_path='export')
    def export(self, request, *args, **kwargs):
        from .order_export import export_orders

        _require_headquarters(request)
        return export_orders(self.filter_queryset(self.get_queryset()), request.query_params)

    @action(detail=False, methods=['get'], url_path='monthly-report')
    def monthly_report(self, request, *args, **kwargs):
        from .order_export import monthly_report, monthly_report_xlsx

        _require_headquarters(request)
        # 只用租戶／校區範圍，不套訂單列表的 search／payment_status 等篩選（那些會 JOIN 造成重複加總）。
        report = monthly_report(self._order_scope(), request.query_params)
        file_format = request.query_params.get('export', 'json')
        if file_format == 'xlsx':
            return monthly_report_xlsx(report)
        if file_format != 'json':
            raise ValidationError({'msg': '檔案格式須為 json 或 xlsx'})
        return Response({'code': 200, 'data': report}, headers={'Cache-Control': 'private, no-store'})

    @action(detail=True, methods=['get'], url_path='payment-link')
    def payment_link(self, request, *args, **kwargs):
        """Let headquarters reissue a guest's expiring payment link."""
        _require_headquarters(request)
        group = self.get_object()
        if group.user_id:
            return Response({'code': 400, 'msg': '會員訂單請由本人登入會員專區付款'}, status=400)
        payment = group.payments.live().order_by('-created_at').first()
        if not payment or payment.status not in ('unpaid', 'pending'):
            return Response({'code': 400, 'msg': '此訂單目前不需要付款連結'}, status=400)
        if not group.reservations.live().exclude(status__in=('cancelled', 'deleted')).exists():
            return Response({'code': 400, 'msg': '此訂單已沒有可付款的課程'}, status=400)
        from booking.api_views import get_group_payment_hold
        hold_message, _ = get_group_payment_hold(group)
        if hold_message:
            return Response({'code': 400, 'msg': hold_message}, status=400)
        return Response({'code': 200, 'data': {
            'path': payment_url_for_group(f'/{request.tenant.internal_code}/payment', group),
            'valid_days': PAYMENT_LINK_MAX_AGE // (24 * 60 * 60),
        }})

    @action(detail=True, methods=['post'], url_path='complete-course')
    def complete_course(self, request, *args, **kwargs):
        group = self.get_object()
        return _complete_course_response(request, group.pk, request.data.get('reservation_id'))

    @staticmethod
    def _correction_campus_ids(request):
        """Campuses the operator manages, ignoring the X-Campus-ID view filter (same tenant, active only)."""
        accessible, can_view_all = _campus_scope_for_user(request.user, request.tenant)
        if can_view_all:  # a resort that also belongs to a paused campus must not block an all-campus operator
            return set(Campus.objects.filter(client=request.tenant).values_list('id', flat=True))
        return set(accessible.values_list('id', flat=True))

    @action(detail=True, methods=['get', 'post'], url_path='correct-course-resort')
    def correct_course_resort(self, request, *args, **kwargs):
        """List (GET/HEAD) or apply (POST only) the actual-resort correction for one completed lesson group."""
        from django.middleware.csrf import get_token
        from rest_framework.authentication import SessionAuthentication
        if request.method in ('GET', 'HEAD'):
            get_token(request._request)
            group = self.get_object()
            reservation = group.reservations.live().filter(pk=request.query_params.get('reservation_id') or 0).first()
            if reservation is None:
                return Response({'code': 404, 'msg': '此訂單沒有這門課程'}, status=404)
            blocked = completed_resort_block_reason(group)
            if blocked:
                return Response({'code': 200, 'data': {'resorts': [], 'blocked_reason': blocked}})
            accessible = self._correction_campus_ids(request)
            return Response({'code': 200, 'data': {'resorts': [
                {'id': resort.pk, 'name': resort.display_name,
                 'campus_names': [campus.name for campus in resort.campuses.all()]}
                for resort in completed_resort_options(group, reservation, accessible).prefetch_related('campuses')
            ]}})
        if request.method != 'POST':
            raise MethodNotAllowed(request.method)
        SessionAuthentication().enforce_csrf(request)
        group = self.get_object()
        try:
            result = correct_completed_resort(
                group.pk, request.data.get('reservation_id'), request.data.get('resort_id'),
                tenant=request.tenant, actor=request.user, reason=request.data.get('reason'),
                accessible_campus_ids=self._correction_campus_ids(request),
            )
        except CourseCompletionError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        if result is None:
            return Response({'code': 404, 'msg': '此訂單沒有這門課程'}, status=404)
        resort, message = result
        return Response({'code': 200, 'msg': message, 'data': {
            'reservation_id': int(request.data.get('reservation_id')),
            'resort': {'id': resort.pk, 'name': resort.display_name},
        }})

    @action(detail=True, methods=['get'], url_path='refund-preview')
    def refund_preview(self, request, *args, **kwargs):
        from booking.operations import admin_cancellation_preview
        return Response({'code': 200, 'msg': 'OK', 'data': admin_cancellation_preview(self.get_object())})

    @action(detail=True, methods=['post'], url_path='cancel')
    @transaction.atomic
    def cancel_order(self, request, *args, **kwargs):
        from booking.operations import admin_cancellation_mode, cancel_unpaid_order, request_cancellation
        from rest_framework.authentication import SessionAuthentication
        SessionAuthentication().enforce_csrf(request)
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        group = self.get_object()
        group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=group.pk)
        if not self.get_queryset().filter(pk=group.pk).exists():
            raise NotFound('找不到這張訂單')
        reason = request.data.get('reason')
        if not isinstance(reason, str) or reason not in dict(CancellationRequest.REASON_CHOICES):
            return Response({'code': 400, 'msg': '請選擇取消原因'}, status=400)
        mode = admin_cancellation_mode(group)
        if mode == 'reconcile':
            return Response({'code': 409, 'msg': '請先核對匯款、金流或補款紀錄，再取消訂單'}, status=409)
        expected_mode = request.data.get('cancellation_mode')
        if expected_mode is not None and expected_mode != mode:
            return Response({'code': 409, 'msg': '付款狀態已變更，請重新確認取消方式'}, status=409)
        try:
            if mode == 'direct':
                cancel_unpaid_order(group, reason=reason, reason_note=request.data.get('reason_note', ''), user=request.user)
                return Response({'code': 200, 'msg': '未付款訂單已取消，教練時段已釋出', 'data': None})
            cancellation = request_cancellation(
                group,
                reason=reason,
                reason_note=request.data.get('reason_note', ''),
                bank=request.data.get('refund_bank'),
                user=request.user,
                selected_rule_days_before=request.data.get('selected_rule_days_before'),
                manual_refund_amount=request.data.get('manual_refund_amount'),
                currency=request.data.get('currency'),expected_refund_amount=request.data.get('expected_refund_amount'),
            )
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        return Response({'code': 200, 'msg': '取消申請已建立', 'data': CancellationRequestAdminSerializer(cancellation).data})

    @action(detail=True, methods=['get'], url_path='revisions')
    def revision_history(self, request, *args, **kwargs):
        revisions = self.get_object().revisions.select_related('created_by', 'amendment').all()
        return wrap_list(revisions, OrderRevisionAdminSerializer, request)

    @action(detail=True, methods=['post'], url_path='class-group-link')
    @transaction.atomic
    def class_group_link(self, request, *args, **kwargs):
        from booking.operations import validate_class_group_url, schedule_group_notifications
        group = self.get_object()
        if 'line_group_url' not in request.data:
            return Response({'code': 400, 'msg': '缺少群組連結欄位'}, status=400)
        try:
            value = validate_class_group_url(request.data['line_group_url'])
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        group.line_group_url = value
        group.save(update_fields=['line_group_url'])
        if not value and not group.line_group_qr:
            NotificationDelivery.objects.filter(group=group, template__event='line_group', status='scheduled').update(status='cancelled')
        if (value or group.line_group_qr) and group.payments.live().filter(status='paid').exists():
            schedule_group_notifications(group, 'line_group')
        return Response({'code': 200, 'msg': '上課群組連結已儲存' if value else '上課群組連結已移除'})

    @action(detail=True, methods=['post', 'delete'], url_path='class-group-qr')
    def class_group_qr(self, request, *args, **kwargs):
        from rest_framework.authentication import SessionAuthentication
        SessionAuthentication().enforce_csrf(request)
        from booking.class_group_qr import replace_group_qr, group_qr_url
        group = self.get_object()
        upload = request.FILES.get('file') if request.method == 'POST' else None
        if request.method == 'POST' and not upload:
            return Response({'code': 400, 'msg': '請選擇群組 QR 碼圖片'}, status=400)
        try:
            saved = replace_group_qr(group, upload)
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        return Response({'code': 200, 'msg': '群組 QR 碼已更新' if upload else '群組 QR 碼已移除',
                         'data': {'line_group_qr_url': group_qr_url(saved)}})

    @action(detail=True, methods=['post'], url_path=r'payments/(?P<payment_id>\d+)/reject-transfer-report')
    @transaction.atomic
    def reject_transfer_report(self, request, pk=None, payment_id=None, **kwargs):
        from rest_framework.authentication import SessionAuthentication
        from booking.models import OrderLoyalty
        from booking.operations import record_order_revision

        SessionAuthentication().enforce_csrf(request)
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        order = self.get_object()
        group = get_object_or_404(self._order_scope().select_for_update(), pk=order.pk)
        payments = group.payments.live()
        payment = get_object_or_404(payments.select_for_update(), pk=payment_id)
        if group.is_test:
            return Response({'code': 409, 'msg': '測試訂單不能變更正式付款紀錄'}, status=409)
        if not payments.filter(UNREJECTED_TRANSFER_REPORT, pk=payment.pk).exists():
            return Response({'code': 409, 'msg': '此筆匯款回報已不可駁回，請重新載入核對'}, status=409)
        if group.reservations.live().filter(shared_course_class__status='collecting').exists():
            return Response({'code': 400, 'msg': '團體班仍在湊班中，成班後才能修改付款狀態'}, status=400)
        if payment.pk == group.latest_live_payment().pk and OrderLoyalty.objects.filter(
            group=group, paid_base__isnull=False,
        ).exists():
            return Response({'code': 400, 'msg': '此訂單已結算會員紅利，請使用正式退款流程核對'}, status=400)

        payment.status = 'unpaid'
        payment.DataJSON = transfer_report_rejection_data(payment, request.user)
        payment.save(update_fields=['status', 'DataJSON', 'updated_at'])
        record_order_revision(group, user=request.user, reason=f'駁回匯款回報（付款紀錄 #{payment.pk}）')
        return Response({'code': 200, 'msg': '已駁回所選匯款回報'})

    @collect_scheduling_metrics
    @transaction.atomic
    def update(self, request, *args, **kwargs):
        """
        編輯訂單：指派/變更教練、更新付款狀態
        Body: {
            "action": "save" | "schedule",  // save=只儲存, schedule=儲存後觸發 AI 排課
            "payment_status": "paid" | "pending" | "unpaid" | ...,  (optional)
            "bank_posted_date": "YYYY-MM-DD" | null,  // only with payment_status=paid
            "reservation_updates": [
                {"reservation_id": 1, "coach_id": 5},   // null 表示移除教練
                {"reservation_id": 2, "coach_id": null},
            ]
        }
        """
        # Use the same lock order as versioned amendments: tenant, then order.
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        instance = self.get_object()
        instance = get_object_or_404(self.get_queryset().select_for_update(),pk=instance.pk)
        return self._save_order_changes(request, instance, request.data)

    def _save_order_changes(self, request, instance, data):
        action = data.get('action', 'save')
        payment_status = data.get('payment_status')
        reject_transfer = data.get('reject_transfer_report') is True
        posting_date_supplied = 'bank_posted_date' in data
        reservation_updates = data.get('reservation_updates', []) or []
        booking_updates = data.get('booking_updates', []) or []
        permissions = set(get_user_admin_permissions(request.user, request.tenant))
        if (payment_status or posting_date_supplied or reject_transfer) and 'order_payments' not in permissions:
            raise PermissionDenied('需要對帳與差額權限')
        if reject_transfer:
            from rest_framework.authentication import SessionAuthentication
            SessionAuthentication().enforce_csrf(request)
        if payment_status == 'refunded' and 'order_refunds' not in permissions:
            raise PermissionDenied('需要取消與退款權限')
        if (reservation_updates or booking_updates or action == 'schedule' or not payment_status) and 'order_edit' not in permissions:
            raise PermissionDenied('需要修改與排課權限')

        if action not in ('save', 'schedule'):
            return Response({'code': 400, 'msg': '不支援的訂單操作'}, status=400)
        if payment_status and payment_status not in dict(Payment.STATUS_CHOICES):
            return Response({'code': 400, 'msg': '無效的付款狀態'}, status=400)
        if instance.is_test and (payment_status or posting_date_supplied):
            return Response({'code': 409, 'msg': '測試訂單不能變更正式付款紀錄'}, status=409)
        if posting_date_supplied and payment_status != 'paid':
            return Response({'code': 400, 'msg': '請將付款狀態設為已付款，才能儲存入帳日期'}, status=400)

        payment_change = ManualPaymentStatusChange(
            instance, user=request.user, tenant=request.tenant, payment_status=payment_status, data=data,
            reject_transfer=reject_transfer,
        )
        error = payment_change.validate()
        if error is not None:
            return error
        recovery_hint = payment_change.recovery_hint
        if not isinstance(reservation_updates, list) or not isinstance(booking_updates, list):
            return Response({'code': 400, 'msg': '訂單變更格式錯誤'}, status=400)

        # 1. 先驗證課程變更，避免不合法時段或教練讓付款狀態先被儲存
        booking_changes = []
        for upd in booking_updates:
            if not isinstance(upd, dict):
                return Response({'code': 400, 'msg': '課程變更格式錯誤'}, status=400)
            booking_id = upd.get('booking_id')
            if not booking_id:
                return Response({'code': 400, 'msg': '缺少課程編號'}, status=400)
            try:
                booking = Booking.objects.live().select_related('reservation').get(
                    pk=booking_id,
                    reservation__group=instance,
                )
            except Booking.DoesNotExist:
                return Response({'code': 400, 'msg': '找不到這張訂單的課程'}, status=400)

            try:
                new_date = self._parse_booking_date(upd.get('date'), booking.date)
                new_start_time = self._parse_booking_time(upd.get('start_time'), booking.start_time)
                new_end_time = self._parse_booking_time(upd.get('end_time'), booking.end_time)
            except ValueError as exc:
                return Response({'code': 400, 'msg': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            if new_end_time <= new_start_time:
                return Response({'code': 400, 'msg': '課程結束時間必須晚於開始時間'}, status=status.HTTP_400_BAD_REQUEST)

            if booking.date != new_date or booking.start_time != new_start_time or booking.end_time != new_end_time:
                reservation = booking.reservation
                if reservation.shared_course_class_id:
                    return Response({
                        'code': 400,
                        'msg': '跨訂單團體班需整班調整，暫不可在單一訂單修改課程時段',
                    }, status=400)
                if reservation.status == 'completed':
                    return Response({'code': 400, 'msg': '課程已完課，不能直接變更時段；請先核對評量與薪資紀錄'}, status=400)
                if new_date != booking.date or (datetime.combine(new_date,new_end_time)-datetime.combine(new_date,new_start_time)) != (datetime.combine(booking.date,booking.end_time)-datetime.combine(booking.date,booking.start_time)):
                    return Response({'code':400,'msg':'變更日期或課程時長須使用「修改課程／人數與差額」，先核對後端價格再確認；原訂單未變更'},status=400)
                booking_changes.append({
                    'booking': booking,
                    'old_reservation_status': reservation.status,
                    'old_is_preferred_coach': reservation.is_preferred_coach,
                    'new_date': new_date,
                    'new_start_time': new_start_time,
                    'new_end_time': new_end_time,
                })

        # 2. 收集教練變更
        coach_changes = []
        coach_substitutions = {}
        if any(isinstance(row, dict) and 'substitution' in row for row in reservation_updates):
            if (action != 'save' or booking_updates or payment_status or posting_date_supplied or reject_transfer
                    or not all(isinstance(row, dict) and 'substitution' in row and type(row.get('coach_id')) is int
                               for row in reservation_updates)
                    or len({row['coach_id'] for row in reservation_updates}) != 1):
                return Response({'code': 400, 'msg': '請選同一位代班教練單獨儲存，不可同時修改付款、堂次或重新排課。'}, status=400)
        seen_reservations = set()
        for upd in reservation_updates:
            if not isinstance(upd, dict):
                return Response({'code': 400, 'msg': '教練變更格式錯誤'}, status=400)
            r_id = upd.get('reservation_id')
            new_coach_id = upd.get('coach_id')
            if not r_id:
                return Response({'code': 400, 'msg': '缺少預約編號'}, status=400)
            try:
                r_id = int(r_id)
            except (TypeError, ValueError):
                return Response({'code': 400, 'msg': '預約編號格式錯誤'}, status=400)
            if r_id in seen_reservations:
                return Response({'code': 400, 'msg': '同一組課程不能重複修改教練，請重新核對'}, status=400)
            seen_reservations.add(r_id)
            try:
                r = instance.reservations.live().get(pk=r_id)
            except Reservation.DoesNotExist:
                return Response({'code': 400, 'msg': '找不到這張訂單的預約'}, status=400)
            old_coach_id = r.preferred_coach_id
            coach_substitution = None
            if 'substitution' in upd:
                from .split_coach_substitution import prepare_substitution

                coach_substitution = prepare_substitution(instance, r, new_coach_id, upd['substitution'])
                coach_substitutions[r.pk] = coach_substitution
            if coach_substitution is not None or str(old_coach_id) != str(new_coach_id):
                if r.status in ('cancelled', 'deleted'):
                    return Response({'code': 400, 'msg': '課程已取消或刪除，不能重新指派教練'}, status=400)
                if r.shared_course_class_id:
                    return Response({
                        'code': 400,
                        'msg': '跨訂單團體班需整班調整，暫不可在單一訂單更換教練',
                    }, status=400)
                if r.status == 'completed':
                    return Response({'code': 400, 'msg': '課程已完課，不能直接更換教練；請先核對評量與薪資紀錄'}, status=400)
                coach_id = None
                if new_coach_id not in (None, ''):
                    try:
                        coach_id = int(new_coach_id)
                    except (TypeError, ValueError):
                        return Response({'code': 400, 'msg': '教練編號格式錯誤'}, status=400)
                if r.is_preferred_coach and coach_substitution is None:
                    designation = None
                    if action == 'save' and coach_id is not None and is_unassigned_designation(r):
                        designation = deferred_import_designation(r.bookings.live(), import_manual_assignments(instance))
                    if not designation or coach_id != designation[0]:
                        return Response({
                            'code': 400,
                            'msg': '此課程為客人指定教練，後台不可更換教練',
                        }, status=status.HTTP_400_BAD_REQUEST)
                if coach_id is not None and action == 'schedule':
                    coaches = Coach.objects.filter(pk=coach_id, client=instance.client).exclude(
                        availability_status='unavailable'
                    )
                    if instance.campus_id:
                        coaches = coaches.filter(campuses__id=instance.campus_id)
                    if r.resort_id:
                        coaches = coaches.filter(coachresort__resort_id=r.resort_id)
                    if not coaches.exists():
                        return Response({'code': 400, 'msg': '這位教練不能接此校區或雪場的課程'}, status=400)
                coach_changes.append({
                    'reservation': r,
                    'new_coach_id': coach_id,
                })

        if coach_substitutions:
            from .split_coach_substitution import substitution_notice_options, validate_substitution_batch

            validate_substitution_batch(instance, coach_substitutions, data.get('substitution_version'))
            notice_options = substitution_notice_options(data)

        if action == 'save':
            # A time-only manual edit of a locked course keeps its assigned
            # coach and goes through the same validation as an explicit change.
            changing_coach = {change['reservation'].pk for change in coach_changes}
            for change in booking_changes:
                reservation = change['booking'].reservation
                if (reservation.scheduling_locked and reservation.preferred_coach_id
                        and not reservation.is_preferred_coach and reservation.pk not in changing_coach):
                    coach_changes.append({'reservation': reservation, 'new_coach_id': reservation.preferred_coach_id})
                    changing_coach.add(reservation.pk)

        def save_payment_status():
            payment_change.save()

        def save_response(message):
            if recovery_hint:
                return Response({'code': 200, 'msg': f'{message}。逾期取消的課程須另行預覽並確認復原。',
                                 'restore_expired_courses': True})
            return Response({'code': 200, 'msg': message})

        if booking_changes:
            from booking.scheduler import ManualAssignmentReason, is_conflict, manual_assignment_occupancy
            from .order_scheduling import manual_assignment_failure

            by_booking = {change['booking'].pk: change for change in booking_changes}
            by_reservation = {change['reservation'].pk: change['new_coach_id'] for change in coach_changes}
            before_slots = defaultdict(set)
            after_slots = defaultdict(set)
            retained_coach_requests = []
            for booking in Booking.objects.live().filter(
                reservation_id__in={change['booking'].reservation_id for change in booking_changes},
            ).select_related('course_template', 'reservation__course_template'):
                slot = booking_slot(booking)
                before_slots[booking.reservation_id].add(slot)
                change = by_booking.get(booking.pk)
                if change:
                    new_interval = (change['new_date'], change['new_start_time'], change['new_end_time'])
                    if slot:
                        slot = Slot(slot.template, *new_interval, resort_id=slot.resort_id)
                    coach_id = booking.reservation.preferred_coach_id
                    reservation = booking.reservation
                    keeps_coach = reservation.is_preferred_coach or reservation.status not in BOOKING_EDIT_RESET_STATUSES
                    if coach_id and keeps_coach and booking.reservation_id not in by_reservation:
                        retained_coach_requests.append((booking, new_interval, coach_id))
                after_slots[booking.reservation_id].add(slot)
            retained_coach_ids = {coach_id for _, _, coach_id in retained_coach_requests}
            lock_booking_resources(
                template_ids={slot.template.pk for slots in after_slots.values() for slot in slots if slot},
                coach_ids=retained_coach_ids,
            )
            retained_coaches = Coach.objects.filter(client=instance.client).select_for_update().in_bulk(retained_coach_ids)
            for booking, interval, coach_id in retained_coach_requests:
                coach = retained_coaches.get(coach_id)
                if coach and not is_employed_on(coach, interval[0]):
                    failure = manual_assignment_failure(
                        booking.reservation, {ManualAssignmentReason.OUTSIDE_EMPLOYMENT: (interval,)}, status=409,
                    )
                    failure['msg'] = outside_employment_message(coach, [interval[0]])
                    return Response(failure, status=409)
            conflicts = reschedule_capacity_conflicts(instance.client, before_slots, after_slots, include_support=True)
            if conflicts:
                return Response(slot_conflict_response(conflicts), status=409)
            coach_requests = [entry for entry in retained_coach_requests if entry[0].reservation.is_preferred_coach]
            busy = manual_assignment_occupancy(
                {coach_id for _, _, coach_id in coach_requests if coach_id},
                {interval[0] for _, interval, _ in coach_requests},
                released_bookings=by_booking, hold_client_id=instance.client_id,
            )
            for booking, interval, coach_id in coach_requests:
                conflicts = {
                    ManualAssignmentReason.SCHEDULE_CONFLICT: [slot for pk, slot in busy[coach_id] if pk is not None],
                    ManualAssignmentReason.STAFF_LINK_HOLD: [slot for pk, slot in busy[coach_id] if pk is None],
                }
                reasons = {reason: (interval,) for reason, occupied in conflicts.items() if is_conflict(*interval, occupied)}
                if reasons:
                    return Response(manual_assignment_failure(booking.reservation, reasons, status=409), status=409)
                busy[coach_id].append((booking.reservation_id, interval))

        if action == 'save':
            # 純儲存
            if not coach_changes and not booking_changes and not payment_status:
                return Response({'code': 200, 'msg': '沒有資料變更，未建立修改紀錄'})
            # Manual assignment must obey the same leave and conflict rules as scheduling.
            # Validate the whole batch before writing any course, payment or revision.
            assigned = [change for change in coach_changes if change['new_coach_id'] is not None]
            coaches_by_id = {}
            if assigned:
                from booking.scheduler import ManualAssignmentReason, check_manual_assignment, manual_assignment_occupancy
                from .order_scheduling import manual_assignment_failure

                coach_ids = {change['new_coach_id'] for change in assigned}
                coaches_by_id = Coach.objects.select_for_update().filter(
                    pk__in=coach_ids, client=instance.client_id,
                ).order_by('pk').in_bulk()
                released = {change['reservation'].pk for change in coach_changes}
                released.update(
                    change['booking'].reservation_id for change in booking_changes
                    if change['old_reservation_status'] in BOOKING_EDIT_RESET_STATUSES
                    and not change['old_is_preferred_coach']
                )
                new_slots = {change['booking'].pk: (change['new_date'], change['new_start_time'], change['new_end_time'])
                             for change in booking_changes}
                proposed = []
                for change in assigned:
                    reservation = change['reservation']
                    bookings = list(reservation.bookings.live())
                    slots = [new_slots.get(b.pk, (b.date, b.start_time, b.end_time)) for b in bookings]
                    proposed.append((reservation, change['new_coach_id'], bookings, slots))
                busy = manual_assignment_occupancy(
                    coaches_by_id, {date for _, _, _, slots in proposed for date, _, _ in slots},
                    released_reservations=released, released_bookings=new_slots, hold_client_id=instance.client_id,
                )
                for reservation, coach_id, bookings, slots in proposed:
                    coach = coaches_by_id.get(coach_id)
                    if coach is None:
                        reasons = {ManualAssignmentReason.TENANT_MISMATCH: slots}
                    else:
                        if coach_substitution := coach_substitutions.get(reservation.pk):
                            from .split_coach_substitution import coach_account_disabled

                            if coach_account_disabled(coach):
                                return Response({'code': 400, 'msg': '代班教練帳號已停用，請選擇其他教練。'}, status=400)
                            coach_substitution['replacement_coach_name'] = coach.name
                        candidate, = check_manual_assignment(reservation, bookings, [coach], busy, slots=slots,
                                                            origin_released_reservations=released)
                        reasons = candidate.reason_slots
                    if reasons:
                        return Response(manual_assignment_failure(reservation, reasons), status=400)
                    busy[coach_id].extend((reservation.pk, slot) for slot in slots)
            self._apply_booking_changes(booking_changes)
            for c in coach_changes:
                r = c['reservation']
                new_coach_id = c['new_coach_id']
                if new_coach_id is not None:
                    coach = coaches_by_id[new_coach_id]
                    r.preferred_coach = coach
                    r.status = 'pending_coach_confirmation' if coach.availability_status == 'passive' else 'manually_assigned'
                    r.bookings.live().update(is_scheduled=True)
                else:
                    from booking.split_history import was_manually_split

                    r.preferred_coach = None
                    r.is_preferred_coach = False
                    if (r.status in ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation')
                            or (r.status == 'manual_assignment_needed' and was_manually_split(instance))):
                        r.status = 'created'
                    r.bookings.live().update(is_scheduled=False)
                r.assignment_unpublished_until = None
                r.save(update_fields=['preferred_coach', 'is_preferred_coach', 'status', 'assignment_unpublished_until'])
                sync_pending_assessment_coach(r)

            from booking.lesson_member_origins import has_origin_day_coach_conflict
            if (coach_changes or booking_changes) and has_origin_day_coach_conflict(instance):
                transaction.set_rollback(True)
                return Response({'code': 400, 'msg': '同一原組同日堂次須由同一位教練授課，原訂單未變更',
                                 'reason_codes': ['same_origin_day']}, status=400)
            save_payment_status()
            from booking.operations import record_order_revision, sync_group_payment_window
            if coach_changes:
                sync_group_payment_window(instance)
            for coach_substitution in coach_substitutions.values() or (None,):
                record_order_revision(instance, user=request.user, change_type='modify',
                                      reason='行政改派代班教練' if coach_substitution else data.get('reason', '後台修改訂單'),
                                      coach_substitution=coach_substitution)

            notice_cancelled = False
            if not coach_substitutions and (coach_changes or booking_changes):
                from .split_coach_substitution import settle_waiting_substitution_notices

                notice_cancelled = settle_waiting_substitution_notices(instance)

            changed_count = len(coach_changes) + len(booking_changes)
            if coach_substitutions:
                from .split_coach_substitution import cancel_waiting_substitution_notices, queue_substitution_notices

                cancel_waiting_substitution_notices(instance, coach_substitutions.keys())
                send_notices = any(notice_options.values())
                if send_notices:
                    queue_substitution_notices(request, instance, coaches_by_id[coach_changes[0]['new_coach_id']],
                                               coach_substitutions, notice_options)
                assignment_status = coach_changes[0]['reservation'].status
                message = ('代班教練已指派，等待教練接受。' if assignment_status == 'pending_coach_confirmation'
                           else '已改派代班教練，客人費用不變。')
                if assignment_status == 'pending_coach_confirmation' and notice_options['customer']:
                    message += '客人通知會在教練接受後送出。'
                    if notice_options['coach']:
                        message += '已排入代班教練的 Email 通知。'
                elif send_notices:
                    message += '已排入勾選的 Email 通知。'
            elif payment_status and not changed_count:
                message = '付款狀態已儲存'
            elif payment_status:
                message = f'已儲存付款狀態及 {changed_count} 筆課程資料'
            else:
                message = f'已儲存（更新 {changed_count} 筆資料）'
            if notice_cancelled:
                from .split_coach_substitution import SUBSTITUTION_NOTICE_CANCELLED_MESSAGE

                message += '。' + SUBSTITUTION_NOTICE_CANCELLED_MESSAGE
            return save_response(message)

        elif action == 'schedule':
            edited_ids = {change['reservation'].pk for change in coach_changes}
            edited_ids.update(change['booking'].reservation_id for change in booking_changes)
            if not edited_ids and not console_schedule_choices(instance, retry_saved_designation=True).exists():
                save_payment_status()
                return save_response('付款狀態已儲存' if payment_status else '沒有變更，無需排課')
            if edited_ids and photography_reservations(instance).filter(pk__in=edited_ids).exists():
                return Response({'code': 400, 'msg': '攝影課請使用「只儲存」由行政安排'}, status=400)

            try:
                from .order_console_schedule import run_console_schedule
                result = run_console_schedule(
                    instance, coach_changes, tenant_id=request.tenant.pk, user=request.user,
                    reason=data.get('reason', '後台修改並重新排課'), edited_ids=edited_ids,
                    apply_changes=lambda: self._apply_booking_changes(booking_changes),
                    before_revision=save_payment_status, retry_saved_designation=not edited_ids,
                )
                if result.outcome == 'not_eligible':
                    return Response({'code': 400, 'msg': '所修改的堂次目前無法自動排課，請核對日期與雪場設定'}, status=400)
                if result.outcome == 'failed':
                    return Response(result.failure, status=400)
                return save_response(f'排課成功！已處理 {len(result.reservations)} 組待排課程')
            except PaymentReopenConflict:
                raise
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    'Console scheduling failed for order %s (%s)', instance.pk, type(exc).__name__,
                )
                return Response({
                    'code': 500,
                    'msg': '排課發生錯誤，整批變更已回復。請重新載入訂單後再試。',
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        else:
            return Response({'code': 400, 'msg': f'未知動作 {action}'}, status=400)

    @action(detail=True, methods=['put'], url_path=r'reservations/(?P<reservation_id>\d+)/scheduling-lock')
    @transaction.atomic
    def scheduling_lock(self, request, pk=None, reservation_id=None, **kwargs):
        locked = request.data.get('locked')
        if not isinstance(locked, bool):
            return Response({'code': 400, 'msg': '請提供鎖定狀態'}, status=400)
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        group = self.get_object()
        ReservationGroup.objects.select_for_update().get(pk=group.pk)
        reservation = get_object_or_404(group.reservations.live().select_for_update(), pk=reservation_id)
        if reservation.scheduling_locked != locked:
            reservation.scheduling_locked = locked
            reservation.save(update_fields=['scheduling_locked'])
            LogEntry.objects.create(
                user=request.user, content_type=ContentType.objects.get_for_model(Reservation),
                object_id=str(reservation.pk), object_repr=f'訂單 {group.order_number} 預約 {reservation.pk}',
                action_flag=CHANGE, change_message='鎖定自動重排' if locked else '解除自動重排鎖定',
            )
        return Response({'code': 200, 'msg': '已鎖定自動重排' if locked else '已解除自動重排鎖定'})

    BULK_FILTER_KEYS = ('search', 'status', 'payment_status', 'discount_code', 'manual_non_designated', 'include_test',
                        'date_basis', 'start', 'end', 'unassigned_coach')

    def _filtered_order_scope(self, filters):
        """用訂單列表同一套篩選條件（只限 BULK_FILTER_KEYS）取得訂單 queryset；不分頁、不載入關聯。"""
        from django.http import QueryDict
        from .order_export import filter_orders_by_date, order_date_range

        if not isinstance(filters, dict) or any(key not in self.BULK_FILTER_KEYS for key in filters):
            raise ValidationError({'msg': '篩選條件無效'})
        if any(not isinstance(value, (str, int, bool)) or value is None for value in filters.values()):
            raise ValidationError({'msg': '篩選條件無效'})
        params = QueryDict(mutable=True)
        for key, value in filters.items():
            params[key] = '1' if value is True else '0' if value is False else str(value)
        original, original_action = self.request._request.GET, self.action
        # 與訂單列表完全同一組條件（含列表專用的搜尋規則），所以暫時當成 list 來組 queryset。
        self.request._request.GET, self.action = params, 'list'
        try:
            qs = self.get_queryset()
            basis, date_range = order_date_range(self.request.query_params)
            unassigned = self.request.query_params.get('unassigned_coach', '0')
            if unassigned not in ('0', '1'):
                raise ValidationError({'msg': '未指派教練篩選須為 0 或 1'})
            qs = filter_orders_by_date(
                qs, basis, date_range, unassigned_coach=unassigned == '1',
                visible_lesson_range=self._campus_manager_lesson_range(),
            )
            return self._order_scope().filter(pk__in=qs.order_by().values('pk'))
        finally:
            self.request._request.GET, self.action = original, original_action

    def _bulk_reschedule_selection(self, request, *, allow_empty=False):
        """解析批次改回自動排課的請求：回傳 (order_ids, scope, release_import_manual, extra)。

        兩種模式：order_ids（勾選的訂單，最多 50 張）；filters（依目前篩選全選，由後端依上課日期
        從早到晚、每批最多 50 張，after 是上一批的游標）。
        """
        from rest_framework.authentication import SessionAuthentication
        from .order_bulk_reschedule import MAX_ORDERS, select_filtered_batch

        SessionAuthentication().enforce_csrf(request)
        body = request.data if isinstance(request.data, dict) else {}
        release = body.get('release_import_manual', False)
        if type(release) is not bool:
            raise ValidationError({'msg': '「一併放掉匯入時建立的人工排定」須為是或否'})
        keep_manual = body.get('keep_manual', False)
        if type(keep_manual) is not bool:
            raise ValidationError({'msg': '「保護後台手動排定」須為是或否'})
        scope = self._order_scope()
        if body.get('filters') is not None:
            after = body.get('after')
            if after is not None and not (
                isinstance(after, dict) and set(after) == {'date', 'id'} and type(after['id']) is int
                and isinstance(after['date'], str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', after['date'])
                and self._valid_iso_date(after['date'])
            ):
                raise ValidationError({'msg': '分批游標無效，請重新預覽'})
            filtered = self._filtered_order_scope(body['filters'])
            order_ids, next_after, total, remaining = select_filtered_batch(
                filtered, after=after, release_import_manual=release,
            )
            if not order_ids and not allow_empty:
                raise ValidationError({'msg': '目前篩選條件下沒有可改回自動排課的訂單'})
            return order_ids, scope, release, {
                'keep_manual': True,
                'mode': 'filters', 'total_matching': total, 'remaining': remaining, 'next_after': next_after,
                'has_more': next_after is not None, 'batch_limit': MAX_ORDERS,
            }
        raw = body.get('order_ids')
        if not isinstance(raw, list) or not raw or any(type(value) is not int or value < 1 for value in raw):
            raise ValidationError({'msg': '請勾選要改回自動排課的訂單'})
        order_ids = list(dict.fromkeys(raw))
        if len(order_ids) > MAX_ORDERS:
            raise ValidationError({'msg': f'一次最多處理 {MAX_ORDERS} 張訂單'})
        tenant_orders = set(ReservationGroup.objects.live().filter(
            client=request.tenant, pk__in=order_ids,
        ).values_list('pk', flat=True))
        if tenant_orders - set(scope.filter(pk__in=tenant_orders).values_list('pk', flat=True)):
            raise PermissionDenied('包含非所屬校區的訂單，整批未處理')
        return order_ids, scope, release, {
            'keep_manual': keep_manual,
            'mode': 'order_ids', 'total_matching': len(order_ids), 'remaining': 0, 'next_after': None,
            'has_more': False, 'batch_limit': MAX_ORDERS,
        }

    @staticmethod
    def _valid_iso_date(value):
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True

    @action(detail=False, methods=['post'], url_path='bulk-reschedule/preview')
    def bulk_reschedule_preview(self, request, *args, **kwargs):
        """批次改回自動排課的預覽：只讀，不排課。Body 同 bulk-reschedule（order_ids 或 filters＋after）。"""
        from .order_bulk_reschedule import preview_bulk_reschedule

        order_ids, scope, release, extra = self._bulk_reschedule_selection(request)
        data = preview_bulk_reschedule(order_ids, scope=scope, release_import_manual=release,
                                       filters_mode=extra['keep_manual'])
        return Response({'code': 200, 'msg': 'OK', 'data': {
            **data, **extra, 'order_ids': order_ids, 'release_import_manual': release,
        }})

    @action(detail=False, methods=['post'], url_path='bulk-reschedule')
    @collect_scheduling_metrics
    def bulk_reschedule(self, request, *args, **kwargs):
        """批次改回自動排課。權限同訂單修改（order_edit）。

        Body：{"order_ids": [...]}（最多 50 張），或 {"filters": {...}, "after": {...}|null,
        "expected_order_ids": [...]}（依篩選全選；必須帶預覽回傳的 order_ids，批次內容有變就要求重新預覽）。
        可加 "release_import_manual": true（一併放掉匯入時建立的人工排定，預設 false）。
        order_ids 模式可加 "keep_manual": true（從依篩選全選的結果重試時帶上，後台手動排定一律不放掉；
        filters 模式固定視為 true）。
        """
        from .order_bulk_reschedule import bulk_reschedule_orders

        order_ids, scope, release, extra = self._bulk_reschedule_selection(request, allow_empty=True)
        if extra['mode'] == 'filters':
            expected = request.data.get('expected_order_ids')
            if not order_ids or not isinstance(expected, list) or expected != order_ids:
                return Response({'code': 409, 'msg': '訂單資料已有變動，請重新預覽後再確認執行'}, status=409)
        data = bulk_reschedule_orders(order_ids, tenant=request.tenant, user=request.user, scope=scope,
                                      release_import_manual=release, filters_mode=extra['keep_manual'])
        return Response({'code': 200, 'msg': 'OK', 'data': {**data, **{
            key: extra[key] for key in ('mode', 'total_matching', 'remaining', 'next_after', 'has_more')
        }, 'order_ids': order_ids}})

    def _parse_booking_date(self, value, fallback):
        if value in (None, ''):
            return fallback
        if hasattr(value, 'year') and hasattr(value, 'month') and hasattr(value, 'day'):
            return value
        try:
            return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()
        except ValueError:
            raise ValueError('課程日期格式錯誤，請使用 YYYY-MM-DD')

    def _parse_booking_time(self, value, fallback):
        if value in (None, ''):
            return fallback
        if hasattr(value, 'hour') and hasattr(value, 'minute'):
            return value
        try:
            return datetime.strptime(str(value)[:5], '%H:%M').time()
        except ValueError:
            raise ValueError('課程時間格式錯誤，請使用 HH:MM')

    def _apply_booking_changes(self, booking_changes):
        for c in booking_changes:
            booking = c['booking']
            reservation = booking.reservation
            previous_slot = (booking.date, booking.start_time, booking.end_time)
            booking.date = c['new_date']
            booking.start_time = c['new_start_time']
            booking.end_time = c['new_end_time']
            booking.is_scheduled = False
            booking.save(update_fields=['date', 'start_time', 'end_time', 'is_scheduled'])
            reset_rescheduled_assessment(booking, previous_slot)
            if reservation.status in BOOKING_EDIT_RESET_STATUSES:
                reservation.status = 'created'
                reservation.assignment_unpublished_until = None
                update_fields = ['status', 'assignment_unpublished_until']
                if not reservation.is_preferred_coach:
                    reservation.preferred_coach = None
                    reservation.is_preferred_coach = False
                    update_fields += ['preferred_coach', 'is_preferred_coach']
                reservation.save(update_fields=update_fields)

class CancellationAdminViewSet(PayrollCsrfMixin, ReadOnlyModelViewSet):
    serializer_class = CancellationRequestAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'order_refunds'

    def _summary_only(self):
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        return bool(profile and profile.role in ('campus_manager', 'campus_principal'))

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self._summary_only() and request.method not in SAFE_METHODS:
            raise PermissionDenied('校區人員只能查看所屬校區訂單摘要，不能處理取消或退款')

    def get_serializer_class(self):
        return CancellationRequestSummarySerializer if self._summary_only() else CancellationRequestAdminSerializer

    def get_queryset(self):
        qs = exclude_test_orders(CancellationRequest.objects.filter(group__client=self.request.tenant), 'group')
        qs = qs.select_related('group', 'reviewed_by')
        if (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(group__campus_id__in=_campus_ids(self.request))
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        if profile and profile.role == 'campus_manager':
            today = timezone.localdate()
            upcoming = Booking.objects.live().filter(date__range=(today, today + timedelta(days=10)))
            qs = qs.filter(group_id__in=upcoming.values('reservation__group_id'))
        return qs.order_by('-created_at')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def process(self, request, *args, **kwargs):
        cancellation = self.get_object()
        # Re-read under locks; a concurrent review or campus move invalidates the initial object.
        group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=cancellation.group_id)
        if group.is_test:
            return Response({'code': 409, 'msg': '測試訂單不能進行正式退款核對'}, status=409)
        cancellation = get_object_or_404(CancellationRequest.objects.select_for_update(), pk=cancellation.pk, group=group)
        scoped = not request.can_view_all_campuses or request.selected_campus_id is not None
        if group.client_id != request.tenant.pk or (scoped and group.campus_id not in _campus_ids(request)):
            raise NotFound('找不到此校區可處理的取消申請')
        cancellation.group = group
        next_status = request.data.get('status')
        if next_status not in ('approved', 'rejected', 'refunded'):
            return Response({'code': 400, 'msg': '無效的處理狀態'}, status=400)
        if next_status != 'rejected':
            from booking.amendment_workflow import active_refunds
            if active_refunds(group).exists():
                raise ValidationError('請先完成或駁回差額退款，再處理整張訂單的取消退款')
        allowed = {
            'requested': {'approved', 'rejected'},
            'approved': {'refunded'},
            'rejected': set(),
            'refunded': set(),
        }
        from booking.currency import foreign_currency
        from booking.operations import first_course_start, outstanding_amendments
        if cancellation.status == 'requested' and next_status == 'approved':
            first_course = first_course_start(group)
            submitted = timezone.localtime(cancellation.created_at)
            if first_course and first_course <= (submitted.date(), submitted.time()):
                return Response({'code':400,'msg':'此申請在首堂課開始後才提出，無法核准取消'},status=400)
        pending=list(outstanding_amendments(group).values('id','balance_amount','status','currency_snapshot'))
        requires_review=cancellation.requires_cash_review or bool(pending)
        review_pending=requires_review and cancellation.actual_received_amount is None
        legacy_review=next_status=='approved' and cancellation.status=='approved' and review_pending
        if next_status not in allowed.get(cancellation.status, set()) and not legacy_review:
            return Response({'code': 400, 'msg': f'「{cancellation.get_status_display()}」不能改為這個狀態'}, status=400)
        review_fields={'actual_received_amount','refund_amount','cash_review_note','confirmed_received'}
        native_review_fields={'actual_received_currency_amount','refund_currency_amount'} if foreign_currency((cancellation.currency_snapshot or {}).get('currency')) else set()
        native_fields={'currency','expected_refund_amount','confirmed_refund'} if cancellation.currency_snapshot else set()
        if set(request.data)-({'status'}|review_fields|native_fields|native_review_fields):
            return Response({'code':400,'msg':'取消處理包含不支援的欄位'},status=400)
        if set(request.data)&native_review_fields and not (next_status=='approved' and review_pending):
            return Response({'code':400,'msg':'只有待實收款核對的取消申請可填寫原幣實收及退款金額'},status=400)
        native=cancellation.currency_snapshot or {}
        if foreign_currency(native.get('currency')) and next_status in {'approved','refunded'}:
            if review_pending and next_status!='approved':
                return Response({'code':400,'msg':'原幣實收款尚待核對，請先確認原款及補退差額，不能直接核准退款'},status=400)
            expected=request.data.get('expected_refund_amount')
            if request.data.get('currency')!=native['currency'] or (not review_pending and (type(expected) is not int or expected!=native['refund_amount'])):
                return Response({'code':400,'msg':'請重新核對本筆原幣退款幣別與金額'},status=400)
            if next_status=='refunded' and request.data.get('confirmed_refund') is not True:
                return Response({'code':400,'msg':'請先核對原幣金額，確認已在系統外完成退款'},status=400)
        if next_status=='refunded' and review_pending:
            return Response({'code':400,'msg':'請先核對實收款及退款金額，不能直接記錄退款完成'},status=400)
        update_fields=['status','reviewed_by','reviewed_at','updated_at']
        if next_status=='approved' and review_pending:
            from .order_amendments import WholeNumber
            from rest_framework import serializers
            class CashReviewInput(serializers.Serializer):
                actual_received_amount=WholeNumber(min_value=0,max_value=2147483647)
                refund_amount=WholeNumber(min_value=0,max_value=2147483647)
                cash_review_note=serializers.CharField(max_length=1000)
                confirmed_received=serializers.BooleanField()
                if foreign_currency(native.get('currency')):
                    actual_received_currency_amount=WholeNumber(min_value=0,max_value=9007199254740991)
                    refund_currency_amount=WholeNumber(min_value=0,max_value=9007199254740991)
            review=CashReviewInput(data={key:request.data[key] for key in review_fields|native_review_fields if key in request.data})
            review.is_valid(raise_exception=True)
            values=review.validated_data
            if not values['confirmed_received'] or values['refund_amount']>values['actual_received_amount']:
                return Response({'code':400,'msg':'請確認銀行實收紀錄；退款不可超過核對後的實收款'},status=400)
            if foreign_currency(native.get('currency')):
                native_received=values['actual_received_currency_amount']
                native_refund=values['refund_currency_amount']
                if native_refund>native_received or type(request.data.get('expected_refund_amount')) is not int or request.data['expected_refund_amount']!=native_refund:
                    return Response({'code':400,'msg':'請確認原幣實收與退款金額；原幣退款不可超過實收款，確認金額須一致'},status=400)
                if native_received == 0 and values['actual_received_amount'] != 0:
                    return Response({'code':400,'msg':'原幣實收為0但台幣帳務不為0，請先交行政核對帳外差異'},status=400)
                # Integer HALF_UP: use the reviewed original receipts, never today's FX.
                proportional_refund = ((2 * values['actual_received_amount'] * native_refund + native_received) // (2 * native_received)) if native_received else 0
                if values['refund_amount'] != proportional_refund:
                    return Response({'code':400,'msg':'台幣退款帳務須按原實收比例計算，請重新核對；帳外差異請交行政處理'},status=400)
                native={**native,'actual_received_amount':native_received,'refund_amount':native_refund,
                    'cash_review':{'accounting_mode':'original_receipt_ratio','currency':native['currency'],'base_currency':'TWD',
                        'actual_received_amount':native_received,'refund_amount':native_refund,
                        'actual_received_base_amount':values['actual_received_amount'],'refund_base_amount':values['refund_amount'],
                        'note':values['cash_review_note'],'reviewed_by':request.user.pk,'reviewed_at':timezone.now().isoformat()}}
            cancellation.requires_cash_review=True
            cancellation.actual_received_amount=values['actual_received_amount']
            cancellation.refund_amount=values['refund_amount']
            cancellation.cash_review_note=values['cash_review_note']
            cancellation.calculation_mode='manual'
            cancellation.cash_review_snapshot={**cancellation.cash_review_snapshot,
                'outstanding_amendments':cancellation.cash_review_snapshot.get('outstanding_amendments',pending),
                'reviewed_by':request.user.pk,'reviewed_at':timezone.now().isoformat(),
                'actual_received_amount':values['actual_received_amount'],'refund_amount':values['refund_amount']}
            update_fields+=['requires_cash_review','actual_received_amount','refund_amount','cash_review_note','calculation_mode','cash_review_snapshot']
        elif set(request.data)&review_fields:
            return Response({'code':400,'msg':'只有待實收款核對的取消申請可設定此金額'},status=400)
        cancellation.status = next_status
        cancellation.reviewed_by = request.user
        cancellation.reviewed_at = timezone.now()
        if foreign_currency(native.get('currency')) and next_status in {'approved','refunded'}:
            receipt={'currency':native['currency'],'amount':native['refund_amount'],'confirmed_by_id':request.user.pk,'confirmed_at':timezone.now().isoformat()}
            cancellation.currency_snapshot={**native,'approval' if next_status=='approved' else 'refund_receipt':receipt}
            update_fields.append('currency_snapshot')
        cancellation.save(update_fields=update_fields)
        if next_status in ('approved', 'refunded'):
            from .split_coach_substitution import cancel_waiting_substitution_notices

            shared_class_ids = cancellation.group.reservations.live().filter(
                shared_course_class__isnull=False,
            ).values_list('shared_course_class_id', flat=True).distinct()
            cancellation.group.reservations.live().update(status='cancelled')
            cancel_waiting_substitution_notices(group)
            for shared_class in SharedCourseClass.objects.select_for_update().filter(id__in=shared_class_ids):
                shared_class.refresh_readiness()
        if next_status == 'refunded':
            cancellation.group.payments.live().update(status='refunded')
            outstanding_amendments(group).update(status='cancelled',updated_at=timezone.now())
            from booking.loyalty import release_unpaid_redemption, sync_order_loyalty
            sync_order_loyalty(group, refund=cancellation.refund_amount or 0,
                               actual_received_amount=cancellation.actual_received_amount)
            release_unpaid_redemption(group)
        return Response({'code': 200, 'msg': '取消申請已更新', 'data': self.get_serializer(cancellation).data})


class NotificationTemplateAdminViewSet(ModelViewSet):
    serializer_class = NotificationTemplateAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'notifications'

    @action(detail=False, methods=['get'], url_path='course-options')
    def course_options(self, request, client_code=None):
        resorts = _visible_course_resorts_for_request(request, request.tenant).order_by('id')
        templates = _visible_course_templates_for_request(request, request.tenant).select_related(
            'course_type__category',
        ).prefetch_related(Prefetch('resorts', queryset=resorts)).order_by(
            'course_type__category__display_order', 'course_type__display_order',
            'display_order', 'duration_hours', 'id',
        )
        options = [{
            'id': template.id,
            'name': template.name,
            'category_name': template.course_type.category.name,
            'resort_names': [resort.display_name for resort in template.resorts.all()],
        } for template in templates]
        return Response({'code': 200, 'msg': 'OK', 'data': {'list': options, 'total': len(options)}})

    def get_queryset(self):
        qs = NotificationTemplate.objects.filter(client=self.request.tenant).exclude(event='manual').prefetch_related('course_templates')
        campus_ids = _campus_ids(self.request)
        if campus_ids and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(Q(campus_id__in=campus_ids) | Q(campus__isnull=True))
            if self.request.method not in SAFE_METHODS and not self.request.can_view_all_campuses:
                qs = qs.filter(campus_id__in=campus_ids)
        return qs.order_by('event', 'channel', 'id')

    @transaction.atomic
    def perform_create(self, serializer):
        campus = serializer.validated_data.get('campus')
        campus_ids = _campus_ids(self.request)
        if not self.request.can_view_all_campuses and (campus is None or campus.id not in campus_ids):
            raise PermissionDenied('只能建立自己校區的通知範本')
        if self.request.selected_campus_id and (campus is None or campus.id != self.request.selected_campus_id):
            raise PermissionDenied('請先切換到要建立範本的校區')
        Client.objects.select_for_update().get(pk=self.request.tenant.pk)
        serializer.save()

    @transaction.atomic
    def perform_update(self, serializer):
        campus = serializer.validated_data.get('campus', serializer.instance.campus)
        campus_ids = _campus_ids(self.request)
        if not self.request.can_view_all_campuses and (campus is None or campus.id not in campus_ids):
            raise PermissionDenied('只能修改自己校區的通知範本')
        if self.request.selected_campus_id and (campus is None or campus.id != self.request.selected_campus_id):
            raise PermissionDenied('請先切換到要修改範本的校區')
        Client.objects.select_for_update().get(pk=self.request.tenant.pk)
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        Client.objects.select_for_update().get(pk=self.request.tenant.pk)
        super().perform_destroy(instance)

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'request': self.request}

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request, self.get_serializer_context())


class NotificationDeliveryAdminViewSet(ReadOnlyModelViewSet):
    serializer_class = NotificationDeliveryAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'notifications'

    @action(detail=False, methods=['get'], url_path='targets')
    def targets(self, request, client_code=None):
        from .manual_notifications import target_options
        rows = target_options(request, request.query_params.get('kind', 'order'), request.query_params.get('q', ''))
        return Response({'code': 200, 'data': {'list': rows}})

    @action(detail=False, methods=['post'], url_path='preview')
    def preview(self, request, client_code=None):
        from .manual_notifications import ManualNotificationInput, preview_notification
        serializer = ManualNotificationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response({'code': 200, 'data': preview_notification(request, serializer.validated_data)})

    @action(detail=False, methods=['post'], url_path='send')
    def send(self, request, client_code=None):
        from .manual_notifications import ManualNotificationInput, send_manual_notification
        serializer = ManualNotificationInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = send_manual_notification(request, serializer.validated_data)
        return Response({'code': 200, 'msg': '通知已發送' if not result['duplicate'] else '此通知已發送，沒有重複寄送', 'data': result})

    def get_queryset(self):
        qs = NotificationDelivery.objects.filter(template__client=self.request.tenant).filter(
            Q(group__client=self.request.tenant) | Q(group__isnull=True, template__event='manual'),
        ).select_related('template', 'group')
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(Q(group__campus_id__in=_campus_ids(self.request))
                           | Q(group__isnull=True, template__campus_id__in=_campus_ids(self.request)))
        return qs.order_by('-scheduled_at')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request)


def evaluation_is_readonly_assistant(request):
    profile = staff_profile(request.user, request.tenant)
    return bool(not request.user.is_superuser and profile and profile.role == 'assistant')


class SealedAssessmentConflict(APIException):
    status_code = 409
    default_detail = '這份評量已列入完課封存紀錄，不能撤回、轉移或刪除'


class CourseEvaluationAdminViewSet(PayrollCsrfMixin, ModelViewSet):
    serializer_class = CourseEvaluationAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'evaluations'

    @action(detail=False, methods=['get', 'patch'], url_path=r'lesson-content/(?P<booking_id>[0-9]+)')
    @transaction.atomic
    def lesson_content(self, request, booking_id, *args, **kwargs):
        tenant = request.tenant
        if tenant.internal_code != 'snowland':
            raise NotFound()
        booking_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(booking_id)
        if getattr(self, 'coach_scoped', False):
            reservations = coach_course_reservations(tenant, request.user)
        else:
            reservations = Reservation.objects.live().filter(group__client=tenant)
            if not request.can_view_all_campuses or request.selected_campus_id is not None:
                reservations = reservations.filter(group__campus_id__in=_campus_ids(request))
        scope = Booking.objects.live().filter(reservation__in=reservations)
        booking = get_object_or_404(scope.select_related('reservation__group'), pk=booking_id)
        if request.method == 'PATCH':
            if not isinstance(request.data, dict) or not isinstance(request.data.get('teaching_content'), str):
                raise ValidationError({'teaching_content': '請提供這堂課的教學內容'})
            text = CharField(allow_blank=True, max_length=4000).run_validation(request.data['teaching_content'])
            Client.objects.select_for_update().get(pk=tenant.pk)
            group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=booking.reservation.group_id, client=tenant)
            reservation = get_object_or_404(reservations.select_for_update(), pk=booking.reservation_id, group=group)
            booking = get_object_or_404(reservation.bookings.live().select_for_update(), pk=booking_id)
        else:
            reservation = booking.reservation
            group = reservation.group
        completed = reservation.status == 'completed'
        cutoff = lesson_completion_first_lesson_date(tenant)
        required = set()
        if not completed:
            legacy = legacy_completion_slots((group.pk,), cutoff).get(group.pk, ())
            required = required_completion_evidence(list(reservation.bookings.live()), cutoff, legacy)
        reason = '課程已確認完成，教學內容已封存'
        if not completed:
            reason = ('本堂沿用原完課方式' if booking.pk not in required else
                      evaluation_draft_block_reason(reservation, booking, group.payments.live().filter(status='paid').exists(),
                                                    timezone.now(), course_timezone(reservation)))
        can_edit = not reason and not self._is_readonly_assistant()
        if request.method == 'PATCH':
            if not can_edit:
                return Response({'code': 400, 'msg': reason}, status=400)
            booking.teaching_content = text
            booking.save(update_fields=['teaching_content'])
        data = {
            'teaching_content': booking.teaching_content or '', 'can_edit': can_edit,
            'evidence_required': booking.pk in required,
        }
        if cutoff is not None:
            data['completion_enabled'] = True
        return Response({'code': 200, 'data': data})

    @action(detail=False, methods=['get', 'put'], url_path='rubric')
    @transaction.atomic
    def rubric(self, request, *args, **kwargs):
        role = getattr(staff_profile(request.user, request.tenant), 'role', '')
        can_edit = not getattr(self, 'coach_scoped', False) and (request.user.is_superuser or role == 'hq_admin')
        if request.method == 'GET':
            return Response({'code': 200, 'data': {**school_rubric(request.tenant), 'can_edit': can_edit}})
        if not can_edit:
            raise PermissionDenied('只有學校總部可以調整技術評量設定')
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        current = school_rubric(request.tenant)
        if request.data.get('revision') != current['revision']:
            return Response({'msg': '評量設定已更新，請重新載入再修改'}, status=409)
        try:
            rubric = validate_rubric(request.data.get('rubric'))
        except ValueError as exc:
            raise ValidationError({'rubric': str(exc)}) from exc
        SiteContent.objects.update_or_create(
            client=request.tenant, content_type='setting', location_key=RUBRIC_LOCATION,
            defaults={'title': '技術評量設定', 'status': 'hidden', 'metadata': rubric},
        )
        return Response({'code': 200, 'data': {**school_rubric(request.tenant), 'can_edit': True}})

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Serialize edits with publishing and read the current snapshot under the same lock.
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        evaluation = serializer.instance
        attrs = serializer.validated_data
        withdrawing = 'completed_at' in attrs and attrs['completed_at'] is None
        moving = (('booking' in attrs and attrs['booking'].pk != evaluation.booking_id)
                  or ('member' in attrs and attrs['member'].pk != evaluation.member_id))
        if (withdrawing or moving) and is_sealed_assessment(evaluation):
            raise SealedAssessmentConflict()
        super().perform_update(serializer)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance):
        if is_sealed_assessment(instance):
            raise SealedAssessmentConflict()
        super().perform_destroy(instance)

    def _is_readonly_assistant(self):
        return not getattr(self, 'coach_scoped', False) and evaluation_is_readonly_assistant(self.request)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method not in SAFE_METHODS and self._is_readonly_assistant():
            media_action = self.action in ('upload_media', 'add_media')
            media_only_patch = self.action == 'partial_update' and set(request.data) == {'new_media'}
            if not (media_action or media_only_patch):
                raise PermissionDenied('行政僅能查看評量及加入課程附件，不能修改評語、進度或完成狀態')

    @action(detail=False, methods=['patch'], url_path=r'display-name/(?P<member_id>[0-9]+)')
    @transaction.atomic
    def display_name(self, request, member_id, *args, **kwargs):
        member_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(member_id)
        target = get_object_or_404(
            MemberDetail.all_objects.filter(
                is_active=True, is_deleted=False, reservation__group__client=request.tenant,
            )
            .values('reservation_id', 'reservation__group_id'),
            pk=member_id,
        )
        group = get_object_or_404(
            ReservationGroup.objects.live().select_for_update(), pk=target['reservation__group_id'], client=request.tenant,
        )
        # The original seat can still belong to an archived reservation after
        # reconciliation. Scope its write to reservations with current lessons
        # for that exact seat, retaining the legacy path for unmapped courses.
        linked = live_origins().filter(original_member_id=member_id)
        mapped = current_origins().filter(booking__reservation_id=OuterRef('pk'), booking__is_deleted=False)
        reservation_ids = list(Reservation.objects.live().exclude(status__in=('cancelled', 'deleted')).filter(
            Q(pk__in=linked.values('booking__reservation_id'))
            | (Q(pk=target['reservation_id']) & ~Exists(mapped)),
            group=group,
        ).select_for_update().order_by('pk').values_list('pk', flat=True))
        if not reservation_ids:
            raise NotFound('找不到這筆課程名額')
        if getattr(self, 'coach_scoped', False):
            assigned = coach_course_reservations(request.tenant, request.user).filter(
                pk__in=reservation_ids,
                status__in=(*COURSE_COMPLETION_STATUSES, 'completed'),
            ).exists()
            if not assigned:
                raise PermissionDenied('只能編輯目前指派給自己的課程名額')
        elif (not request.can_view_all_campuses or request.selected_campus_id is not None):
            if group.campus_id not in _campus_ids(request):
                raise NotFound('找不到這筆課程名額')
        member = get_object_or_404(MemberDetail.all_objects.select_for_update(),
            pk=member_id, reservation_id=target['reservation_id'], reservation__group=group,
            is_active=True, is_deleted=False,
        )

        field = 'evaluation_display_name'
        if not isinstance(request.data, dict) or set(request.data) != {field}:
            raise ValidationError({field: '請指定要儲存的評量顯示名'})
        value = request.data[field]
        if value is not None and not isinstance(value, str):
            raise ValidationError({field: '評量顯示名必須是文字'})
        try:
            value = CharField(
                allow_null=True, allow_blank=True, max_length=60,
                error_messages={'max_length': '評量顯示名最多 60 字'},
            ).run_validation(value) or None
        except ValidationError as exc:
            raise ValidationError({field: exc.detail[0]}) from exc

        set_evaluation_display_name(member, value, actor=request.user)
        return Response({'code': 200, 'data': {field: value}})

    @action(detail=True, methods=['get', 'patch'], url_path='upload', parser_classes=[MultiPartParser])
    def upload_media(self, request, *args, **kwargs):
        from booking.media_files import course_media_url, save_course_upload
        evaluation = self.get_object()
        if request.method == 'GET':
            return Response({'code': 200, 'data': {
                'photo_limit_bytes': settings.COURSE_MEDIA_MAX_PHOTO_BYTES,
                'video_limit_bytes': settings.COURSE_MEDIA_MAX_VIDEO_BYTES,
                'formats': ['JPEG', 'PNG', 'WebP', 'MP4/MOV', 'WebM'],
            }})
        try:
            media = save_course_upload(evaluation, request.user, request.FILES.get('file'))
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        except OSError:
            return Response({'code': 503, 'msg': '檔案暫時無法儲存，請稍後再試'}, status=503)
        return Response({'code': 201, 'msg': '課程附件已上傳，僅授權人員可讀取',
                         'data': {'id': media.pk, 'url': course_media_url(media), 'media_type': media.media_type}}, status=201)

    def get_queryset(self):
        qs = CourseEvaluation.objects.filter(member__is_active=True,booking__reservation__group__client=self.request.tenant).select_related(
            'booking__reservation__group__campus', 'booking__reservation__resort', 'member__user', 'member__learner', 'coach',
        ).prefetch_related('media')
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(booking__reservation__group__campus_id__in=_campus_ids(self.request))
        return qs.order_by('-booking__date', '-id')

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        params = request.query_params
        booking = params.get('booking')
        if booking:
            try:
                booking_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(booking)
            except ValidationError as exc:
                raise ValidationError({'booking': exc.detail}) from exc
            qs = qs.filter(booking_id=booking_id)

        defaults = evaluation_date_filter_defaults(request.tenant)
        if defaults is None:
            return wrap_list(qs, self.get_serializer_class(), request, self.get_serializer_context())

        date_filters = None
        if not booking:
            qs, date_filters = self._filter_by_date(qs, defaults)
            search = (params.get('search') or '').strip()
            if search:
                qs = self._search_evaluations(qs, search)

        try:
            page_number = max(int(params.get('page', 1)), 1)
        except ValueError:
            page_number = 1
        try:
            page_size = min(max(int(params.get('page_size', 10)), 1), 100)
        except ValueError:
            page_size = 10
        paginator = Paginator(qs, page_size)
        page = paginator.get_page(page_number)
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'list': self.get_serializer(page.object_list, many=True).data,
            'total': paginator.count,
            'page': page.number,
            'page_size': page_size,
            'total_pages': paginator.num_pages if paginator.count else 0,
            'date_filters': date_filters,
        }})

    def _filter_by_date(self, qs, defaults):
        default_field, default_days = defaults
        date_field = self.request.query_params.get('date_field', default_field)
        if date_field not in ('ordered', 'lesson'):
            raise ValidationError({'date_field': '請選擇下單日期（ordered）或上課日期（lesson）'})

        start, end = _query_date_bounds(self.request, 'date_from', 'date_to')
        taipei = ZoneInfo('Asia/Taipei')
        if start is None and end is None:
            end = timezone.localdate(timezone=taipei)
            start = end - timedelta(days=default_days - 1)

        ordered_at = 'booking__reservation__group__created_at'
        group_id = 'booking__reservation__group_id'
        if date_field == 'ordered':
            if start and start > date.min:
                qs = qs.filter(**{f'{ordered_at}__gte': datetime.combine(start, time.min, tzinfo=taipei)})
            if end and end < date.max:
                exclusive_end = datetime.combine(end + timedelta(days=1), time.min, tzinfo=taipei)
                qs = qs.filter(**{f'{ordered_at}__lt': exclusive_end})
            qs = qs.order_by(f'-{ordered_at}', f'-{group_id}', '-booking__date', '-id')
        else:
            if start:
                qs = qs.filter(booking__date__gte=start)
            if end:
                qs = qs.filter(booking__date__lte=end)
            qs = qs.order_by('-booking__date', f'-{ordered_at}', f'-{group_id}', '-id')

        return qs, {'date_field': date_field, 'date_from': start, 'date_to': end}

    def _search_evaluations(self, qs, search):
        qs = qs.alias(member_full_name=Concat('member__user__first_name', Value(' '), 'member__user__last_name'))
        match = (
            Q(booking__reservation__group__order_number__icontains=search)
            | Q(member__evaluation_display_name__icontains=search)
            | Q(member__insurance_data__full_name__icontains=search)
            | Q(member__learner__name__icontains=search, member__learner__client=self.request.tenant,
                member__learner__owner_id=Coalesce('member__guardian_id', 'member__user_id'))
            | Q(member_full_name__icontains=search)
            | Q(member__user__username__icontains=search, member__user__first_name='', member__user__last_name='')
        )
        fallback_order = search.removeprefix('訂單 ').removeprefix('#')
        if fallback_order.isascii() and fallback_order.isdecimal() and len(fallback_order) <= 19:
            match |= Q(booking__reservation__group__order_number='', booking__reservation__group_id=int(fallback_order))
        return qs.filter(match)

    @action(detail=True, methods=['post'], url_path='media')
    def add_media(self, request, *args, **kwargs):
        from .admin_serializers import CourseMediaAdminSerializer
        evaluation = self.get_object()
        serializer = CourseMediaAdminSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if self._is_readonly_assistant() and serializer.validated_data.get('is_public'):
            raise PermissionDenied('行政加入的課程附件僅供授權學員查看，不能直接公開')
        media = serializer.save(evaluation=evaluation, uploaded_by=request.user)
        return Response({'code': 200, 'msg': '媒體已加入', 'data': {'id': media.id, 'url': media.url}})


def _complete_course_response(request, group_id, reservation_id, *, as_coach=False):
    try:
        message = confirm_course_completion(
            group_id, reservation_id, tenant=request.tenant, actor=request.user, as_coach=as_coach,
        )
    except CourseCompletionError as exc:
        return Response({'code': 400, 'msg': str(exc)}, status=400)
    if message is None:
        return Response({'code': 404, 'msg': '此訂單沒有這門課程'}, status=404)
    return Response({'code': 200, 'msg': message})


class CoachCourseEvaluationViewSet(CourseEvaluationAdminViewSet):
    permission_classes = [IsTenantCoach]
    serializer_class = CoachCourseEvaluationSerializer
    http_method_names = ['get', 'patch', 'head', 'options']
    coach_scoped = True

    def get_queryset(self):
        return CourseEvaluation.objects.filter(
            member__is_active=True,
            booking__reservation__group__client=self.request.tenant,
            booking__reservation__status='completed',
            booking__reservation__preferred_coach__user=self.request.user,
            coach__user=self.request.user, coach__client=self.request.tenant,
        ).select_related(
            'booking__reservation__group__campus', 'booking__reservation__resort', 'member__user', 'member__learner', 'coach',
        ).prefetch_related('media').order_by('-booking__date', '-id')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request, self.get_serializer_context())

    @action(detail=False, methods=['get'], url_path='course-completion')
    def course_completion(self, request, *args, **kwargs):
        scope = coach_course_reservations(request.tenant, request.user)
        booking_id = request.query_params.get('booking')
        if booking_id is not None:
            booking_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(booking_id)
            scope = scope.filter(pk__in=Booking.objects.live().filter(pk=booking_id).values('reservation_id'))
        else:
            scope = scope.exclude(status__in=('completed', 'cancelled', 'deleted'))
        reservations = scope.select_related('group__campus', 'group__client', 'preferred_coach', 'resort').prefetch_related(
            Prefetch('bookings', queryset=Booking.objects.live().order_by('date', 'start_time', 'pk')),
            Prefetch('members', queryset=MemberDetail.objects.live().filter(is_active=True).select_related('user', 'learner')),
        ).annotate(has_paid=Exists(Payment.objects.live().filter(reservation_group_id=OuterRef('group_id'), status='paid')))

        now = timezone.now()
        places = course_timezone_settings(request.tenant.pk)
        cutoff = lesson_completion_first_lesson_date(request.tenant)
        rows = list(reservations.order_by('-pk'))
        legacy_slots = legacy_completion_slots({r.group_id for r in rows if r.status != 'completed'}, cutoff)
        courses = []
        targets = []
        for reservation in rows:
            bookings = list(reservation.bookings.all())
            completed = reservation.status == 'completed'
            course_zone = course_timezone(reservation, places)
            blocked_reason = '' if completed else course_completion_block_reason(
                reservation, bookings, reservation.has_paid, now, course_zone,
            )
            required = set() if completed else required_completion_evidence(
                bookings, cutoff, legacy_slots.get(reservation.group_id, ()),
            )
            sessions = []
            for booking in bookings:
                draft_blocked = evaluation_draft_block_reason(reservation, booking, reservation.has_paid, now, course_zone)
                session = {
                    'id': booking.pk, 'date': booking.date, 'start_time': booking.start_time, 'end_time': booking.end_time,
                    'can_save_draft': not draft_blocked, 'draft_blocked_reason': draft_blocked,
                }
                if booking.pk in required and not draft_blocked:
                    session['teaching_content'] = booking.teaching_content or ''
                    if lesson_ends_at(booking, course_zone) <= now:
                        missing, evidence = lesson_completion_evidence(booking)
                        session['has_private_photo'] = evidence['photo'] is not None
                        session['completion_missing'] = missing
                sessions.append(session)
            course = {
                'reservation_id': reservation.pk,
                'order_number': reservation.group.order_number or f'訂單 #{reservation.group_id}',
                'course_name': (bookings[0].course_name or bookings[0].course_type) if bookings else '',
                'sessions': sessions,
                'completed': completed,
                'blocked_reason': blocked_reason,
                'evaluations': [],
            }
            if cutoff is not None:
                course['completion_evidence_mode'] = None if completed else completion_evidence_mode(bookings, required)
            courses.append(course)
            if not completed:
                targets.extend(
                    (course, reservation, booking, member)
                    for booking, session in zip(bookings, sessions) if session['can_save_draft']
                    for member in members_for_booking(booking)
                )
        if targets:
            evaluations = CourseEvaluation.objects.filter(
                booking_id__in={booking.pk for _, _, booking, _ in targets},
                booking__reservation__in=scope.exclude(status='completed'),
            ).prefetch_related('media')
            existing = {(row.booking_id, row.member_id): row for row in evaluations}
            context = self.get_serializer_context()
            for course, reservation, booking, member in targets:
                evaluation = existing.get((booking.pk, member.pk)) or CourseEvaluation()
                evaluation.booking = booking
                evaluation.member = member
                evaluation.coach = reservation.preferred_coach
                course['evaluations'].append(self.get_serializer(evaluation, context=context).data)
        return Response({'code': 200, 'data': {'list': courses}})

    @course_completion.mapping.patch
    def confirm_completion(self, request, *args, **kwargs):
        if not isinstance(request.data, dict):
            raise ValidationError('請指定要確認完課的課程')
        reservation_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(request.data.get('reservation_id'))
        reservation = get_object_or_404(coach_course_reservations(request.tenant, request.user), pk=reservation_id)
        return _complete_course_response(request, reservation.group_id, reservation_id, as_coach=True)

    @action(detail=False, methods=['patch'], url_path=r'lesson-assessment/(?P<booking_id>[0-9]+)/(?P<member_id>[0-9]+)')
    @transaction.atomic
    def lesson_assessment(self, request, booking_id, member_id, *args, **kwargs):
        if not isinstance(request.data, dict):
            raise ValidationError('請提供要儲存的評量內容')
        identifier = IntegerField(min_value=1, max_value=2**63 - 1)
        booking_id = identifier.run_validation(booking_id)
        member_id = identifier.run_validation(member_id)
        scope = coach_course_reservations(request.tenant, request.user)
        booking = get_object_or_404(Booking.objects.live().select_related('reservation'), pk=booking_id, reservation__in=scope)
        # Keep rubric edits and completion/cancellation ordered with this write.
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        group = get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=booking.reservation.group_id, client=request.tenant)
        reservation = get_object_or_404(scope.select_for_update(), pk=booking.reservation_id, group=group)
        booking = get_object_or_404(reservation.bookings.live(), pk=booking_id)
        member = get_object_or_404(members_for_booking(booking), pk=member_id, is_active=True)
        now = timezone.now()
        course_zone = course_timezone(reservation)
        paid = reservation.status == 'completed' or group.payments.live().filter(status='paid').exists()
        draft_reason = evaluation_draft_block_reason(reservation, booking, paid, now, course_zone)
        if draft_reason:
            return Response({'code': 400, 'msg': draft_reason}, status=400)

        # A submitted assessment requires an explicit, validated completion timestamp.
        # The legacy attachment-only payload never edits the assessment.
        submitting = request.data.get('completed_at') is not None
        media_only = set(request.data) == {'new_media'}
        saving_draft = not (submitting or media_only)
        if saving_draft and 'new_media' in request.data:
            return Response({'code': 400, 'msg': '評量草稿不能加入課程附件'}, status=400)
        if not saving_draft:
            bookings = list(reservation.bookings.live())
            reason = (
                evaluation_end_block_reason(bookings, now, course_zone) if reservation.status == 'completed'
                else course_completion_block_reason(reservation, bookings, paid, now, course_zone)
            )
            if reason:
                return Response({'code': 400, 'msg': reason}, status=400)

        evaluation, _ = CourseEvaluation.objects.get_or_create(
            booking=booking, member=member, defaults={'coach': reservation.preferred_coach},
        )
        if saving_draft and evaluation.completed_at:
            return Response({
                'code': 'evaluation_already_submitted', 'msg': '這份評量已送出，不能再儲存為草稿',
            }, status=400)
        if evaluation.coach_id != reservation.preferred_coach_id:
            if reservation.status == 'completed':
                raise NotFound('找不到這筆學員評量')
            sync_pending_assessment_coach(reservation)
            evaluation.coach = reservation.preferred_coach
        serializer = self.get_serializer(
            evaluation, data=request.data, partial=True,
            context={
                **self.get_serializer_context(), 'allow_unconfirmed_assessment': True,
                'save_coach_draft': saving_draft,
            },
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class InsuranceRecordAdminViewSet(PayrollCsrfMixin, RetrieveModelMixin, UpdateModelMixin, GenericViewSet):
    serializer_class = InsuranceRecordAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'insurance_records'
    _list_timing = None

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if self._list_timing is not None:
            timing_id = self._list_timing.emit(response.status_code)
            if timing_id is not None:
                response[INSURANCE_TIMING_HEADER] = timing_id
        return response

    def _measure_list_phase(self, phase):
        return self._list_timing.measure(phase) if self._list_timing is not None else nullcontext()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        profile = staff_profile(request.user, getattr(request, 'tenant', None))
        # The last two check for an insurance officer themselves, including a combined assistant position.
        own_check = ('reminder', 'processing', 'extra_days', 'sync_reviewed')
        if request.method not in SAFE_METHODS and self.action not in own_check and not request.user.is_superuser and profile and profile.role == 'assistant':
            raise PermissionDenied('行政小幫手僅能查看保險與聲明書，不能修改或標記完成')

    def get_serializer_class(self):
        # Personal data and signed snapshots are fetched only after opening
        # one authorized record; keep bulk lists limited to status summaries.
        if self.action == 'retrieve':
            return InsuranceRecordDetailAdminSerializer
        return self.serializer_class

    def _campus_scoped(self, queryset, field='reservation__group__campus_id'):
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            return queryset.filter(**{f'{field}__in': _campus_ids(self.request)})
        return queryset

    def get_queryset(self):
        qs = exclude_test_orders(evidence_members(), 'reservation__group').filter(
            reservation__group__client=self.request.tenant,
        ).select_related(
            'user', 'guardian', 'learner', 'reservation__group__campus', 'reservation__group__client'
        )
        qs = prefetch_member_origins(qs)
        if self.action in ('list', 'retrieve'):
            qs = with_insurance_history(qs)
        qs = self._campus_scoped(qs)
        params = self.request.query_params
        snowland_list = self.action == 'list' and self.request.tenant.internal_code == 'snowland'
        # The paginated SnowLand list evaluates completion with its shared waiver context.
        if not snowland_list or params.get('export') == 'csv':
            qs = self._filter_document_completion(qs, None if snowland_list else params.get('status'))
        if self.action == 'list' and not snowland_list and params.get('include_ineligible') != '1':
            qs = qs.exclude(insurance_processing_status='ineligible')
        # The list applies processing_status, search and course_date after the
        # status summary so it can report the unfiltered total and calendar.
        if self.action == 'list':
            # The list reads every in-scope row; the signed waiver text is only
            # shown by retrieve, so keep that TEXT column out of the bulk query.
            qs = qs.defer('waiver_document_snapshot')
        # Every join above is a forward FK and history checks are EXISTS
        # subqueries, so each member is one row without DISTINCT.  Do not order
        # by a related booking date join: that would repeat a member per course
        # day.  Course dates are read through scalar subqueries instead.
        if self.action == 'list':
            qs = self._with_course_date_order(qs)
            course_date = self._course_date_param(self.request)
            if isinstance(course_date, date):
                # An extra day lists the order's members, but not those of a course group without a
                # live session (cancelled or emptied) while the order still has a live one.
                # Only a group that still has a live session counts; with none, the order is listed as before.
                # Same live-session definition as order_class_dates(), so an archived group never counts.
                live_group = Exists(Booking.objects.live().filter(
                    reservation__group_id=OuterRef('reservation__group_id'),
                ).exclude(reservation__status__in=('cancelled', 'deleted')))
                qs = qs.annotate(on_course_date=Exists(
                    self._live_course_bookings().filter(date=course_date)
                ) | ((Exists(self._live_course_bookings()) | ~live_group)
                     & Exists(InsuranceExtraDay.objects.filter(
                         group_id=OuterRef('reservation__group_id'), date=course_date, removed_at__isnull=True,
                     ))))
            return qs.order_by(
                F('next_course_date').asc(nulls_last=True),
                F('last_course_date').desc(nulls_last=True),
                'id',
            )
        return qs.order_by('id')

    def _filter_document_completion(self, qs, status_filter):
        from booking.legal_documents import get_current_waiver
        from booking.pre_course_questions import section_questions

        document = get_current_waiver(self.request.tenant)
        current_version = document['version']
        stale_signature = Q(waiver_resign_required=True) | (Q(waiver_signature__isnull=False) & ~Q(waiver_signature='') & ~Q(waiver_document_version=current_version))
        insurance_questions = section_questions(document, 'insurance')
        # A cross-course copy left for staff keeps the record in the to-do list.
        sync_pending = Q(pre_course_answers__has_key=PENDING_KEY)
        stale_insurance = Q(pk__in=[])
        if any(question['required'] for question in insurance_questions):
            same_schema = Q(pre_course_answers__insurance__questions=insurance_questions)
            stale_insurance = ~Q(pre_course_answers__insurance__has_key='questions') | ~same_schema
        if status_filter == 'missing':
            return qs.filter(Q(insurance_completed_at__isnull=True) | Q(waiver_completed_at__isnull=True) | stale_signature | stale_insurance | sync_pending)
        if status_filter == 'completed':
            return qs.filter(insurance_completed_at__isnull=False, waiver_completed_at__isnull=False).exclude(stale_signature | stale_insurance).exclude(sync_pending)
        return qs

    INSURANCE_PAGE_SIZE = 20
    PAGING_REQUIRED_MSG = '系統已更新，請重新整理頁面'
    _ISO_DAY = re.compile(r'^\d{4}-\d{2}-\d{2}$')

    @staticmethod
    def _live_course_bookings():
        """Bookings that count as course days, matching insurance_course_dates()."""
        mapped = current_origins().filter(booking__reservation_id=OuterRef('reservation_id'), booking__is_deleted=False)
        matched = live_origins().filter(booking_id=OuterRef('pk'), original_member_id=OuterRef(OuterRef('pk')))
        return Booking.objects.live().filter(
            (Q(reservation_id=OuterRef('reservation_id')) & ~Exists(mapped)) | Exists(matched),
        ).exclude(reservation__status__in=('cancelled', 'deleted'))

    @classmethod
    def _with_course_date_order(cls, qs):
        # Nearest course first: the earliest course day from today on; rows
        # whose days are all past follow, most recent first; rows without any
        # live course day go last.  Ties break on id.
        today = timezone.localdate()
        mapped = current_origins().filter(booking__reservation_id=OuterRef('reservation_id'), booking__is_deleted=False)
        legacy = Booking.objects.live().filter(reservation_id=OuterRef('reservation_id')).filter(
            ~Exists(mapped),
        ).exclude(reservation__status__in=('cancelled', 'deleted'))
        linked = live_origins().filter(original_member_id=OuterRef('pk'))

        def boundary(bookings, origins, order):
            # Start each branch from its own relationship. Duplicate dates
            # cannot change either of the two date extrema.
            days = bookings.order_by().annotate(sort_day=F('date')).values('sort_day').union(
                origins.order_by().annotate(sort_day=F('booking__date')).values('sort_day'),
                all=True,
            )
            return Subquery(days.order_by(order)[:1], output_field=DateField())

        return qs.annotate(
            next_course_date=boundary(legacy.filter(date__gte=today), linked.filter(booking__date__gte=today), 'sort_day'),
            last_course_date=boundary(legacy.filter(date__lt=today), linked.filter(booking__date__lt=today), '-sort_day'),
        )

    @classmethod
    def _course_date_param(cls, request):
        """Parsed course_date, None when absent, or 'invalid' when no course day can match it."""
        raw = (request.query_params.get('course_date') or '').strip()
        if not raw:
            return None
        if cls._ISO_DAY.match(raw):
            try:
                return date.fromisoformat(raw)
            except ValueError:
                pass
        return 'invalid'

    @staticmethod
    def _insurance_summary(evaluator, member):
        """Fields needed to filter, count and export one row, without the page payload."""
        dates = evaluator.get_course_dates(member)
        return {
            'member': member,
            'order_id': member.reservation.group_id,
            'member_name': evaluator.get_member_name(member),
            'sn': evaluator.get_sn(member),
            'order_number': member.reservation.group.order_number,
            'campus_name': member.reservation.group.campus.name if member.reservation.group.campus_id else '',
            'course_dates': [str(day) for day in dates],
            'evidence_dates': dates,
            'insurance_qualification': evaluator.get_insurance_qualification(member, dates=dates),
            'insurance_processing_status': member.insurance_processing_status,
            'insurance_completed_at': member.insurance_completed_at,
            'insurance_id_needs_review': evaluator.get_insurance_id_needs_review(member),
            'insurance_requires_update': evaluator.get_insurance_requires_update(member),
            'insurance_sync_pending': evaluator.get_insurance_sync_pending(member),
            'waiver_completed_at': member.waiver_completed_at,
            'waiver_requires_resign': evaluator.get_waiver_requires_resign(member),
        }

    @staticmethod
    def _summary_ineligible(row):
        qualification = row['insurance_qualification']
        return (qualification['status'] if qualification else row['insurance_processing_status']) == 'ineligible'

    def _filtered_summaries(self, request, context):
        """Apply every list filter once on lightweight summaries.

        Return the unfiltered scoped rows for whole-order counts, then the
        status, search/processing and course-date stages for the list response.
        """
        from booking.insurance_eligibility import insurance_exempt

        params = request.query_params
        evaluator = self.get_serializer_class()(context=context)
        # QuerySet.__iter__ evaluates the query and prefetches before yielding rows.
        with self._measure_list_phase('list_query_ms'):
            members = iter(self.get_queryset())
        scoped_rows = [self._insurance_summary(evaluator, member) for member in members]
        rows = scoped_rows
        status_filter = params.get('status')
        if request.tenant.internal_code == 'snowland':
            if params.get('include_ineligible') != '1':
                rows = [row for row in rows if not insurance_exempt(row['insurance_qualification'])]
            if status_filter in {'missing', 'completed'}:
                rows = [row for row in rows if (status_filter == 'completed') == bool(
                    row['waiver_completed_at'] and not row['waiver_requires_resign']
                    and not row['insurance_sync_pending']
                    and (insurance_exempt(row['insurance_qualification']) or (
                        row['insurance_completed_at'] and not row['insurance_id_needs_review']
                        and not row['insurance_requires_update']
                    ))
                )]
        status_rows = rows
        processing_status = params.get('processing_status')
        if processing_status == 'ineligible':
            rows = [row for row in rows if self._summary_ineligible(row)]
        elif processing_status in dict(MemberDetail.INSURANCE_PROCESSING_CHOICES):
            rows = [row for row in rows if row['insurance_processing_status'] == processing_status]
        search = (params.get('search') or '').strip().lower()
        if search:
            rows = [row for row in rows if search in ' '.join(
                row[key] or '' for key in ('member_name', 'sn', 'order_number', 'campus_name')
            ).lower()]
        filtered_rows = rows
        course_date = self._course_date_param(request)
        if course_date == 'invalid':
            rows = []
        elif course_date:
            # get_queryset() marked the day's members in SQL (on_course_date).
            rows = [row for row in rows if row['member'].on_course_date]
        return scoped_rows, status_rows, filtered_rows, rows

    @classmethod
    def _insurance_calendar(cls, rows):
        """Per-day counts matching the console calendar legend.

        An officer-added insurance day lists the order's members, so it counts them too.
        """
        calendar = {}
        extra_days = {}
        for group_id, day in InsuranceExtraDay.objects.filter(
            group_id__in={row['order_id'] for row in rows}, removed_at__isnull=True,
        ).values_list('group_id', 'date'):
            extra_days.setdefault(group_id, set()).add(str(day))
        live_groups = set(order_class_dates(extra_days))
        for row in rows:
            own = set(row['course_dates'])
            # Same rule as record_extra_days(): a group with no class day of its own gets none
            # while another group of the order still has one.
            hidden = not own and row['order_id'] in live_groups
            days = own | (set() if hidden else extra_days.get(row['order_id'], set()))
            qualification = row['insurance_qualification'] or {}
            needs_insurance = (qualification.get('status') != 'ineligible'
                               and qualification.get('reason') != 'needs_manual_review')
            missing = needs_insurance and (not row['insurance_completed_at'] or row['insurance_id_needs_review'])
            insured = row['insurance_processing_status'] == 'insured'
            ineligible = cls._summary_ineligible(row)
            for day in days:
                counts = calendar.setdefault(day, {
                    'total': 0, 'missing': 0, 'filled': 0, 'outstanding': 0, 'insured': 0, 'ineligible': 0,
                })
                counts['total'] += 1
                counts['missing'] += int(missing)
                counts['filled'] += int(needs_insurance and not missing)
                counts['insured'] += int(insured)
                counts['ineligible'] += int(ineligible)
                counts['outstanding'] = counts['total'] - counts['insured'] - counts['ineligible']
        return dict(sorted(calendar.items()))

    def list(self, request, *args, **kwargs):
        params = request.query_params
        if params.get('export') != 'csv' and not params.get('page_size'):
            # Release 62 and older tabs ask for the whole list without paging.
            # Answer before reading any row: a silent first page would hide
            # most course days from that tab's calendar.
            return Response({'code': 400, 'msg': self.PAGING_REQUIRED_MSG, 'error': 'paging_required'},
                            status=status.HTTP_400_BAD_REQUEST)
        if (request.method == 'GET' and request.path_info == INSURANCE_LIST_ROUTE
                and request.tenant.internal_code == 'snowland' and params.get('export') != 'csv'):
            self._list_timing = InsuranceListTiming()
        context = {**self.get_serializer_context(), 'insurance_access': insurance_record_access(request), 'waiver_documents': {}}
        scoped_rows, status_rows, filtered_rows, rows = self._filtered_summaries(request, context)
        course_date = self._course_date_param(request)
        snowland = request.tenant.internal_code == 'snowland'
        if params.get('export') == 'csv':
            return self._export_summary(rows, params, snowland=snowland)

        try:
            page = max(int(params.get('page', 1)), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = min(max(int(params.get('page_size', self.INSURANCE_PAGE_SIZE)), 1), 100)
        except (TypeError, ValueError):
            page_size = self.INSURANCE_PAGE_SIZE
        total = len(rows)
        total_pages = (total + page_size - 1) // page_size if total else 0
        if total_pages and page > total_pages:
            page = total_pages
        if not total_pages:
            page = 1
        start = (page - 1) * page_size
        page_members = [row['member'] for row in rows[start:start + page_size]]
        serializer = self.get_serializer_class()(page_members, many=True, context=context)
        enabled, _ = insurance_eligibility_settings(request.tenant)
        with self._measure_list_phase('page_serializer_ms'):
            data = serializer.data
        with self._measure_list_phase('order_summary_ms'):
            order_summaries = self._add_order_summaries(data, context, scoped_rows=scoped_rows if snowland else None)
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'list': data,
            'total': total,
            'page': page,
            'page_size': page_size,
            'total_pages': total_pages,
            'base_total': len(status_rows),
            'calendar': self._insurance_calendar(filtered_rows),
            'insurance_eligibility_enabled': enabled,
            'order_summaries': order_summaries,
            'can_manage_extra_days': self._is_insurance_officer(),
            # Orders with a learner row on any page, so the console can tell
            # summary-only orders apart without loading the whole list.
            'listed_order_ids': sorted({row['member'].reservation.group_id for row in filtered_rows}),
            'day_order_ids': sorted({row['member'].reservation.group_id for row in rows}) if course_date else [],
        }})

    def _is_insurance_officer(self):
        # Insurance staff and headquarters only; the tenant opt-in for administrators does not apply here.
        return can_change_insurance_eligibility(self.request.user, self.request.tenant, False)

    def _add_order_summaries(self, rows, context, *, scoped_rows=None):
        """Read-only whole-order summaries for every authorized order with a live session.

        Orders without learner rows are included. List filters do not change the numbers.
        """
        from booking.insurance_eligibility import insurance_operation_block

        # Only course groups with a live session count; they may not have learner rows yet.
        sessions = self._campus_scoped(exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
            reservation__group__client=self.request.tenant,
        )).exclude(reservation__status__in=['cancelled', 'deleted'])
        orders, dates, booked = {}, defaultdict(set), {}
        session_ids = set()
        for session_id, order_id, reservation_id, people, day, created_at, order_number, campus_name in sessions.values_list(
            'pk',
            'reservation__group_id', 'reservation_id', 'reservation__number_of_people', 'date',
            'reservation__group__created_at', 'reservation__group__order_number', 'reservation__group__campus__name',
        ):
            session_ids.add(session_id)
            orders[order_id] = {
                'order_id': order_id, 'sn': insurance_order_sn(order_id, created_at),
                'order_number': order_number, 'campus_name': campus_name or '',
            }
            dates[order_id].add(day)
            booked[reservation_id] = (order_id, people)
        # An order that lost every class day keeps its extra days visible for staff to check.
        for order_id, summary in self._recorded_extra_day_orders().items():
            orders.setdefault(order_id, summary)
        member_summaries = {}
        if scoped_rows is None:
            linked = live_origins().filter(booking__in=sessions, original_member_id=OuterRef('pk'))
            members = list(prefetch_member_origins(with_insurance_history(exclude_test_orders(evidence_members(), 'reservation__group').filter(
                Q(reservation_id__in=sessions.values('reservation_id')) | Exists(linked),
                reservation__group__client=self.request.tenant,
            )).select_related(
                'user', 'guardian', 'learner', 'reservation__group__campus', 'reservation__group__client',
            ).defer('waiver_document_snapshot').order_by('id')))
        else:
            # The SnowLand list already loaded the evidence in the same tenant/campus scope.
            # Match whole-order membership against live sessions before applying any list filters.
            for summary in scoped_rows:
                member = summary['member']
                if member.reservation_id in booked or any(
                    origin.booking_id in session_ids for origin in member.live_lesson_origins
                ):
                    member_summaries[member.pk] = summary
            members = [summary['member'] for summary in member_summaries.values()]
        # Evaluate only the fields the counts need, sharing the list's permission
        # and waiver caches, instead of serializing every member in full.
        evaluator = self.get_serializer_class()(context=context)
        # One bound learner counts once per order however many course groups they are in.
        person = {
            member.pk: ('learner', bound_learner_id(member)) if bound_learner_id(member) else ('member', member.pk)
            for member in members
        }
        pending, closed = defaultdict(set), defaultdict(set)
        for member in members:
            summary = member_summaries.get(member.pk)
            qualification = summary['insurance_qualification'] if summary else evaluator.get_insurance_qualification(member)
            collectable = (not insurance_operation_block(qualification) if qualification
                           else member.insurance_processing_status != 'ineligible')
            if collectable and (
                not member.insurance_completed_at or evaluator.get_insurance_id_needs_review(member)
                or evaluator.get_insurance_requires_update(member)
            ):
                # Same intake cutoff that disables the reminder and completion buttons.
                if evaluator.get_insurance_cutoff_error(member, dates=summary['evidence_dates'] if summary else None):
                    counts = closed
                else:
                    counts = pending
                counts[member.reservation.group_id].add(person[member.pk])
        built = Counter(member.reservation_id for member in members)
        learners, unbuilt = Counter(), Counter()
        for reservation_id, (order_id, people) in booked.items():
            learners[order_id] += built[reservation_id]
            unbuilt[order_id] += max(people - built[reservation_id], 0)
        # Extra days belong to the whole order, so its dates ignore the viewer's list filters.
        class_dates = order_class_dates(list(orders))
        extra_days = extra_days_by_order(list(orders), class_dates)
        cutoff = insurance_cutoff_date(self.request.tenant)
        addable = {order_id: addable_days(class_dates.get(order_id, set()), cutoff) for order_id in orders}
        locked = locked_order_ids([order_id for order_id in orders if addable[order_id] or extra_days.get(order_id)])
        for order_id, summary in orders.items():
            summary.update(
                order_course_dates=[day.isoformat() for day in sorted(dates[order_id])],
                order_pending_count=len(pending[order_id]),
                # Still collectable in any course group means pending, not closed.
                order_cutoff_missing_count=len(closed[order_id] - pending[order_id]),
                order_unbuilt_count=unbuilt[order_id], order_learner_count=learners[order_id],
                order_extra_days=extra_days.get(order_id, []),
                order_addable_days=[day.isoformat() for day in addable[order_id]],
                order_extra_days_locked=order_id in locked,
            )
        for row in rows:
            summary = orders.get(row['order_id'], {})
            row['order_course_dates'] = summary.get('order_course_dates', [])
            row['order_extra_days'] = record_extra_days(
                summary.get('order_extra_days', []), row['course_dates'], summary.get('order_course_dates'),
            )
            for key in ('order_pending_count', 'order_cutoff_missing_count', 'order_unbuilt_count'):
                row[key] = summary.get(key, 0)
        return list(orders.values())

    def _recorded_extra_day_orders(self):
        """Orders in the viewer's school and campuses that have an active extra day, with or without learners."""
        recorded = exclude_test_orders(InsuranceExtraDay.objects.filter(
            removed_at__isnull=True, group__client=self.request.tenant, group__is_deleted=False,
        ), 'group')
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            recorded = recorded.filter(group__campus_id__in=_campus_ids(self.request))
        return {
            order_id: {'order_id': order_id, 'sn': insurance_order_sn(order_id, created_at),
                       'order_number': order_number, 'campus_name': campus_name or ''}
            for order_id, created_at, order_number, campus_name in recorded.order_by('group_id').values_list(
                'group_id', 'group__created_at', 'group__order_number', 'group__campus__name',
            )
        }

    def _export_summary(self, records, params, *, snowland):
        from .dashboard_reports import csv_report

        date = (params.get('course_date') or '').strip()
        search = (params.get('search') or '').strip().lower()
        labels = dict(MemberDetail.INSURANCE_PROCESSING_CHOICES)
        rows = [['學員', '訂單編號', '校區', '課程日期', '投保進度']]
        if snowland:
            rows[0].append('投保資格')
        rows[0].append('加保日')
        recorded = self._recorded_extra_day_orders()
        order_ids = list({record['order_id'] for record in records} | set(recorded))
        class_dates = order_class_dates(order_ids)
        extra_days = extra_days_by_order(order_ids, class_dates)

        def extras_text(extras):
            return '、'.join(f"{item['date']}（{item['note']}）" if item['note'] else item['date'] for item in extras)

        shown = set()  # Orders whose extra days a learner row already carries.
        for record in records:
            course_dates = [str(course_date) for course_date in record['course_dates']]
            extras = record_extra_days(
                extra_days.get(record['order_id'], []), course_dates, class_dates.get(record['order_id']),
            )
            rows.append([
                record['member_name'], record['sn'] or record['order_number'], record['campus_name'],
                '、'.join(record['course_dates']), labels.get(record['insurance_processing_status'], '待行政確認'),
            ])
            if snowland:
                rows[-1].append(record['insurance_qualification']['label'])
            rows[-1].append(extras_text(extras))
            if extras:
                shown.add(record['order_id'])
        with_learners = set(MemberDetail.objects.live().filter(
            reservation__group_id__in=list(recorded),
        ).values_list('reservation__group_id', flat=True))
        for order_id, summary in recorded.items():
            if order_id in shown:
                continue
            course_dates = [day.isoformat() for day in sorted(class_dates.get(order_id, set()))]
            extras = extra_days.get(order_id, [])
            if date and date not in course_dates and date not in [item['date'] for item in extras]:
                continue
            if search and search not in f"{summary['sn']} {summary['order_number']} {summary['campus_name']}".lower():
                continue
            label = '尚無學員資料（目前篩選下無符合學員）' if order_id in with_learners else '尚無學員資料'
            rows.append([
                label, summary['sn'] or summary['order_number'], summary['campus_name'], '、'.join(course_dates), '',
            ])
            if snowland:
                rows[-1].append('')
            rows[-1].append(extras_text(extras))
        return csv_report(rows, 'insurance-records.csv')

    @action(detail=False, methods=['post'], url_path='extra-days')
    @transaction.atomic
    def extra_days(self, request, *args, **kwargs):
        serializer = InsuranceExtraDayInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        client = Client.objects.select_for_update().get(pk=request.tenant.pk)
        if not self._is_insurance_officer():
            raise PermissionDenied('只有保險承辦或總部管理員能設定加保日')
        # The locking read applies the list's tenant, campus and test-order scope to the order's current row.
        group = self._campus_scoped(
            exclude_test_orders(ReservationGroup.objects.live().select_for_update()), 'campus_id',
        ).filter(pk=data['order_id'], client=client).first()
        # Adding needs a live session. Cancelling needs only the recorded day, so archived sessions never strand it.
        evidence = (Booking.objects.live().filter(reservation__group=group) if data['selected']
                    else InsuranceExtraDay.objects.filter(group=group, date=data['date']))
        if not group or not evidence.exists():
            raise NotFound('找不到可設定加保日的訂單')
        try:
            set_extra_day(group, data['date'], data['selected'], request.user)
        except ExtraDayError as exc:
            return Response({'code': exc.status, 'msg': str(exc)}, status=exc.status)
        return Response({'code': 200, 'msg': '加保日已儲存（不會自動投保）',
                         'data': {'order_extra_days': extra_days_by_order([group.pk]).get(group.pk, [])}})

    @action(detail=True, methods=['post'], url_path='sync-reviewed')
    @transaction.atomic
    def sync_reviewed(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        if not self._is_insurance_officer():
            raise PermissionDenied('只有保險承辦或總部管理員能結束待處理')
        scoped = self.get_object()
        order_id = scoped.reservation.group_id
        lock_order(order_id)
        # Read again under the lock: school, campus and the place's order must still match.
        place = get_object_or_404(self.get_queryset(), pk=scoped.pk, reservation__group_id=order_id)
        seen = request.data.get('seen') if isinstance(request.data, Mapping) else None
        if not isinstance(seen, list) or not seen or not all(isinstance(item, str) for item in seen):
            return Response({'code': 409, 'msg': '請重新讀取待處理清單後再核對'}, status=409)
        has_new = clear_pending(place, seen)
        msg = '已結束你看到的待處理；另有新的待處理，請重新讀取' if has_new else '已記錄核對完成，學員資料未變更'
        return Response({'code': 200, 'msg': msg, 'data': {'has_new_markers': has_new}})

    @action(detail=True, methods=['get'], url_path='document-number')
    @sensitive_variables()
    def document_number(self, request, *args, **kwargs):
        from booking.insurance_eligibility import insurance_operation_block, member_insurance_eligibility

        # Existing authorized detail readers can copy the number for manual submission.
        if request.tenant.internal_code != 'snowland':
            raise Http404
        if not user_has_admin_permission(request.user, 'insurance_records', request.tenant):
            raise PermissionDenied('沒有查閱保險證件的權限')
        member = self.get_object()
        blocked = insurance_operation_block(member_insurance_eligibility(member)[0])
        if blocked:
            return Response({'code': 409, 'msg': f'{blocked}，無法複製投保證號'}, status=409)
        number = (member.insurance_data or {}).get('id_number') or ''
        return Response({'id_number': number}, headers={'Cache-Control': 'no-store'})

    @action(detail=True, methods=['post'], url_path='correct-document')
    @transaction.atomic
    @sensitive_variables()
    def correct_document(self, request, *args, **kwargs):
        from booking.models import InsuranceIdentityCorrection

        client = Client.objects.select_for_update().get(pk=request.tenant.pk)
        if not can_correct_insurance_id(request.user, client):
            raise PermissionDenied('沒有更正保險證件的權限')
        member = self.get_object()
        get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=member.reservation.group_id, client=client)
        member = get_object_or_404(evidence_members().select_for_update(), pk=member.pk)
        serializer = InsuranceIdentityCorrectionInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        corrected = serializer.validated_data
        existing = member.insurance_data or {}
        version = identity_version(existing)
        if version != corrected['expected_version']:
            return Response({'msg': ID_CONFLICT}, status=409)
        if member.reservation.status in {'cancelled', 'deleted'} and not evidence_dates(member):
            return Response({'msg': '此課程已取消，無法更正保險證件'}, status=409)
        if not existing.get('id_number') and insurance_intake_closed(member, insurance_cutoff_date(client)):
            return Response({'msg': INSURANCE_CUTOFF_MESSAGE}, status=400)
        if identity_changes_locked(member, has_deduction=identity_deductions(client.pk).filter(
            member_record_id=member.pk,
        ).exists()):
            return Response({'msg': ID_LOCKED}, status=409)
        changes = {}
        for key in ('id_type', 'id_number'):
            previous = existing.get(key)
            if previous != corrected[key]:
                before, after = previous, corrected[key]
                if key == 'id_number':
                    before, after = mask_id_number(before), mask_id_number(after)
                elif before not in ID_TYPES:
                    before = None
                changes[key] = {'before': before, 'after': after}
        if not changes:
            return Response({'msg': '證件資料相同，請核對要更正的內容'}, status=400)
        member.pre_course_answers = record_insurance_processing(member, member.pre_course_answers, 'checking')
        member.insurance_data = {**existing, 'id_type': corrected['id_type'], 'id_number': corrected['id_number'], 'id_version': version + 1}
        member.insurance_completed_at = None
        if member.insurance_processing_status != 'ineligible':
            member.insurance_processing_status = 'checking'
        member.insurance_processing_updated_at = timezone.now()
        member.insurance_processing_updated_by = request.user
        member.save(update_fields=[
            'pre_course_answers', 'insurance_data', 'insurance_completed_at', 'insurance_processing_status',
            'insurance_processing_updated_at', 'insurance_processing_updated_by',
        ])
        InsuranceIdentityCorrection.objects.create(
            member=member, actor=request.user, changes=changes,
            reason=masked_correction_reason(corrected['reason'], existing.get('id_number'), corrected['id_number']),
        )
        return Response({'msg': '證件已更正'})

    @action(detail=True, methods=['get','post'], url_path='reminder')
    def reminder(self, request, *args, **kwargs):
        from Client.models import Client
        from .insurance_reminders import InsuranceReminderInput, reminder_preview
        from .order_email_notifications import prepare_email, deliver_order_email
        member = self.get_object()
        if request.method == 'GET':
            return Response({'code':200,'data':reminder_preview(member,request.query_params.get('field'))})
        serializer = InsuranceReminderInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            # Match the existing mail publisher: tenant → group → member.
            # No locks are held while the SMTP transport runs below.
            Client.objects.select_for_update().get(pk=request.tenant.pk)
            get_object_or_404(ReservationGroup.objects.live().select_for_update(),pk=member.reservation.group_id)
            member = get_object_or_404(self.get_queryset().select_for_update(),pk=member.pk)
            preview = reminder_preview(member,data['field'])
            if preview['recipient_email'] != data['recipient_email'].strip().lower():
                return Response({'code':409,'msg':'收件人已改變，請重新開啟提醒視窗確認'},status=409)
            delivery_id = prepare_email(request,member.reservation.group,{**preview,'request_key':data['request_key']})
            delivery = NotificationDelivery.objects.get(pk=delivery_id)
            if delivery.payload.get('insurance_reminder_reservation_id') not in (None, member.reservation_id):
                from .manual_notifications import NotificationConflict
                raise NotificationConflict('此寄信識別碼屬於其他課程，請重新開啟提醒視窗')
            delivery.payload = {**delivery.payload, 'insurance_reminder_reservation_id':member.reservation_id}
            delivery.save(update_fields=['payload'])
        response_status, response = deliver_order_email(delivery_id)
        return Response(response,status=response_status)

    @action(detail=True, methods=['post'], url_path='processing')
    def processing(self, request, *args, **kwargs):
        from .admin_permissions import can_change_insurance_eligibility
        from booking.insurance_eligibility import insurance_operation_block, member_insurance_eligibility

        member = self.get_object()
        serializer = InsuranceProcessingInputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        from Client.tenant_settings import insurance_ledger_settings
        from booking.insurance_ledger import account_for_update, record_premium, replay_entry
        from .order_amendments import amendment_digest

        with transaction.atomic():
            # Match order amendments and test marking: tenant → order → learner → account.
            client = Client.objects.select_for_update().get(pk=request.tenant.pk)
            get_object_or_404(ReservationGroup.objects.live().select_for_update(), pk=member.reservation.group_id, client=client)
            get_object_or_404(self.get_queryset(), pk=member.pk)
            member = get_object_or_404(evidence_members().select_for_update(), pk=member.pk)
            previous_status = member.insurance_processing_status
            next_status = data['status']
            if 'ineligible' in (previous_status, next_status):
                enabled, allow_admin = insurance_eligibility_settings(client)
                if not can_change_insurance_eligibility(request.user, client, allow_admin):
                    raise PermissionDenied('沒有標記或復原不符投保資格的權限')
            can_deduct = user_has_admin_permission(request.user, 'insurance_ledger_deduct', client)
            fingerprint = amendment_digest({'member': member.pk, 'actor': request.user.pk, 'data': data})
            previous = replay_entry(client, data.get('idempotency_key'), fingerprint)
            if previous:
                if not can_deduct:
                    raise PermissionDenied('沒有保費帳本扣款權限。')
                return Response({'code': 200, 'msg': '此筆保費已入帳', 'data': self.get_serializer(member).data})
            if member.insurance_processing_updated_at != data['expected_updated_at']:
                return Response({'code': 409, 'msg': '投保紀錄已被更新，請重新載入後核對'}, status=409)
            if next_status == 'ineligible':
                if previous_status == 'insured':
                    return Response({'code': 400, 'msg': '已投保完成的紀錄不能直接標記為不符投保資格，請先核對原投保紀錄'}, status=400)
                if previous_status not in {'pending', 'checking', 'processing', 'ineligible'}:
                    return Response({'code': 400, 'msg': '目前的投保進度無法標記為不符投保資格，請先核對投保紀錄'}, status=400)
                if previous_status != 'ineligible' and not enabled:
                    return Response({'code': 400, 'msg': '此租戶尚未開啟不符投保資格標記'}, status=400)
                if data['premium_amount'] is not None and data['premium_amount'] > 0:
                    return Response({'code': 400, 'msg': '不符投保資格時無法新增投保金額'}, status=400)
            elif previous_status == 'ineligible' and next_status != 'checking':
                return Response({'code': 400, 'msg': '不符投保資格僅能復原為對資料中'}, status=400)
            starts_insurance = (
                next_status in {'processing', 'insured'}
                or (next_status != 'ineligible' and (data['premium_amount'] or 0) > 0)
            )
            eligibility, _ = member_insurance_eligibility(member)
            blocked = insurance_operation_block(eligibility)
            if blocked and eligibility['reason'] == 'needs_manual_review' and next_status != previous_status:
                return Response({'code': 400, 'msg': f'{blocked}，請先核對再變更投保進度'}, status=400)
            if blocked and next_status in {'processing', 'insured'} and next_status != previous_status:
                return Response({'code': 400, 'msg': f'{blocked}，無法開始或確認投保'}, status=400)
            cutoff_closed = insurance_intake_closed(member, insurance_cutoff_date(client))
            if starts_insurance and cutoff_closed:
                return Response({'code': 400, 'msg': INSURANCE_CUTOFF_MESSAGE}, status=400)
            if next_status == 'insured' and previous_status != 'insured' and not data['confirm_insured']:
                return Response({'code': 400, 'msg': '請確認已在保險公司完成投保；系統只記錄狀態，不會自動投保'}, status=400)
            if (client.internal_code == 'snowland' and next_status == 'insured' and previous_status != 'insured'
                    and not insurance_id_ready(member.insurance_data)):
                return Response({'code': 400, 'msg': ID_REQUIRED}, status=400)
            if eligibility and eligibility['status'] == 'review' and next_status == 'insured' and previous_status != 'insured':
                return Response({'code': 400, 'msg': '投保資格待核對，請先補齊出生日期、課程日期及居民證件資料'}, status=400)
            fields = ['insurance_processing_status', 'insurance_processing_updated_at', 'insurance_processing_updated_by']
            answers = record_insurance_processing(member, member.pre_course_answers, next_status)
            if answers != member.pre_course_answers:
                member.pre_course_answers = answers
                fields.append('pre_course_answers')
            if next_status != 'ineligible':
                if client.internal_code == 'snowland' and not blocked:
                    inferred = inferred_identity_fields_for_save(member, cutoff_closed=cutoff_closed)
                    if inferred:
                        member.insurance_data = {**member.insurance_data, **inferred}
                        fields.append('insurance_data')
                record_premium(member, account_for_update(client), insurance_ledger_settings(client),
                               request.user, data, fingerprint, can_deduct=can_deduct, eligibility=eligibility)
                member.insurance_premium_amount = data['premium_amount']
                member.insurance_premium_currency = data['currency']
                fields.extend(['insurance_premium_amount', 'insurance_premium_currency', 'insurance_premium_ledger_key'])
            member.insurance_processing_status = next_status
            member.insurance_processing_updated_at = timezone.now()
            member.insurance_processing_updated_by = request.user
            member.save(update_fields=fields)
        return Response({'code': 200, 'msg': '投保作業紀錄已儲存（不會自動投保）', 'data': self.get_serializer(member).data})

    @action(detail=True, methods=['post'], url_path='complete')
    @transaction.atomic
    def complete(self, request, *args, **kwargs):
        from booking.insurance_eligibility import insurance_operation_block, member_insurance_eligibility

        Client.objects.select_for_update().get(pk=request.tenant.pk)
        member = self.get_object()
        ReservationGroup.objects.live().select_for_update().get(pk=member.reservation.group_id)
        member = get_object_or_404(evidence_members().select_for_update(), pk=member.pk)
        field = request.data.get('field')
        if field not in ('insurance', 'waiver'):
            return Response({'code': 400, 'msg': '完成項目不正確'}, status=400)
        from booking.legal_documents import get_current_waiver, waiver_requires_resign
        from booking.pre_course_questions import insurance_questions_need_update
        document = get_current_waiver(request.tenant)
        if field == 'waiver' and (waiver_requires_resign(member, document) or document['questions'] and not member.waiver_signature):
            return Response({'code': 409, 'msg': '課程或文件已更新，須由會員重新簽署，不能人工標記略過'}, status=409)
        if field == 'insurance':
            blocked = insurance_operation_block(member_insurance_eligibility(member)[0])
            if blocked:
                return Response({'code': 409, 'msg': f'{blocked}，無法確認學員投保資料'}, status=409)
        if field == 'insurance' and insurance_intake_closed(member, insurance_cutoff_date(request.tenant)):
            return Response({'code': 400, 'msg': INSURANCE_CUTOFF_MESSAGE}, status=400)
        if field == 'insurance' and insurance_questions_need_update(member, document):
            return Response({'code': 409, 'msg': '請先由學員補齊保險必填題目'}, status=409)
        if field == 'insurance' and request.tenant.internal_code == 'snowland' and not insurance_id_ready(member.insurance_data):
            return Response({'code': 409, 'msg': ID_REQUIRED}, status=409)
        target = 'insurance_completed_at' if field == 'insurance' else 'waiver_completed_at'
        if not getattr(member, target):
            setattr(member, target, timezone.now())
            fields = [target]
            if field == 'insurance' and request.tenant.internal_code == 'snowland':
                inferred = inferred_identity_fields_for_save(member, cutoff_closed=False)
                if inferred:
                    member.insurance_data = {**member.insurance_data, **inferred}
                    fields.append('insurance_data')
            member.save(update_fields=fields)
        return Response({'code': 200, 'msg': '完成狀態已更新', 'data': self.get_serializer(member).data})


class CoachPayRuleAdminViewSet(PayrollCsrfMixin, ModelViewSet):
    serializer_class = CoachPayRuleAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'payroll_rules'

    def get_permissions(self):
        if self.action == 'coaches':
            self.read_permission_keys = ('payroll_statements',)
        return super().get_permissions()

    @action(detail=False, methods=['get'], url_path='coaches')
    def coaches(self, request, *args, **kwargs):
        from Coach.payroll import eligible_referral_coaches, referral_orders

        qs = Coach.objects.filter(client=request.tenant)
        allowed = set(_campus_ids(request))
        referral_campuses = defaultdict(set)
        if request.query_params.get('include_referrals') == '1':
            eligible = eligible_referral_coaches(request.tenant).values('user_id')
            for user_id, campus_id in referral_orders().filter(
                client=request.tenant, campus_id__in=allowed, referral_user_id__in=Subquery(eligible),
                referral_pending=False, referral_completion_date__isnull=False,
            ).values_list('referral_user_id', 'campus_id').order_by().distinct():
                referral_campuses[user_id].add(campus_id)
        if allowed and (
            not request.can_view_all_campuses or request.selected_campus_id is not None
        ):
            qs = qs.filter(Q(campuses__id__in=allowed) | Q(user_id__in=referral_campuses)).distinct()
        rows = []
        for coach in qs.prefetch_related('campuses').order_by('name', 'id'):
            assigned = {campus.id for campus in coach.campuses.all()}
            rows.append({
                'id': coach.id,
                'name': coach.name,
                'campus_ids': sorted(assigned),
                'referral_campus_ids': sorted(referral_campuses[coach.user_id]),
                'can_manage': bool(getattr(request, 'can_view_all_campuses', False) or (assigned and assigned.issubset(allowed))),
            })
        return Response({'code': 200, 'msg': '教練清單取得成功', 'data': {'list': rows, 'total': len(rows)}})

    def _require_manageable_coach(self, coach):
        if getattr(self.request, 'can_view_all_campuses', False):
            return
        assigned = set(coach.campuses.values_list('id', flat=True))
        if not assigned or not assigned.issubset(set(_campus_ids(self.request))):
            raise PermissionDenied('這位教練也屬於其他校區，請由總部管理員設定薪資規則')

    @transaction.atomic
    def perform_create(self, serializer):
        Coach.objects.select_for_update().get(pk=serializer.validated_data['coach'].pk)
        self._require_manageable_coach(serializer.validated_data['coach'])
        serializer.validate(dict(serializer.validated_data))
        serializer.save()

    @transaction.atomic
    def perform_update(self, serializer):
        serializer.instance = CoachPayRule.objects.select_for_update().get(pk=serializer.instance.pk)
        coach_ids = {serializer.instance.coach_id, serializer.validated_data.get('coach', serializer.instance.coach).pk}
        list(Coach.objects.select_for_update().filter(pk__in=coach_ids).order_by('pk'))
        self._require_manageable_coach(serializer.instance.coach)
        self._require_manageable_coach(serializer.validated_data.get('coach', serializer.instance.coach))
        serializer.validate(dict(serializer.validated_data))
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        instance = CoachPayRule.objects.select_for_update().get(pk=instance.pk)
        Coach.objects.select_for_update().get(pk=instance.coach_id)
        self._require_manageable_coach(instance.coach)
        instance.delete()

    def get_queryset(self):
        qs = CoachPayRule.objects.filter(coach__client=self.request.tenant).select_related('coach', 'course_type')
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(coach__campuses__id__in=_campus_ids(self.request)).distinct()
        return qs.order_by('coach__name', 'discipline', 'course_type_id')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request)


class StaffIncentiveRuleAdminViewSet(PayrollCsrfMixin, ModelViewSet):
    serializer_class = StaffIncentiveRuleAdminSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'staff_incentives'

    @action(detail=False, methods=['get'], url_path='employees')
    def employees(self, request, *args, **kwargs):
        from Control.models import UserProfile, TenantStaffMembership
        campuses = Campus.objects.filter(client=request.tenant, is_active=True, pk__in=_campus_ids(request))
        allowed_ids = set(campuses.values_list('pk', flat=True))
        ids = set(UserProfile.objects.filter(manager_client=request.tenant).values_list('user_id',flat=True))
        ids.update(TenantStaffMembership.objects.filter(client=request.tenant).values_list('user_id',flat=True))
        rows = []
        for user in User.objects.filter(pk__in=ids,is_active=True).order_by('username','pk'):
            profile = staff_profile(user,request.tenant)
            if not profile or not profile.is_manager:
                continue
            assigned = allowed_ids if _staff_all_campuses(profile) else allowed_ids.intersection(profile.campuses.values_list('pk',flat=True))
            if assigned:
                rows.append({'id': user.pk, 'name': user.get_full_name() or user.username,
                             'campus_ids': sorted(assigned)})
        return Response({'code': 200, 'msg': 'OK', 'data': {'employees': rows,
            'campuses': list(campuses.order_by('name', 'pk').values('id', 'name'))}})

    def get_queryset(self):
        qs = StaffIncentiveRule.objects.filter(campus__client=self.request.tenant).select_related('user', 'campus')
        if not self.request.can_view_all_campuses or self.request.selected_campus_id is not None:
            qs = qs.filter(campus_id__in=_campus_ids(self.request))
        return qs.order_by('campus__name', 'user__username', 'pk')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request)

    def _require_campus(self, campus):
        if not self.request.can_view_all_campuses or self.request.selected_campus_id is not None:
            if campus.pk not in _campus_ids(self.request):
                raise PermissionDenied('只能設定目前可管理校區的員工獎金')

    @transaction.atomic
    def perform_create(self, serializer):
        campus = serializer.validated_data['campus']
        User.objects.select_for_update().get(pk=serializer.validated_data['user'].pk)
        Campus.objects.select_for_update().get(pk=campus.pk)
        self._require_campus(campus)
        serializer.validate(dict(serializer.validated_data))
        serializer.save()

    @transaction.atomic
    def perform_update(self, serializer):
        serializer.instance = StaffIncentiveRule.objects.select_for_update().get(pk=serializer.instance.pk)
        user_ids = {serializer.instance.user_id, serializer.validated_data.get('user', serializer.instance.user).pk}
        list(User.objects.select_for_update().filter(pk__in=user_ids).order_by('pk'))
        campus = serializer.validated_data.get('campus', serializer.instance.campus)
        list(Campus.objects.select_for_update().filter(pk__in={campus.pk, serializer.instance.campus_id}).order_by('pk'))
        self._require_campus(serializer.instance.campus)
        self._require_campus(campus)
        serializer.validate(dict(serializer.validated_data))
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        instance = StaffIncentiveRule.objects.select_for_update().get(pk=instance.pk)
        User.objects.select_for_update().get(pk=instance.user_id)
        Campus.objects.select_for_update().get(pk=instance.campus_id)
        self._require_campus(instance.campus)
        instance.delete()


class PayrollStatementAdminViewSet(PayrollCsrfMixin, ModelViewSet):
    serializer_class = PayrollConsoleStatementSerializer
    permission_classes = [IsTenantManager]
    permission_key = 'payroll_statements'

    def get_permissions(self):
        if self.action == 'document_settings':
            self.permission_key = 'payroll_documents'
        return super().get_permissions()
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def create(self, request, *args, **kwargs):
        return Response({'code': 405, 'msg': '請使用薪資結算操作'}, status=405)

    @action(detail=True, methods=['get', 'post'], url_path='course-supplements')
    def course_supplements(self, request, *args, **kwargs):
        from Coach.payroll_supplements import (
            DuplicateCourseSupplement, supplement_choices, supplement_records, verify_course_supplement,
        )

        if request.tenant.internal_code != 'snowland':
            raise NotFound()
        statement = self.get_object()
        if statement.campus.client_id != request.tenant.pk:
            raise NotFound()
        if request.method == 'GET':
            return Response({'code': 200, 'data': {
                'records': supplement_records(statement), 'bookings': supplement_choices(statement),
            }})
        if not isinstance(request.data, dict) or not isinstance(request.data.get('note'), str):
            raise ValidationError({'note': '請輸入財務核對說明'})
        if request.data.get('verified') is not True:
            raise ValidationError({'verified': '請先確認已核對原薪資與本堂補計金額'})
        booking_id = IntegerField(min_value=1, max_value=2**63 - 1).run_validation(request.data.get('booking_id'))
        amount = IntegerField(min_value=1, max_value=10000000).run_validation(request.data.get('amount'))
        note = CharField(max_length=200).run_validation(request.data['note'])
        try:
            award_keys = ListField(child=CharField(max_length=100)).run_validation(request.data.get('award_keys', []))
            item, created = verify_course_supplement(source_statement=statement, booking_id=booking_id,
                amount=amount, note=note, actor=request.user, award_keys=award_keys,
                fees_only=request.data.get('fees_only') is True)
        except DuplicateCourseSupplement as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        status = 201 if created else 200
        return Response({'code': status, 'data': {'id': item.pk}}, status=status)

    @action(detail=True, methods=['post'], url_path='settlement')
    def settlement(self, request, *args, **kwargs):
        from Coach.payroll_settlement import save_settlement
        try:
            statement = save_settlement(self.get_object(), request.data, request.user)
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        return Response({'code': 200, 'msg': '已保存稅金與發放幣別核對結果；未進行發款',
            'data': self.get_serializer(statement).data})

    @action(detail=False, methods=['get', 'post'], url_path='document-settings')
    def document_settings(self, request, *args, **kwargs):
        from .payroll_documents import document_settings
        return document_settings(self, request)

    @action(detail=True, methods=['post'], url_path='document')
    def generate_document(self, request, *args, **kwargs):
        from .payroll_documents import generate_document
        return generate_document(self, request)

    @action(detail=True, methods=['get'], url_path='signature-file')
    def signature_file(self, request, *args, **kwargs):
        from .payroll_documents import read_signature
        return read_signature(self)

    def get_queryset(self):
        statements = with_archived_lines(PayrollStatement.objects.live(), PayrollLine)
        qs = statements.filter(coach__client=self.request.tenant, campus__client=self.request.tenant).select_related('coach', 'campus')
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(campus_id__in=_campus_ids(self.request))
        return qs.order_by('-period_start', 'coach__name')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request)

    @action(detail=True, methods=['post'])
    def publish(self, request, *args, **kwargs):
        from Coach.payroll_review import publish_statement
        statement = self.get_object()
        try:
            deadline = datetime.strptime(request.data.get('confirmation_deadline'), '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return Response({'code': 400, 'msg': '請選擇正確的確認截止日'}, status=400)
        try:
            proof = request.data.get('settlement_reviewed_at')
            if not isinstance(proof, str) or not proof:
                raise ValueError('請重新載入並核對最新的稅金與發放幣別')
            statement = publish_statement(statement, deadline, expected_reviewed_at=proof)
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        return Response({'code': 200, 'msg': '已送交教練確認；未進行發款', 'data': self.get_serializer(statement).data})

    @action(detail=True, methods=['post'])
    def withdraw(self, request, *args, **kwargs):
        from Coach.payroll_review import withdraw_statement
        try:
            statement = withdraw_statement(self.get_object())
        except ValueError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        return Response({'code': 200, 'msg': '已撤回草稿，教練端暫不顯示', 'data': self.get_serializer(statement).data})

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        statement = self.get_object()
        from booking.order_archive import archive_statement_draft
        tenant = Client.objects.select_for_update().get(pk=request.tenant.pk)
        statement = get_object_or_404(PayrollStatement.objects.live().select_for_update(), pk=statement.pk)
        if statement.status != 'draft':
            return Response({'code': 400, 'msg': '僅草稿薪資單可以刪除；已確認或已發放的紀錄須保留'}, status=400)
        archive_statement_draft(tenant, request.user, statement)
        return Response(status=204)

    @action(detail=True, methods=['post'], url_path=r'adjustments/(?P<line_id>\d+)/edit')
    def edit_adjustment(self, request, line_id=None, *args, **kwargs):
        return self._change_adjustment(request, line_id)

    @action(detail=True, methods=['post'], url_path=r'adjustments/(?P<line_id>\d+)/remove')
    def remove_adjustment(self, request, line_id=None, *args, **kwargs):
        return self._change_adjustment(request, line_id, delete=True)

    def _change_adjustment(self, request, line_id, delete=False):
        from Coach.payroll import change_payroll_adjustment
        statement = self.get_object()
        try:
            statement = change_payroll_adjustment(statement=statement, line_id=line_id,
                description=request.data.get('description', ''), amount=request.data.get('amount'), delete=delete)
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        return Response({'code': 200, 'msg': '手動項目已刪除' if delete else '手動項目已修改', 'data': self.get_serializer(statement).data})

    @action(detail=True, methods=['post'], url_path='adjustments')
    def adjustments(self, request, *args, **kwargs):
        from Coach.payroll import add_payroll_adjustment
        try:
            statement = self.get_object()
            add_payroll_adjustment(
                statement=statement,
                description=request.data.get('description', ''),
                amount=request.data.get('amount'),
            )
            statement.refresh_from_db()
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
        return Response({'code': 200, 'msg': '已加入手動項目', 'data': self.get_serializer(statement).data})

    @action(detail=False, methods=['post'])
    def calculate(self, request, *args, **kwargs):
        from .payroll_batches import PayrollRestoreConfirmation, calculate_payroll_item

        allow_empty_draft = request.data.get('allow_empty_draft') is True
        if 'allow_empty_draft' in request.data and (
            not allow_empty_draft or set(request.data) != {'coach', 'campus', 'period_start', 'period_end', 'allow_empty_draft'}
        ):
            raise ValidationError('只能在單一教練的請求中明確確認開立空白草稿')

        try:
            coach = Coach.objects.get(pk=request.data.get('coach'), client=request.tenant)
            campus = Campus.objects.get(pk=request.data.get('campus'), client=request.tenant)
            if campus.pk not in _campus_ids(request):
                raise PermissionDenied('不能結算其他校區')
            period_start = datetime.strptime(request.data.get('period_start', ''), '%Y-%m-%d').date()
            period_end = datetime.strptime(request.data.get('period_end', ''), '%Y-%m-%d').date()
            if period_end < period_start:
                raise ValueError('結束日不能早於開始日')
        except (Coach.DoesNotExist, Campus.DoesNotExist, TypeError, ValueError) as exc:
            return Response({'code': 400, 'msg': str(exc) or '請檢查教練、校區與日期'}, status=400)

        selection = {'mode': 'coaches', 'period_start': period_start, 'period_end': period_end}
        if 'restore_token' in request.data:
            if set(request.data) != {'coach', 'campus', 'period_start', 'period_end', 'restore_token'}:
                raise ValidationError('還原確認須對應一位教練及一個封存批次')
            confirmation = PayrollRestoreConfirmation(data={
                'coach_id': coach.pk, 'token': request.data['restore_token'],
            })
            confirmation.is_valid(raise_exception=True)
            selection['restore_confirmations'] = {coach.pk: confirmation.validated_data['token']}
        result, saved_id = calculate_payroll_item(
            campus, selection, coach.pk, actor=request.user, allow_empty_draft=allow_empty_draft,
        )
        if saved_id is None:
            return Response({'code': 400, 'msg': result['reason']}, status=400)
        statement = self.get_queryset().get(pk=saved_id)
        return Response({'code': 200, 'msg': '薪資已計算', 'data': self.get_serializer(statement).data})

    @action(detail=False, methods=['get'], url_path='batch-candidates')
    def batch_candidates(self, request, *args, **kwargs):
        from .payroll_batches import PayrollBatchInput, payroll_preview

        payload = PayrollBatchInput(data={
            'mode': 'campus', 'campus': request.query_params.get('campus'),
            'period_start': request.query_params.get('period_start'),
            'period_end': request.query_params.get('period_end'),
        })
        payload.is_valid(raise_exception=True)
        window = payload.validated_data
        campus = get_object_or_404(Campus.objects.filter(client=request.tenant), pk=window['campus'])
        if campus.pk not in _campus_ids(request):
            raise PermissionDenied('不能結算其他校區')
        preview = payroll_preview(campus, window['period_start'], window['period_end'], actor=request.user)
        return Response({'code': 200, 'data': preview})

    @action(detail=False, methods=['post'], url_path='batch-calculate')
    def batch_calculate(self, request, *args, **kwargs):
        from .payroll_batches import PayrollBatchInput, PayrollRestoreConfirmationRequired, calculate_payroll_batch

        payload = PayrollBatchInput(data=request.data)
        payload.is_valid(raise_exception=True)
        selection = payload.validated_data
        campus = get_object_or_404(Campus.objects.filter(client=request.tenant), pk=selection['campus'])
        if campus.pk not in _campus_ids(request):
            raise PermissionDenied('不能結算其他校區')

        try:
            results, saved_ids = calculate_payroll_batch(campus, selection, actor=request.user)
        except PayrollRestoreConfirmationRequired as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        statements = self.get_queryset().filter(pk__in=saved_ids)
        return Response({
            'code': 200, 'data': {'results': results, 'statements': self.get_serializer(statements, many=True).data},
        })


class CoachPayrollViewSet(PayrollCsrfMixin, ReadOnlyModelViewSet):
    serializer_class = PayrollStatementAdminSerializer
    permission_classes = [IsTenantCoach]
    coach_scoped = True

    def get_queryset(self):
        statements = with_archived_lines(PayrollStatement.objects.live(), PayrollLine)
        return statements.filter(coach__user=self.request.user,
            coach__client=self.request.tenant, status__in=['review', 'confirmed', 'paid']).select_related('coach', 'campus').prefetch_related('lines').order_by('-period_start', '-pk')

    def list(self, request, *args, **kwargs):
        return wrap_list(self.get_queryset(), self.get_serializer_class(), request, self.get_serializer_context())

    @action(detail=True, methods=['post'], url_path='signature', parser_classes=[MultiPartParser])
    def upload_signature(self, request, *args, **kwargs):
        from .payroll_documents import upload_signature
        return upload_signature(self, request)

    @action(detail=True, methods=['get'], url_path='signature-file')
    def signature_file(self, request, *args, **kwargs):
        from .payroll_documents import read_signature
        return read_signature(self)

    @action(detail=True, methods=['post'])
    def confirm(self, request, *args, **kwargs):
        from Coach.payroll_review import confirm_statement
        try:
            statement = confirm_statement(self.get_object(), request.user, request.data.get('review_token'))
        except ValueError as exc:
            return Response({'code': 409, 'msg': str(exc)}, status=409)
        return Response({'code': 200, 'msg': '薪資單已確認；未進行發款', 'data': self.get_serializer(statement).data})


class CanManageStaffBookingLinks(IsTenantManager):
    def has_permission(self, request, view):
        if super().has_permission(request, view):
            return True
        if request.method not in (*SAFE_METHODS, 'POST', 'PUT', 'PATCH') or not IsTenantCoach().has_permission(request, view):
            return False
        tenant = request.tenant
        if not _resolve_campus_scope(request, tenant):
            return False
        coach_campus_ids = Coach.objects.filter(user=request.user, client=tenant).values_list('campuses__id', flat=True)
        request.campus_ids = sorted(set(request.campus_ids).intersection(coach_campus_ids))
        request.can_view_all_campuses = False
        request.own_staff_booking_links_only = True
        return bool(request.campus_ids)


class StaffBookingLinkAdminViewSet(ModelViewSet):
    serializer_class = StaffBookingLinkAdminSerializer
    permission_classes = [CanManageStaffBookingLinks]
    permission_key = 'booking_links'

    def get_queryset(self):
        groups = ReservationGroup.all_objects.filter(client_id=self.request.tenant.pk).alias(
            _link_key=Replace(Lower(Cast(KeyTextTransform('staff_link_token', 'booking_contact'), ModelCharField())), Value('-'), Value('')),
        ).filter(_link_key=Cast(OuterRef('token'), ModelCharField()))
        qs = StaffBookingLink.objects.filter(client=self.request.tenant).filter(
            ~Exists(groups.filter(is_deleted=True)) | Exists(groups.live()),
        ).select_related('campus', 'created_by')
        if getattr(self.request, 'own_staff_booking_links_only', False):
            qs = qs.filter(created_by=self.request.user)
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id
        ):
            qs = qs.filter(campus_id__in=_campus_ids(self.request))
        if self.action in ('update', 'partial_update', 'destroy', 'release_hold'):
            qs = qs.select_related(None).select_for_update()
        elif self.action in ('list', 'retrieve'):
            holds = active_staff_link_holds(client_id=self.request.tenant.pk).select_related(
                'course_template', 'resort',
            ).order_by('date', 'start_time', 'pk')
            qs = qs.prefetch_related(Prefetch('capacity_holds', queryset=holds, to_attr='active_capacity_holds'))
        return qs.order_by('-created_at')

    def get_serializer_context(self):
        return {
            **super().get_serializer_context(),
            'staff_link_edit_enabled': staff_booking_link_edit_enabled(self.request.tenant),
            'can_adjust_lesson_fee': _may_adjust_lesson_coach_fee(self.request),
        }

    def _can_manage_holds(self):
        request = self.request
        return _is_headquarters(request) and all(
            user_has_admin_permission(request.user, permission, request.tenant)
            for permission in ('order_edit', 'scheduling')
        )

    def _hold_choice(self, serializer):
        choice = serializer.validated_data.pop('hold_capacity', None)
        if choice is not None and not self._can_manage_holds():
            raise PermissionDenied('僅總部管理員可設定名額保留')
        return choice

    def _hold_slots(self, snapshot):
        try:
            return private_hold_slots(self.request.tenant, snapshot)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError({'cart_snapshot': '課程日期或時段資料不正確，請重新選課'}) from exc

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        campus = serializer.validated_data['campus']
        if _campus_ids(request) and campus.id not in _campus_ids(request):
            raise PermissionDenied('不能為其他校區建立訂課連結')
        choice = self._hold_choice(serializer)
        # Price on the server, same as edits, so the stored 原小計 and the
        # quoted total match what checkout will charge from the start.
        snapshot, preview = self._price_cart(StaffBookingLink(client=request.tenant), serializer)
        from booking.staff_link_snapshot import has_staff_fee_overrides
        if has_staff_fee_overrides(snapshot) and request.data.get('expected_quote') != {
            'subtotal': preview['subtotal'], 'total': preview['total'],
        }:
            return Response({'msg': '請重新試算並確認逐堂指定費'}, status=409)
        slots = []
        transfers = []
        if choice and staff_booking_link_hold_enabled(request.tenant) and serializer.validated_data.get('is_active', True):
            slots = self._hold_slots(snapshot)
            conflicts, transfers = plan_holds(request.tenant, slots)
            if conflicts:
                return Response(slot_conflict_response(conflicts), status=409)
        link = serializer.save(
            client=request.tenant, created_by=request.user,
            cart_snapshot=snapshot, quoted_total=preview['total'],
        )
        if slots:
            create_holds(link, slots, request.user, transfers=transfers)
        return Response(serializer.data, status=201, headers=self.get_success_headers(serializer.data))

    def _edit_serializer(self, request, link, *, partial=True):
        serializer = self.get_serializer(link, data=request.data, partial=partial)
        if not serializer.context['staff_link_edit_enabled']:
            raise PermissionDenied('此學校未開放修改代客訂課連結')
        if not link.is_open:
            raise ValidationError({'msg': '這個代客訂課連結已使用或失效，無法修改'})
        serializer.is_valid(raise_exception=True)
        return serializer

    def _version_matches(self, request, link, *, default=None):
        version = request.data.get('snapshot_version', default)
        return type(version) is int and version == link.snapshot_version

    def _price_cart(self, link, serializer, *, lock_resorts=True):
        from booking.api_views import PriceCalculationError
        from booking.staff_link_snapshot import staff_cart_price_preview
        from booking.tenant_scope import require_open_booking_resorts

        snapshot = serializer.validated_data['cart_snapshot']
        campus = serializer.validated_data.get('campus') or (link.campus if link.campus_id else None)
        self._check_cart_coaches(link.client, campus, snapshot)
        try:
            require_open_booking_resorts(
                (item['resort'] for item in snapshot), client=link.client, for_update=lock_resorts,
            )
            from booking.staff_link_snapshot import approved_staff_fee_snapshot
            return staff_cart_price_preview(
                link, approved_staff_fee_snapshot(link, snapshot, self.request.user.pk),
            )
        except CoachOutsideEmployment as exc:
            raise ValidationError({'cart_snapshot': outside_employment_message(exc.coach, exc.lesson_dates)}) from exc
        except (PriceCalculationError, ValueError, KeyError, TypeError) as exc:
            raise ValidationError({'cart_snapshot': f'無法試算所選課程：{exc}'}) from exc

    def _check_cart_coaches(self, client, campus, snapshot):
        from booking.scheduler import CoachEligibilityError, require_coach_profile
        from booking.tenant_scope import selected_coach_for_school

        for item in snapshot:
            try:
                coach = selected_coach_for_school(item.get('coach'), client.pk)
            except (ValueError, AttributeError):
                continue  # Pricing reports unknown or closed coaches with its usual message.
            if not coach:
                continue
            try:
                require_coach_profile(
                    coach, client_id=client.pk, campus_id=campus.pk if campus else None,
                    language=item.get('language', 'zh') or 'zh',
                )
            except CoachEligibilityError as exc:
                raise ValidationError({'cart_snapshot': str(exc), 'reason_codes': exc.reason_codes}) from exc

    @action(detail=False, methods=['post'], url_path='preview-new')
    def preview_new(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if _campus_ids(request) and serializer.validated_data['campus'].pk not in _campus_ids(request):
            raise PermissionDenied('不能為其他校區建立訂課連結')
        _, preview = self._price_cart(StaffBookingLink(client=request.tenant), serializer, lock_resorts=False)
        return Response(preview)

    @action(detail=True, methods=['post'], url_path='preview')
    @transaction.atomic
    def preview(self, request, *args, **kwargs):
        link = self.get_object()
        if not self._version_matches(request, link, default=0):
            return Response({'msg': '連結已更新，請重新開啟修改'}, status=409)
        serializer = self._edit_serializer(request, link)
        if 'cart_snapshot' not in serializer.validated_data:
            raise ValidationError({'cart_snapshot': '請先為客人選好至少一堂課'})
        _, preview = self._price_cart(link, serializer, lock_resorts=False)
        return Response(preview)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        link = self.get_object()
        serializer = self._edit_serializer(request, link, partial=kwargs.pop('partial', False))
        choice = self._hold_choice(serializer)
        changes = {}
        preview = None
        if 'cart_snapshot' in serializer.validated_data:
            snapshot, preview = self._price_cart(link, serializer)
            if snapshot != public_staff_cart_snapshot(link.cart_snapshot, include_staff_fee=True):
                if not self._version_matches(request, link):
                    return Response({'msg': '連結已更新，請重新開啟修改'}, status=409)
                changes['snapshot_version'] = link.snapshot_version + 1
            else:
                snapshot = link.cart_snapshot
            expected = request.data.get('expected_quote')
            if expected is not None and expected != {'subtotal': preview['subtotal'], 'total': preview['total']}:
                return Response({'msg': '價格已變更，請重新試算後再儲存'}, status=409)
            changes.update(cart_snapshot=snapshot, quoted_total=preview['total'])
        elif link.cart_snapshot and serializer.validated_data.get('campus') not in (None, link.campus):
            # 只改校區、沒重送課程時，已存的課程裡指定的教練也要符合新校區。
            self._check_cart_coaches(link.client, serializer.validated_data['campus'], link.cart_snapshot)
        taking_hold = choice and staff_booking_link_hold_enabled(request.tenant)
        active = serializer.validated_data.get('is_active', True)
        new_slots = self._hold_slots(changes.get('cart_snapshot', link.cart_snapshot)) if taking_hold and active else []
        transfers = []
        if taking_hold and active:
            conflicts, transfers = plan_holds(request.tenant, new_slots, exclude_staff_link_id=link.pk)
            if conflicts:
                return Response(slot_conflict_response(conflicts), status=409)
        replace_holds = taking_hold or choice is False or not active
        holds = active_staff_link_holds(client_id=request.tenant.pk).filter(staff_link=link)
        if not replace_holds and 'cart_snapshot' in changes:
            existing = list(holds.select_related('course_template', 'resort'))
            if existing and not hold_slots_match(
                existing, self._hold_slots(changes['cart_snapshot']), link.cart_snapshot, changes['cart_snapshot'],
            ):
                raise ValidationError({'msg': '連結仍有名額保留，請由總部管理員調整或先釋放保留'})
        if replace_holds:
            release_holds(link)
        elif 'expires_at' in serializer.validated_data:
            update_hold_expiration(link, holds, serializer.validated_data['expires_at'])
        serializer.save(**changes)
        if not active:
            LogEntry.objects.create(
                user=request.user, content_type=ContentType.objects.get_for_model(link), object_id=str(link.pk),
                object_repr=f'代客訂課連結 #{link.pk}', action_flag=CHANGE, change_message='停用代客訂課連結',
            )
        if new_slots:
            create_holds(link, new_slots, request.user, transfers=transfers)
        return Response({**serializer.data, 'price_preview': preview})

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'], url_path='release-hold')
    @transaction.atomic
    def release_hold(self, request, *args, **kwargs):
        if not self._can_manage_holds():
            raise PermissionDenied('僅總部管理員可釋放名額保留')
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        link = self.get_object()
        if link.is_open:
            released = release_holds(link)
            if released:
                LogEntry.objects.create(
                    user=request.user, content_type=ContentType.objects.get_for_model(link), object_id=str(link.pk),
                    object_repr=link.title[:200], action_flag=CHANGE, change_message=f'釋放代客訂課名額保留（{released} 堂）',
                )
        return Response(self.get_serializer(link).data)

    def list(self, request, *args, **kwargs):
        response = wrap_list(self.get_queryset(), self.get_serializer_class(), request, self.get_serializer_context())
        from booking.lesson_coach_fees import policy_for
        can_manage = self._can_manage_holds()
        response.data['data'].update({
            'can_adjust_lesson_fee': _may_adjust_lesson_coach_fee(request) and policy_for(request.tenant) is not None,
            'can_create_hold': can_manage and staff_booking_link_hold_enabled(request.tenant),
            'can_release_hold': can_manage,
        })
        return response


# ==================== Customers ====================

@api_view(['GET'])
@permission_classes([IsTenantManager])
def customers_list(request, client_code):
    loyalty = request.query_params.get('workflow') == 'loyalty'
    denied = _require_admin_permission(request, 'member_loyalty' if loyalty else 'member_directory')
    if denied:
        return denied
    if loyalty:
        _require_headquarters(request)
    elif user_has_admin_permission(request.user, 'member_merge', request.tenant):
        from django.middleware.csrf import get_token
        get_token(request._request)
    """聚合 User + 預約紀錄成為 Customer"""
    # 注入 tenant（FBV 的 view kwargs 來自 client_code 參數）
    if not getattr(request, 'tenant', None):
        try:
            from Client.models import Client
            request.tenant = Client.objects.get(internal_code=client_code, is_active=True)
        except Exception:
            return Response({'code': 404, 'msg': 'Client not found'}, status=404)
    tenant = request.tenant

    # 找出所有曾在此 client 預約過的 user
    scoped_groups = exclude_test_orders(ReservationGroup.objects.live().filter(client=tenant))
    if _campus_ids(request) and (
        not request.can_view_all_campuses or request.selected_campus_id is not None
    ):
        scoped_groups = scoped_groups.filter(campus_id__in=_campus_ids(request))
    from .member_loyalty import visible_customer_ids
    from booking.models import MemberLoyaltyAccount
    from Client.models import ClientMemberProfile
    params = request.query_params
    user_ids = {uid for uid in visible_customer_ids(request, hide_archived_only=True) if uid}
    users = User.objects.filter(id__in=user_ids).order_by('pk')
    member_names = ClientMemberProfile.objects.filter(client=tenant).exclude(display_name='')

    if params.get('view') == 'merge_targets':
        # The merge picker needs every visible account but none of the order totals.
        denied = _require_admin_permission(request, 'member_merge')
        if denied:
            return denied
        rows = list(users.only('id', 'username', 'email', 'is_active'))
        names = dict(member_names.filter(user_id__in=user_ids).values_list('user_id', 'display_name'))
        flags = _customer_staff_flags([u.pk for u in rows], tenant)
        data = [{'id': u.pk, 'name': names.get(u.pk) or u.username or u.email, 'email': u.email,
                 'is_active': u.is_active, 'is_manager': flags[u.pk][0], 'is_coach': flags[u.pk][1]} for u in rows]
        return Response({'code': 200, 'msg': 'OK', 'data': {'list': data, 'total': len(data)}})

    single = params.get('id')
    if single:
        try:
            parsed = int(single)
        except (TypeError, ValueError):
            parsed = 0
        # Out-of-range ids would overflow the database integer; treat them as no match.
        users = users.filter(pk=parsed) if 1 <= parsed <= 2**63 - 1 else users.none()
    search = (params.get('search') or '').strip()
    if search:
        named = member_names.filter(user_id__in=user_ids)
        users = users.filter(
            Q(email__icontains=search)
            | Q(pk__in=named.filter(display_name__icontains=search).values('user_id'))
            | (~Q(pk__in=named.values('user_id')) & Q(username__icontains=search))
        )

    try:
        page = max(int(params.get('page', 1)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(int(params.get('page_size', 20)), 1), 100)
    except (TypeError, ValueError):
        page_size = 20
    total = users.count()
    total_pages = (total + page_size - 1) // page_size if total else 0
    if total_pages and page > total_pages:
        page = total_pages
    if not total_pages:
        page = 1
    start = (page - 1) * page_size
    page_users = list(users[start:start + page_size])
    page_ids = [u.pk for u in page_users]

    # Aggregate per page instead of querying orders, payments and learners per user.
    order_stats = {row['user_id']: row for row in scoped_groups.filter(user_id__in=page_ids).order_by().values(
        'user_id').annotate(count=Count('id'), last_visit=Max('created_at'))}
    spent = dict(Reservation.objects.live().filter(group__in=scoped_groups, group__user_id__in=page_ids).order_by().values(
        'group__user_id').annotate(total=Sum('payment_amount')).values_list('group__user_id', 'total'))
    latest_details = {}
    details = MemberDetail.objects.live().filter(
        user_id__in=page_ids, reservation__group__in=scoped_groups, reservation__group__user_id=F('user_id'),
    ).order_by('user_id', '-created_at', '-pk').values('user_id', 'age_range', 'snowboard_skills', 'ski_skills')
    for detail in details:
        latest_details.setdefault(detail['user_id'], detail)
    loyalty_accounts = {account.user_id: account for account in MemberLoyaltyAccount.objects.filter(client=tenant, user_id__in=page_ids)}
    names = dict(member_names.filter(user_id__in=page_ids).values_list('user_id', 'display_name'))
    flags = _customer_staff_flags(page_ids, tenant)

    data = []
    for u in page_users:
        stats = order_stats.get(u.pk) or {}
        last_visit = stats.get('last_visit')
        latest_md = latest_details.get(u.pk)
        data.append({
            'id': u.id,
            'name': names.get(u.pk) or u.username or u.email,
            'email': u.email,
            'phone': '',
            'total_reservations': stats.get('count', 0),
            'total_spent': spent.get(u.pk) or 0,
            'last_visit': last_visit.strftime('%Y-%m-%d') if last_visit else '',
            'age_range': latest_md['age_range'] if latest_md else '',
            'snowboard_skills': list(latest_md['snowboard_skills']) if latest_md and latest_md['snowboard_skills'] else [],
            'ski_skills': list(latest_md['ski_skills']) if latest_md and latest_md['ski_skills'] else [],
            'notes': '',
            'is_active': u.is_active,
            'is_manager': flags[u.pk][0],
            'is_coach': flags[u.pk][1],
            'loyalty': ({'alumni_verified': loyalty_accounts[u.id].alumni_verified,
                         'points': loyalty_accounts[u.id].points,
                         'previous_points': loyalty_accounts[u.id].previous_points}
                        if u.id in loyalty_accounts else None),
        })

    return Response({
        'code': 200, 'msg': 'OK',
        'data': {'list': data, 'total': total, 'page': page, 'page_size': page_size, 'total_pages': total_pages},
    })


def _customer_staff_flags(user_ids, tenant):
    """Bulk version of staff_profile(user, tenant) -> (is_manager, is_coach)."""
    from Control.models import TenantStaffMembership, UserProfile

    memberships = {row.user_id: row for row in TenantStaffMembership.objects.filter(client=tenant, user_id__in=user_ids)}
    legacy = {row.user_id: row for row in UserProfile.objects.filter(user_id__in=user_ids)}
    coaches = set(Coach.objects.filter(client=tenant, user_id__in=user_ids).values_list('user_id', flat=True))
    flags = {}
    for user_id in user_ids:
        current = memberships.get(user_id)
        profile = legacy.get(user_id)
        if current is not None:
            flags[user_id] = (bool(current.is_manager), bool(current.is_coach))
        elif profile and profile.is_manager and profile.manager_client_id == tenant.pk:
            flags[user_id] = (True, bool(profile.is_coach))
        elif profile and profile.is_coach and user_id in coaches:
            flags[user_id] = (False, True)
        else:
            flags[user_id] = (False, False)
    return flags


# ==================== Scheduling (Booking 列表) ====================

def _add_schedule_order_days(items, tenant, serializer):
    group_ids = {item['group_id'] for item in items if item['group_id'] is not None}
    if not group_ids:
        return

    # The visible list scopes the orders. Include their lessons outside the date window or still awaiting assignment.
    siblings = Booking.objects.live().filter(
        reservation__group__client=tenant,
        reservation__group_id__in=group_ids,
    ).exclude(
        reservation__status__in=('cancelled', 'deleted'),
    ).exclude(reservation__shared_course_class__status='cancelled').select_related(
        'reservation__resort', 'reservation__course_type__category', 'reservation__course_template',
    ).only(
        'date', 'course_type', 'course_name', 'reservation__group',
        'reservation__resort__display_name', 'reservation__resort__client',
        'reservation__course_type__name', 'reservation__course_type__category__name',
        'reservation__course_type__category__service_type', 'reservation__course_template__name',
    ).order_by()

    dates_by_order = defaultdict(set)
    resorts_by_order = defaultdict(dict)
    for booking in siblings.iterator():
        if serializer.get_event_type(booking) != 'course':
            continue
        group_id = booking.reservation.group_id
        dates_by_order[group_id].add(booking.date)
        resort = booking.reservation.resort
        if resort:
            resorts_by_order[group_id][resort.pk] = (
                resort.display_name if resort.client_id in (None, tenant.pk) else ''
            )

    summaries = {}
    date_indexes = {}
    for group_id in group_ids:
        dates = sorted(dates_by_order[group_id])
        date_keys = [day.isoformat() for day in dates]
        resorts = resorts_by_order[group_id]
        date_indexes[group_id] = {day: index for index, day in enumerate(date_keys, 1)}
        summaries[group_id] = {
            'order_day_count': len(dates),
            'order_dates_consecutive': bool(dates) and (dates[-1] - dates[0]).days + 1 == len(dates),
            'order_same_resort': len(resorts) <= 1,
            'order_dates': date_keys,
            'order_resort_name': next(iter(resorts.values())) if len(resorts) == 1 else '',
        }

    for item in items:
        group_id = item['group_id']
        if group_id in summaries:
            item.update(summaries[group_id])
            item['order_day_index'] = (
                date_indexes[group_id].get(item['date']) if item['event_type'] == 'course' else None
            )


def _calendar_holds(request, start_date, end_date):
    """Live 代客連結 holds for the scheduling calendar. Display only: never part of `list` or the day stats."""
    holds = active_staff_link_holds(client_id=request.tenant.pk)
    if start_date:
        holds = holds.filter(date__gte=start_date)
    if end_date:
        holds = holds.filter(date__lte=end_date)
    if not request.can_view_all_campuses or request.selected_campus_id is not None:
        holds = holds.filter(staff_link__campus_id__in=_campus_ids(request))
    holds = list(holds.select_related(
        'staff_link', 'resort', 'course_template', 'created_by',
    ).order_by('date', 'start_time', 'pk'))
    snapshots = {}
    slot_coaches = {}
    coach_ids = set()
    for hold in holds:
        if hold.staff_link_id not in snapshots:
            snapshots[hold.staff_link_id] = snapshot_slot_coaches(hold.staff_link.cart_snapshot)
        ids = snapshots[hold.staff_link_id].get(
            (hold.course_template_id, hold.date, hold.start_time, hold.end_time, hold.resort.name), set(),
        )
        slot_coaches[hold.pk] = sorted(ids)
        coach_ids |= ids
    names = dict(Coach.objects.filter(client=request.tenant, pk__in=coach_ids).values_list('pk', 'name'))
    rows = []
    for hold in holds:
        creator = hold.created_by
        rows.append({
            'id': hold.pk,
            'staff_link_id': hold.staff_link_id,
            'link_title': hold.staff_link.title,
            'campus_id': hold.staff_link.campus_id,
            'date': hold.date.isoformat(),
            'start_time': hold.start_time.strftime('%H:%M'),
            'end_time': hold.end_time.strftime('%H:%M'),
            'resort': {'id': hold.resort_id, 'name': hold.resort.display_name},
            'course_template_id': hold.course_template_id,
            'course_name': hold.course_template.name,
            'expires_at': timezone.localtime(hold.expires_at).isoformat(),
            'created_by': (creator.get_full_name() or creator.get_username()) if creator else '',
            'coaches': [{'id': pk, 'name': names[pk] or f'教練 #{pk}'} for pk in slot_coaches[hold.pk] if pk in names],
        })
    from booking.capacity import active_staff_link_coach_holds

    transfers = active_staff_link_coach_holds(client_id=request.tenant.pk)
    if start_date:
        transfers = transfers.filter(date__gte=start_date)
    if end_date:
        transfers = transfers.filter(date__lte=end_date)
    transfers = list(transfers.select_related('capacity_hold__staff_link').order_by('date', 'start_time', 'pk'))
    campus_scope = None if request.can_view_all_campuses and request.selected_campus_id is None else _campus_ids(request)
    source_campuses = dict(Reservation.objects.filter(
        pk__in={row.source_reservation_id for row in transfers}, group__client=request.tenant,
    ).values_list('pk', 'group__campus_id'))
    resorts = Resorts.objects.filter(client=request.tenant).in_bulk({row.source_resort_id for row in transfers})
    templates = CourseTemplate.objects.filter(course_type__category__client=request.tenant).in_bulk(
        {row.source_template_id for row in transfers if row.source_template_id},
    )
    names = dict(Coach.objects.filter(
        client=request.tenant, pk__in={row.coach_id for row in transfers},
    ).values_list('pk', 'name'))
    for transfer in transfers:
        hold = transfer.capacity_hold
        campus_id = source_campuses.get(transfer.source_reservation_id) or hold.staff_link.campus_id
        resort = resorts.get(transfer.source_resort_id)
        if not resort or transfer.coach_id not in names or (campus_scope is not None and campus_id not in campus_scope):
            continue
        template = templates.get(transfer.source_template_id)
        rows.append({
            'id': transfer.pk, 'kind': 'coach_transfer', 'campus_id': campus_id,
            'staff_link_id': None, 'link_title': '', 'created_by': '',
            'date': transfer.date.isoformat(), 'start_time': transfer.start_time.strftime('%H:%M'),
            'end_time': transfer.end_time.strftime('%H:%M'),
            'resort': {'id': resort.pk, 'name': resort.display_name},
            'course_template_id': template.pk if template else None, 'course_name': template.name if template else '',
            'expires_at': timezone.localtime(hold.expires_at).isoformat(),
            'coaches': [{'id': transfer.coach_id, 'name': names[transfer.coach_id] or f'教練 #{transfer.coach_id}'}],
        })
    return sorted(rows, key=lambda row: (row['date'], row['start_time']))


class BookingScheduleAdminViewSet(ReadOnlyModelViewSet):
    permission_key = 'scheduling'
    serializer_class = BookingScheduleAdminSerializer
    permission_classes = [IsTenantManager]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        context['campus_order_viewer'] = bool(profile and profile.role in ('campus_manager', 'campus_principal'))
        return context

    def _visible_date_bounds(self):
        start, end = _query_date_bounds(self.request)
        profile = staff_profile(self.request.user, getattr(self.request, 'tenant', None))
        if profile and profile.role == 'campus_manager':
            today = timezone.localdate()
            limit = today + timedelta(days=10)
            start = max(start, today) if start else today
            end = min(end, limit) if end else limit
        return start, end

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return Booking.objects.none()
        scheduled_course_q = (
            Q(reservation__preferred_coach__isnull=False) &
            Q(reservation__status__in=SCHEDULED_RESERVATION_STATUSES)
        )
        photo = photography_booking_filter()
        needs_assignment = Q(reservation__status__in=('created', 'manual_assignment_needed', 'auto_assignment_failed'))
        has_no_coach = Q(reservation__preferred_coach__isnull=True)
        unassigned_courses = (
            needs_assignment | (has_no_coach & Q(reservation__status__in=('pending_coach_confirmation', 'form_filled')))
        ) & ~photo
        qs = Booking.objects.live().filter(
            reservation__group__client=tenant,
        ).exclude(
            reservation__status__in=['deleted', 'cancelled'],
        ).exclude(reservation__shared_course_class__status='cancelled').filter(
            scheduled_course_q | (photo & ~Q(reservation__status='auto_assignment_failed')) | unassigned_courses
        ).select_related(
            'reservation',
            'reservation__resort',
            'reservation__preferred_coach',
            'reservation__group__user',
            'reservation__group__campus',
            'reservation__course_type',
            'reservation__course_type__category',
            'reservation__course_template',
            'course_template__course_type__category',
        ).annotate(
            preferred_coach_unassigned=needs_assignment & ~has_no_coach & ~photo,
        ).distinct().order_by('date', 'start_time')
        qs = _with_current_schedule_payment(qs, 'reservation__group_id', unpaid_scope=unassigned_courses)
        profile = staff_profile(self.request.user, tenant)
        if not (profile and profile.role in ('campus_manager', 'campus_principal')):
            qs = qs.annotate(is_unpaid=Q(_schedule_payment_status='unpaid')).prefetch_related(
                Prefetch(
                    'reservation__group__payments',
                    queryset=Payment.objects.live().only('reservation_group_id', 'DataJSON').order_by('-created_at', '-pk')[:1],
                    to_attr='payments_by_recency',
                ),
            )
        if _campus_ids(self.request) and (
            not self.request.can_view_all_campuses or self.request.selected_campus_id is not None
        ):
            qs = qs.filter(reservation__group__campus_id__in=_campus_ids(self.request))

        # 可選 query 參數：start, end (YYYY-MM-DD)
        start, end = self._visible_date_bounds()
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        return qs

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        items = [dict(item) for item in serializer.data]

        start_date, end_date = self._visible_date_bounds()
        history_campus_ids = (
            _campus_ids(request)
            if not request.can_view_all_campuses or request.selected_campus_id is not None
            else None
        )
        items.extend(_equipment_assistance_calendar_items(
            tenant=getattr(request, 'tenant', None),
            campus_ids=history_campus_ids,
            start_date=start_date,
            end_date=end_date,
            include_coach=True,
            scheduled_only=True,
            completed_orders_only=True,
            require_booking_scheduled=False,
        ))
        _add_schedule_order_days(items, request.tenant, serializer.child)
        items = _sort_calendar_items(items)
        daily_summary = _daily_coach_availability_summary(
            tenant=getattr(request, 'tenant', None),
            start_date=start_date,
            end_date=end_date,
            campus_ids=_campus_ids(request),
        )
        coaches, leaves = _calendar_coach_roster(
            tenant=getattr(request, 'tenant', None), start_date=start_date, end_date=end_date,
            campus_ids=_campus_ids(request),
        )
        return Response({
            'code': 200, 'msg': 'OK',
            'data': {'list': items, 'total': len(items), 'daily_summary': daily_summary,
                     'coaches': coaches, 'leaves': leaves,
                     'holds': _calendar_holds(request, start_date, end_date)},
        })

    def _coach_workload_scope(self, request):
        if not request.user.is_superuser and request.tenant_staff_profile.role != 'hq_admin':
            raise PermissionDenied('只有總部可以查看教練排課統計')
        return self._report_scope(request)

    def _report_scope(self, request):
        """Date range (<= 366 days), campus scope and optional resort for lesson reports."""
        start, end = _query_date_bounds(request)
        if not start or not end or (end - start).days >= 366:
            raise ValidationError('請選擇 366 天內的起訖日期')
        until_today = request.query_params.get('until_today', '').lower() in ('1', 'true')
        if until_today:
            end = min(end, timezone.localdate(timezone=ZoneInfo('Asia/Taipei')))
        campus_ids = _campus_ids(request) if (
            not request.can_view_all_campuses or request.selected_campus_id is not None
        ) else None
        resort = None
        resort_id = request.query_params.get('resort_id')
        if resort_id:
            if resort_id.isascii() and resort_id.isdecimal() and len(resort_id) <= 19:
                resort = workload_resorts(request.tenant, campus_ids).filter(pk=int(resort_id)).first()
            if resort is None:
                raise ValidationError({'resort_id': '請選擇目前校區可查看的雪場'})
        return {'campus_ids': campus_ids, 'start': start, 'end': end, 'resort': resort}, until_today

    @action(detail=False, methods=['get'], url_path='coach-workload')
    def coach_workload_report(self, request, *args, **kwargs):
        scope, until_today = self._coach_workload_scope(request)
        tenant_wide_access = _is_headquarters(request)
        report = coach_workload(
            tenant=request.tenant, **scope,
            schedule_statuses=SCHEDULED_RESERVATION_STATUSES,
            can_view_settings=tenant_wide_access,
        )
        report['until_today'] = until_today
        if tenant_wide_access:
            report['scheduling_metrics'] = scheduling_metrics(request.tenant, scope['start'], scope['end'])
        return Response({'code': 200, 'msg': 'OK', 'data': report})

    @action(detail=False, methods=['get'], url_path='resort-daily', permission_classes=[IsTenantAnalyticsManager])
    def resort_daily_report(self, request, *args, **kwargs):
        """Lessons and students per lesson date and resort; JSON or one CSV/XLSX download.

        Dates are lesson dates (Booking.date), read in Asia/Taipei like the
        coach workload report. The result is an aggregate capped at 366 days.
        """
        export_format = request.query_params.get('export', '')
        if export_format not in ('', 'csv', 'xlsx'):
            raise ValidationError({'export': '請選擇 CSV 或 Excel 匯出格式'})
        include_unpaid = request.query_params.get('include_unpaid', '').lower() in ('1', 'true')
        scope, _ = self._report_scope(request)
        rows = resort_daily(
            tenant=request.tenant, **scope,
            schedule_statuses=SCHEDULED_RESERVATION_STATUSES,
            include_unpaid=include_unpaid,
        )
        if export_format:
            from .dashboard_reports import resort_daily_export
            return resort_daily_export(
                rows, file_format=export_format, start=scope['start'].isoformat(), end=scope['end'].isoformat(),
                include_unpaid=include_unpaid,
            )
        return Response({'code': 200, 'msg': 'OK', 'data': {
            'start': scope['start'].isoformat(), 'end': scope['end'].isoformat(),
            'include_unpaid': include_unpaid, 'rows': rows,
        }})

    @action(detail=False, methods=['get'], url_path=r'coach-workload/(?P<coach_id>\d{1,19})/lessons')
    def coach_workload_lessons_report(self, request, coach_id=None, *args, **kwargs):
        scope, until_today = self._coach_workload_scope(request)
        coaches = Coach.objects.filter(client=request.tenant, pk=int(coach_id))
        if not request.user.is_superuser and scope['campus_ids'] is not None:
            visible_lessons = workload_lessons(
                tenant=request.tenant, **scope, schedule_statuses=SCHEDULED_RESERVATION_STATUSES,
            ).values('reservation__preferred_coach_id')
            coaches = coaches.filter(Q(campuses__pk__in=scope['campus_ids']) | Q(pk__in=visible_lessons))
        coach = coaches.first()
        if coach is None:
            raise NotFound('找不到這位教練')
        report = coach_workload_lessons(
            tenant=request.tenant, coach=coach, **scope,
            schedule_statuses=SCHEDULED_RESERVATION_STATUSES,
        )
        report['until_today'] = until_today
        return Response({'code': 200, 'msg': 'OK', 'data': report})

    @action(detail=False, methods=['get'], url_path='group-candidates')
    def group_candidates(self, request, *args, **kwargs):
        """Show cross-order class candidates without opening a class or changing payment."""
        start = _parse_date_query(request.query_params.get('start'))
        end = _parse_date_query(request.query_params.get('end'))
        if not start or not end or end < start or (end - start).days > 62:
            return Response({'code': 400, 'msg': '請提供 62 天內的有效起迄日期'}, status=400)

        visible_start, visible_end = self._visible_date_bounds()
        start = max(start, visible_start) if visible_start else start
        end = min(end, visible_end) if visible_end else end
        if start > end:
            return Response({'code': 200, 'msg': 'OK', 'data': {'list': [], 'total': 0}})

        bookings = Booking.objects.live().filter(
            reservation__group__client=request.tenant,
            reservation__group__campus_id__in=_campus_ids(request),
            reservation__course_template__billing_mode='per_person',
            date__gte=start,
            date__lte=end,
        ).exclude(reservation__status__in=['cancelled', 'deleted']).select_related(
            'reservation__group__campus', 'reservation__resort', 'reservation__course_template',
            'reservation__shared_course_class',
        ).prefetch_related('reservation__group__payments')

        profile = staff_profile(request.user, getattr(request, 'tenant', None))
        can_view_payment = not (profile and profile.role in ('campus_manager', 'campus_principal'))
        candidates = {}
        for booking in bookings:
            reservation = booking.reservation
            counts = reservation.ability_level_counts or {}
            if not counts and reservation.number_of_people > 0:
                counts = {reservation.max_ability_level or 'unknown': reservation.number_of_people}
            payments = list(reservation.group.payments.live().all())
            latest_payment = max(payments, key=lambda payment: (payment.created_at, payment.id)) if payments else None
            payment_status = latest_payment.status if latest_payment else 'unpaid'
            if payment_status in ('expired', 'refunded'):
                continue
            for level, count in counts.items():
                if not isinstance(count, int) or count <= 0:
                    continue
                key = (
                    reservation.group.campus_id, reservation.resort_id,
                    reservation.course_template_id, booking.date,
                    booking.start_time, booking.end_time, level,
                    reservation.shared_course_class_id,
                )
                shared_class = reservation.shared_course_class
                candidate = candidates.setdefault(key, {
                    'campus_id': reservation.group.campus_id,
                    'campus_name': reservation.group.campus.name if reservation.group.campus else '未分校區',
                    'resort_id': reservation.resort_id,
                    'resort_name': reservation.resort.display_name if reservation.resort else '',
                    'template_id': reservation.course_template_id,
                    'template_name': reservation.course_template.name,
                    'date': booking.date.isoformat(),
                    'start_time': booking.start_time.strftime('%H:%M'),
                    'end_time': booking.end_time.strftime('%H:%M'),
                    'ability_level': level,
                    'shared_class_id': reservation.shared_course_class_id,
                    'shared_class_status': shared_class.status if shared_class else None,
                    'opening_mode': shared_class.opening_mode if shared_class else None,
                    'minimum_students': shared_class.minimum_students if shared_class else None,
                    'registered_students': 0,
                    'assigned_students': 0,
                    'orders': [],
                })
                candidate['registered_students'] += count
                already_assigned = bool(
                    reservation.preferred_coach_id and
                    reservation.status in SCHEDULED_RESERVATION_STATUSES
                )
                if already_assigned:
                    candidate['assigned_students'] += count
                if can_view_payment:
                    candidate['paid_students'] = candidate.get('paid_students', 0) + (count if payment_status == 'paid' else 0)
                order_info = {
                    'group_id': reservation.group_id,
                    'order_number': reservation.group.order_number,
                    'students': count,
                    'already_assigned': already_assigned,
                }
                if can_view_payment:
                    order_info['payment_status'] = payment_status
                candidate['orders'].append(order_info)

        # A school may open a class before anyone books it; it still belongs on the calendar.
        if settings.SHARED_CLASS_FEATURE_ENABLED:
            empty_classes = SharedCourseClass.objects.filter(
                client=request.tenant, campus_id__in=_campus_ids(request),
                date__gte=start, date__lte=end, opening_mode='school',
                status='collecting',
            ).select_related('campus', 'resort', 'template')
            for shared_class in empty_classes:
                if shared_class.registered_students:
                    continue
                key = (
                    shared_class.campus_id, shared_class.resort_id, shared_class.template_id,
                    shared_class.date, shared_class.start_time, shared_class.end_time,
                    shared_class.ability_level, shared_class.id,
                )
                if key in candidates:
                    continue
                candidate = {
                    'campus_id': shared_class.campus_id,
                    'campus_name': shared_class.campus.name,
                    'resort_id': shared_class.resort_id,
                    'resort_name': shared_class.resort.display_name,
                    'template_id': shared_class.template_id,
                    'template_name': shared_class.template.name,
                    'date': shared_class.date.isoformat(),
                    'start_time': shared_class.start_time.strftime('%H:%M'),
                    'end_time': shared_class.end_time.strftime('%H:%M'),
                    'ability_level': shared_class.ability_level,
                    'shared_class_id': shared_class.id,
                    'shared_class_status': shared_class.status,
                    'opening_mode': 'school',
                    'minimum_students': shared_class.minimum_students,
                    'registered_students': 0,
                    'assigned_students': 0,
                    'orders': [],
                }
                if can_view_payment:
                    candidate['paid_students'] = 0
                candidates[key] = candidate

        items = sorted(candidates.values(), key=lambda row: (
            row['date'], row['start_time'], row['resort_name'],
            row['template_name'], row['ability_level'], row['campus_id'] or 0,
        ))
        return Response({'code': 200, 'msg': 'OK', 'data': {'list': items, 'total': len(items)}})

    @action(detail=False, methods=['get', 'post'], url_path='shared-classes/open')
    def open_shared_class(self, request, *args, **kwargs):
        """Headquarters may offer an empty shared class for customers to join later."""
        _require_headquarters(request)
        if not settings.SHARED_CLASS_FEATURE_ENABLED:
            if request.method == 'GET':
                return Response({'code': 200, 'msg': 'OK', 'data': {'enabled': False}})
            return Response({'code': 400, 'msg': '團體班功能尚未開放'}, status=400)

        templates = CourseTemplate.objects.filter(
            course_type__category__client=request.tenant, is_active=True,
            shared_class_enabled=True, billing_mode='per_person',
        ).prefetch_related('resorts', 'sessions').order_by('name', 'id')
        if request.method == 'GET':
            campuses = Campus.objects.filter(
                client=request.tenant, is_active=True, id__in=_campus_ids(request),
            ).prefetch_related('resorts').order_by('display_order', 'id')
            return Response({'code': 200, 'msg': 'OK', 'data': {
                'enabled': True,
                'campuses': [{
                    'id': campus.id, 'name': campus.name,
                    'resorts': [{'id': resort.id, 'name': resort.display_name} for resort in campus.resorts.all()],
                } for campus in campuses],
                'templates': [{
                    'id': template.id, 'name': template.name,
                    'resort_ids': [resort.id for resort in template.resorts.all()],
                    'minimum_students': template.shared_class_minimum_students,
                    'max_capacity': template.max_capacity,
                    'sessions': [{
                        'id': session.id,
                        'label': f'{session.start_time:%H:%M}–{session.end_time:%H:%M}',
                    } for session in template.sessions.all() if session.is_active],
                } for template in templates],
                'levels': list(SharedCourseClass._meta.get_field('ability_level').choices),
                'languages': list(SharedCourseClass._meta.get_field('language').choices),
            }})

        def positive_id(name):
            try:
                value = int(request.data.get(name))
                return value if value > 0 else None
            except (TypeError, ValueError):
                return None

        campus = Campus.objects.filter(
            id=positive_id('campus_id'), client=request.tenant,
            is_active=True, id__in=_campus_ids(request),
        ).first()
        resort = Resorts.objects.filter(id=positive_id('resort_id'), client=request.tenant).first()
        template = templates.filter(id=positive_id('template_id')).first()
        lesson_date = _parse_date_query(request.data.get('date'))
        session = CourseSession.objects.filter(
            id=positive_id('session_id'), template=template, is_active=True,
        ).first() if template else None
        level = request.data.get('ability_level')
        language = request.data.get('language') or 'zh'
        payment_timing = request.data.get('payment_timing', 'after_minimum')
        if payment_timing not in ('confirmed_opening', 'after_minimum'):
            return Response({'code': 400, 'msg': '請選擇有效的付款時點'}, status=400)
        valid_levels = {choice[0] for choice in SharedCourseClass._meta.get_field('ability_level').choices}
        valid_languages = {choice[0] for choice in SharedCourseClass._meta.get_field('language').choices}
        if not campus or not resort or not template or not session or not lesson_date or lesson_date < timezone.localdate() or (
            lesson_date == timezone.localdate() and session.start_time <= timezone.localtime().time()
        ):
            return Response({'code': 400, 'msg': '請選擇有效的校區、雪場、課程、日期與時段'}, status=400)
        if not campus.resorts.filter(pk=resort.pk).exists() or not template.resorts.filter(pk=resort.pk).exists():
            return Response({'code': 400, 'msg': '這個校區或課程沒有開放所選雪場'}, status=400)
        if (template.course_start_date and lesson_date < template.course_start_date) or (
            template.course_end_date and lesson_date > template.course_end_date
        ):
            return Response({'code': 400, 'msg': '日期不在課程開放期間'}, status=400)
        if level not in valid_levels or language not in valid_languages:
            return Response({'code': 400, 'msg': '請選擇有效的學員程度與授課語言'}, status=400)
        if template.shared_class_minimum_students > template.max_capacity:
            return Response({'code': 400, 'msg': '成班人數大於課程人數上限，請先修正模板'}, status=400)
        with transaction.atomic():
            shared_class, created = SharedCourseClass.all_objects.select_for_update().get_or_create(
                client=request.tenant, campus=campus, resort=resort, template=template,
                date=lesson_date, start_time=session.start_time, end_time=session.end_time,
                ability_level=level, language=language,
                defaults={
                    'opening_mode': 'school',
                    'minimum_students': 1 if payment_timing == 'confirmed_opening' else template.shared_class_minimum_students,
                    'max_capacity': template.max_capacity,
                },
            )
        if shared_class.is_deleted or not created:
            return Response({'code': 409, 'msg': '同校區、雪場、日期、時段及程度已有班級'}, status=409)
        return Response({'code': 200, 'msg': '已開班，客人可從訂課日曆加入湊班', 'data': {'id': shared_class.id}})

    @action(detail=False, methods=['get', 'post'], url_path=r'shared-classes/(?P<class_id>[0-9]+)/coach')
    def shared_class_coach(self, request, class_id=None, *args, **kwargs):
        """Headquarters assigns one qualified coach to every order in a ready shared class."""
        _require_headquarters(request)
        with transaction.atomic():
            if request.method == 'POST':
                Client.objects.select_for_update().get(pk=request.tenant.pk)
            shared_class = SharedCourseClass.objects.select_for_update().select_related(
                'campus', 'resort', 'template__course_type',
            ).filter(
                pk=class_id, client=request.tenant, campus_id__in=_campus_ids(request),
            ).first()
            if shared_class is None:
                return Response({'code': 404, 'msg': '找不到此校區的團體班'}, status=404)

            reservations = list(Reservation.objects.live().select_for_update().filter(
                shared_course_class=shared_class,
            ).exclude(status__in=['cancelled', 'deleted']).select_related('group').order_by('id'))
            bookings = list(Booking.objects.live().select_for_update().filter(
                reservation_id__in=[reservation.id for reservation in reservations],
            ))
            if shared_class.status != 'ready' or not reservations:
                return Response({'code': 400, 'msg': '團體班成班後才能整班指派教練'}, status=400)
            if shared_class.date < timezone.localdate() or (
                shared_class.date == timezone.localdate()
                and shared_class.start_time <= timezone.localtime().time()
            ) or any(
                reservation.status == 'completed' for reservation in reservations
            ):
                return Response({'code': 400, 'msg': '課程已開始或完課，不能直接改派教練'}, status=400)
            if len(bookings) != len(reservations) or any(
                booking.date != shared_class.date
                or booking.start_time != shared_class.start_time
                or booking.end_time != shared_class.end_time
                for booking in bookings
            ):
                return Response({'code': 409, 'msg': '班級與訂單時段不一致，請先由總部核對'}, status=409)
            if any(reservation.is_preferred_coach for reservation in reservations):
                return Response({'code': 409, 'msg': '班級含客人指定教練的訂單，請先由總部核對'}, status=409)

            from booking.scheduler import get_feasible_coaches, is_conflict, manual_assignment_occupancy
            feasible = get_feasible_coaches(
                shared_class.language, shared_class.resort,
                shared_class.template.course_type_id, shared_class.ability_level,
                course_template=shared_class.template,
            )
            feasible = [coach for coach in feasible if coach.client_id == request.tenant.id
                        and coach.campuses.filter(pk=shared_class.campus_id).exists()]
            feasible_ids = {coach.pk for coach in feasible}
            if request.method == 'POST':
                locked_coaches = Coach.objects.select_for_update().order_by('pk').in_bulk(feasible_ids)
                feasible = [locked_coaches[coach.pk] for coach in feasible if coach.pk in locked_coaches]
            busy = manual_assignment_occupancy(
                feasible_ids, {shared_class.date}, released_reservations=[row.pk for row in reservations],
                hold_client_id=request.tenant.pk,
            )
            busy_coach_ids = {
                coach_id for coach_id, slots in busy.items()
                if is_conflict(shared_class.date, shared_class.start_time, shared_class.end_time, [slot for _, slot in slots])
            }
            leave_coach_ids = set(CoachLeaveRequest.objects.filter(
                coach_id__in=[coach.id for coach in feasible], status='approved',
                start_date__lte=shared_class.date, end_date__gte=shared_class.date,
            ).values_list('coach_id', flat=True))
            rejected_ids = set()
            for reservation in reservations:
                rejected_ids.update(reservation.rejected_coaches.values_list('id', flat=True))
            available = [coach for coach in feasible if coach.id not in busy_coach_ids
                         and coach.id not in leave_coach_ids and coach.id not in rejected_ids
                         and is_employed_on(coach, shared_class.date)]

            current_coach_ids = {reservation.preferred_coach_id for reservation in reservations}
            current_coach_id = next(iter(current_coach_ids)) if len(current_coach_ids) == 1 else None
            data = {
                'shared_class_id': shared_class.id,
                'current_coach_id': current_coach_id,
                'current_coach_name': Coach.objects.filter(
                    pk=current_coach_id, client=request.tenant,
                ).values_list('name', flat=True).first() if current_coach_id else None,
                'coaches': [
                    {'id': coach.id, 'name': coach.name, 'availability_status': coach.availability_status}
                    for coach in available
                ],
            }
            if request.method == 'GET':
                return Response({'code': 200, 'msg': 'OK', 'data': data})

            raw_coach_id = request.data.get('coach_id')
            if isinstance(raw_coach_id, bool) or not str(raw_coach_id or '').isascii() or not str(raw_coach_id or '').isdecimal():
                return Response({'code': 400, 'msg': '請選擇有效的教練'}, status=400)
            coach = next((coach for coach in available if coach.id == int(raw_coach_id)), None)
            if coach is None:
                return Response({'code': 400, 'msg': '教練不符合此班資格，或當天已有課程／請假'}, status=400)
            if coach.availability_status == 'passive' and any(
                reservation.status == 'form_filled' for reservation in reservations
            ):
                return Response({'code': 409, 'msg': '班級已有課前表單，需由總部先確認教練接課狀態'}, status=409)
            if current_coach_id == coach.id and all(booking.is_scheduled for booking in bookings):
                return Response({'code': 200, 'msg': '整班已由這位教練授課，無需變更', 'data': data})

            next_status = 'pending_coach_confirmation' if coach.availability_status == 'passive' else 'manually_assigned'
            for reservation in reservations:
                reservation.preferred_coach = coach
                reservation.is_preferred_coach = False
                if reservation.status != 'form_filled':
                    reservation.status = next_status
                reservation.save(update_fields=['preferred_coach', 'is_preferred_coach', 'status'])
            Booking.objects.live().filter(pk__in=[booking.id for booking in bookings]).update(is_scheduled=True)
            from booking.operations import record_order_revision, sync_group_payment_window
            for group_id in {reservation.group_id for reservation in reservations}:
                sync_group_payment_window(ReservationGroup.objects.live().get(pk=group_id))
                record_order_revision(
                    ReservationGroup.objects.live().get(pk=group_id), user=request.user,
                    reason=f'跨訂單團體班整班改派教練：{coach.name}',
                )
            data['current_coach_id'] = coach.id
            data['current_coach_name'] = coach.name
            return Response({'code': 200, 'msg': '整班教練已更新', 'data': data})

    @action(detail=False, methods=['get', 'post'], url_path=r'shared-classes/(?P<class_id>[0-9]+)/schedule')
    def shared_class_schedule(self, request, class_id=None, *args, **kwargs):
        """Move a shared lesson as one unit, keeping every order and reminder in sync."""
        _require_headquarters(request)
        try:
            with transaction.atomic():
                if request.method == 'POST':
                    Client.objects.select_for_update().get(pk=request.tenant.pk)
                shared_class = SharedCourseClass.objects.select_for_update().select_related(
                    'template',
                ).filter(
                    pk=class_id, client=request.tenant, campus_id__in=_campus_ids(request),
                ).first()
                if shared_class is None:
                    return Response({'code': 404, 'msg': '找不到此校區的團體班'}, status=404)

                # Match form/insurance writes: lock order rows before learner rows.
                list(ReservationGroup.objects.live().select_for_update().filter(
                    pk__in=shared_class.reservations.live().values('group_id')).order_by('pk'))
                reservations = list(Reservation.objects.live().select_for_update().filter(
                    shared_course_class=shared_class,
                ).exclude(status__in=['cancelled', 'deleted']).select_related('group').order_by('id'))
                if any(reservation.group.client_id!=request.tenant.pk for reservation in reservations):
                    return Response({'code':409,'msg':'班級與訂單公司不一致，請由總部核對；原資料未變更'},status=409)
                bookings = list(Booking.objects.live().select_for_update().filter(
                    reservation_id__in=[reservation.id for reservation in reservations],
                ))
                if shared_class.status == 'cancelled' or not reservations:
                    return Response({'code': 400, 'msg': '此團體班已取消或沒有有效訂單'}, status=400)
                if shared_class.date < timezone.localdate() or (
                    shared_class.date == timezone.localdate()
                    and shared_class.start_time <= timezone.localtime().time()
                ) or any(reservation.status == 'completed' for reservation in reservations):
                    return Response({'code': 400, 'msg': '課程已開始或完課，不能直接改期'}, status=400)
                if len(bookings) != len(reservations) or any(
                    booking.date != shared_class.date
                    or booking.start_time != shared_class.start_time
                    or booking.end_time != shared_class.end_time
                    for booking in bookings
                ):
                    return Response({'code': 409, 'msg': '班級與訂單時段不一致，請先由總部核對'}, status=409)

                sessions = list(CourseSession.objects.filter(
                    template=shared_class.template, is_active=True,
                ).order_by('start_time', 'end_time').values('start_time', 'end_time'))
                data = {
                    'shared_class_id': shared_class.id,
                    'date': shared_class.date.isoformat(),
                    'start_time': shared_class.start_time.strftime('%H:%M'),
                    'end_time': shared_class.end_time.strftime('%H:%M'),
                    'sessions': [
                        {'start_time': row['start_time'].strftime('%H:%M'),
                         'end_time': row['end_time'].strftime('%H:%M')}
                        for row in sessions
                    ],
                    'affected_orders': len({reservation.group_id for reservation in reservations}),
                    'waiver_resign_count': MemberDetail.objects.live().filter(reservation__in=reservations).filter(
                        Q(waiver_completed_at__isnull=False) | (~Q(waiver_signature='') & Q(waiver_signature__isnull=False))).count(),
                    'insurance_recheck_count': MemberDetail.objects.live().filter(
                        reservation__in=reservations, insurance_processing_status__in=INSURANCE_RECHECK_STATUSES,
                    ).count(),
                }
                if request.method == 'GET':
                    return Response({'code': 200, 'msg': 'OK', 'data': data})

                try:
                    new_date = datetime.strptime(request.data.get('date', ''), '%Y-%m-%d').date()
                except (TypeError, ValueError):
                    return Response({'code': 400, 'msg': '請選擇有效的上課日期'}, status=400)
                new_start = request.data.get('start_time')
                new_end = request.data.get('end_time')
                selected_session = next((row for row in sessions if (
                    row['start_time'].strftime('%H:%M') == new_start
                    and row['end_time'].strftime('%H:%M') == new_end
                )), None)
                if selected_session is None:
                    return Response({'code': 400, 'msg': '請選擇此課程已啟用的上課時段'}, status=400)
                new_start = selected_session['start_time']
                new_end = selected_session['end_time']
                if new_date < timezone.localdate() or (
                    new_date == timezone.localdate() and new_start <= timezone.localtime().time()
                ):
                    return Response({'code': 400, 'msg': '新時段必須尚未開始'}, status=400)
                if (shared_class.template.course_start_date and new_date < shared_class.template.course_start_date) or (
                    shared_class.template.course_end_date and new_date > shared_class.template.course_end_date
                ):
                    return Response({'code': 400, 'msg': '新日期不在此課程的開課期間內'}, status=400)
                if (new_date, new_start, new_end) == (
                    shared_class.date, shared_class.start_time, shared_class.end_time,
                ):
                    return Response({'code': 200, 'msg': '班級時段沒有變更', 'data': data})
                if SharedCourseClass.objects.filter(
                    client=shared_class.client, campus=shared_class.campus,
                    resort=shared_class.resort, template=shared_class.template,
                    date=new_date, start_time=new_start, end_time=new_end,
                    ability_level=shared_class.ability_level, language=shared_class.language,
                ).exclude(pk=shared_class.pk).exists():
                    return Response({'code': 409, 'msg': '新時段已有相同條件的團體班，請先核對班級'}, status=409)

                coach_ids = {reservation.preferred_coach_id for reservation in reservations}
                if len(coach_ids) != 1:
                    return Response({'code': 409, 'msg': '班內教練資料不一致，請先由總部核對'}, status=409)
                coach_id = next(iter(coach_ids))
                if (new_start, new_end) != (shared_class.start_time, shared_class.end_time):
                    for reservation in reservations:
                        slot = reservation.equipment_assistance_time_slot
                        if slot and not slot.matches_course(
                            duration_hours=shared_class.template.duration_hours,
                            session_start_time=new_start,
                            course_template_id=shared_class.template_id,
                        ):
                            return Response({'code': 409, 'msg': '有訂單的裝備協助時段不適用新課程時段，請先核對'}, status=409)
                        if not slot and reservation.equipment_assistance_time_label:
                            return Response({'code': 409, 'msg': '有訂單的裝備協助時間需人工核對，暫不可變更上課時段'}, status=409)
                if coach_id:
                    from booking.scheduler import is_conflict, manual_assignment_occupancy

                    coach = Coach.objects.select_for_update().filter(pk=coach_id, client=request.tenant).first()
                    if not coach or coach.availability_status not in ('active', 'passive'):
                        return Response({'code': 409, 'msg': '原教練目前不可接課，請先整班更換教練'}, status=409)
                    if not is_employed_on(coach, new_date):
                        return Response({'code': 409, 'msg': outside_employment_message(coach, [new_date])}, status=409)
                    coach_status = coach.availability_status
                    if coach_status == 'passive' and any(
                        reservation.status == 'form_filled' for reservation in reservations
                    ):
                        return Response({'code': 409, 'msg': '已有課前表單，請先由總部與教練確認改期'}, status=409)
                    busy = manual_assignment_occupancy(
                        {coach_id}, {new_date}, released_reservations=[row.pk for row in reservations],
                        hold_client_id=request.tenant.pk,
                    )
                    if is_conflict(new_date, new_start, new_end, [slot for _, slot in busy[coach_id]]) or CoachLeaveRequest.objects.filter(
                        coach_id=coach_id, status='approved',
                        start_date__lte=new_date, end_date__gte=new_date,
                    ).exists():
                        return Response({'code': 409, 'msg': '教練在新時段已有課程或請假，請先選其他時段'}, status=409)

                document_archives=[]
                if new_date != shared_class.date:
                    from booking.course_documents import capture_course_documents
                    members=list(MemberDetail.objects.live().select_for_update().filter(
                        reservation_id__in=[reservation.pk for reservation in reservations]).select_related('reservation').order_by('pk'))
                    for reservation in reservations:
                        previous_courses=[{'id':row.pk,'date':row.date,'start_time':row.start_time,'end_time':row.end_time,
                            'template_id':row.course_template_id or reservation.course_template_id} for row in bookings if row.reservation_id==reservation.pk]
                        new_courses=[{**course,'date':new_date,'start_time':new_start,'end_time':new_end} for course in previous_courses]
                        document_archives.extend(capture_course_documents(
                            [member for member in members if member.reservation_id==reservation.pk],previous_courses,new_courses))
                old_slot = f'{shared_class.date} {shared_class.start_time:%H:%M}–{shared_class.end_time:%H:%M}'
                shared_class.date = new_date
                shared_class.start_time = new_start
                shared_class.end_time = new_end
                shared_class.save(update_fields=['date', 'start_time', 'end_time'])
                Booking.objects.live().filter(pk__in=[booking.id for booking in bookings]).update(
                    date=new_date, start_time=new_start, end_time=new_end,
                )
                if coach_id and coach_status == 'passive':
                    Reservation.objects.live().filter(pk__in=[reservation.id for reservation in reservations]).update(
                        status='pending_coach_confirmation',
                    )
                from booking.operations import record_order_revision, schedule_group_notifications
                for group_id in {reservation.group_id for reservation in reservations}:
                    group = ReservationGroup.objects.live().get(pk=group_id)
                    revision=record_order_revision(
                        group, user=request.user,
                        reason=f'跨訂單團體班整班改期：{old_slot} → {new_date} {new_start:%H:%M}–{new_end:%H:%M}',
                    )
                    from booking.course_documents import save_course_documents
                    save_course_documents([entry for entry in document_archives if entry[0].reservation.group_id==group_id],revision,request.user)
                    schedule_group_notifications(group, 'pre_course')
                    schedule_group_notifications(group, 'missing_documents')
                data.update(date=new_date.isoformat(), start_time=new_start.strftime('%H:%M'),
                            end_time=new_end.strftime('%H:%M'))
                message = '整班時段已更新；請通知受影響客人確認新時間'
                if document_archives:
                    message += '。舊文件已留底，已簽學員須重新簽署，已投保者轉行政重核'
                if coach_id and coach_status == 'passive':
                    message += '，並請教練重新確認接課'
                return Response({'code': 200, 'msg': message, 'data': data})
        except IntegrityError:
            return Response({'code': 409, 'msg': '新時段已有團體班，請重新整理後再試'}, status=409)


# ==================== Dashboard 統計 ====================

@api_view(['GET'])
@permission_classes([IsTenantManager])
def dashboard_stats(request, client_code):
    denied = _require_admin_permission(request, 'analytics')
    if denied:
        return denied
    """儀表板統計"""
    if not getattr(request, 'tenant', None):
        try:
            from Client.models import Client
            request.tenant = Client.objects.get(internal_code=client_code, is_active=True)
        except Exception:
            return Response({'code': 404, 'msg': 'Client not found'}, status=404)
    tenant = request.tenant

    period = request.query_params.get('period', 'month')
    export_format = request.query_params.get('export', '')
    if export_format not in ('', 'csv', 'xlsx'):
        return Response({'code': 400, 'msg': '請選擇 CSV 或 Excel 匯出格式'}, status=400)
    date_basis = request.query_params.get('date_basis', 'created')
    if period not in ('today', 'yesterday', 'week', 'month', 'quarter', 'custom') or date_basis not in ('created', 'completed'):
        return Response({'code': 400, 'msg': '請選擇有效的統計期間與日期依據'}, status=400)
    now = timezone.localtime(timezone.now())
    end = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == 'today':
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == 'yesterday':
        start = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == 'week':
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=7)
    elif period in ('month', 'quarter'):
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if period == 'quarter':
            start = start.replace(month=((now.month - 1) // 3) * 3 + 1)
        end = start
        for _ in range(3 if period == 'quarter' else 1):
            end = (end.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        try:
            first = date.fromisoformat(request.query_params.get('start_date', ''))
            last = date.fromisoformat(request.query_params.get('end_date', ''))
            if first > last:
                raise ValueError
            start = timezone.make_aware(datetime.combine(first, time.min))
            end = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min))
        except (ValueError, OverflowError):
            return Response({'code': 400, 'msg': '請填寫有效的開始與結束日期，結束日期不得早於開始日期'}, status=400)

    groups = exclude_test_orders(ReservationGroup.objects.live().filter(client=tenant))
    if date_basis == 'created':
        # 下單日期用有效訂購日期（補過原始訂購日期的舊單算實際下單日），與訂課月報同一口徑。
        groups = with_effective_ordered_at(groups).filter(
            effective_ordered_at_value__gte=start, effective_ordered_at_value__lt=end,
        )
    else:
        groups = groups.annotate(completion_date=Max('reservations__bookings__date',
            filter=Booking.live_filter('reservations__bookings') & ~Q(reservations__status__in=('cancelled', 'deleted')))).filter(
                completion_date__gte=start.date(), completion_date__lt=end.date())
    campus_ids = _campus_ids(request)
    if campus_ids and (
        not request.can_view_all_campuses or request.selected_campus_id is not None
    ):
        groups = groups.filter(campus_id__in=campus_ids)

    accessible_resorts = Resorts.objects.filter(client=tenant)
    if not request.can_view_all_campuses or request.selected_campus_id is not None:
        history = exclude_test_orders(Reservation.objects.live(), 'group').filter(
            group__client=tenant, group__campus_id__in=campus_ids,
        )
        billed = history.filter(billing_resort_fixed=True).values('billing_resort_id')
        accessible_resorts = accessible_resorts.filter(
            Q(campuses__id__in=campus_ids) | Q(pk__in=history.values('resort_id')) | Q(pk__in=billed),
        ).distinct()
    resort_options = list(accessible_resorts.order_by('id').values('id', 'display_name'))
    resort_names = {item['id']: item['display_name'] for item in resort_options}
    resort_id = request.query_params.get('resort_id')
    if resort_id:
        try:
            resort_id = int(resort_id)
            if resort_id <= 0:
                raise ValueError
        except (ValueError, TypeError):
            return Response({'code': 400, 'msg': '請選擇有效雪場'}, status=400)
        if resort_id not in resort_names:
            return Response({'code': 403, 'msg': '無權查看此雪場的統計'}, status=403)
        billing_reservations = Reservation.objects.live().filter(
            Q(billing_resort_fixed=True, billing_resort_id=resort_id)
            | Q(billing_resort_fixed=False, resort_id=resort_id)
        )
        groups = groups.filter(pk__in=billing_reservations
                               .exclude(status__in=('cancelled', 'deleted')).values('group_id'))

    from booking.operations import prefetch_order_activity
    groups = list(prefetch_order_activity(groups.select_related('campus', 'user')))
    # Match the completed-order basis used by administrative bonus settlement.
    # An old successful payment must not override a later refund/payment attempt.
    recognized_orders = {}
    for g in groups:
        reservations = [r for r in g.reservations.all() if r.status not in ('cancelled', 'deleted')]
        payment = max(g.payments.all(), key=lambda p: (p.created_at, p.pk), default=None)
        if (reservations and payment and payment.status == 'paid'
                and all(r.status == 'completed' and r.bookings.all() for r in reservations)):
            recognized_orders[g.pk] = [r for r in reservations if not resort_id or r.billing_resort_key == resort_id]
    revenue_by_group = {
        pk: sum(r.payment_amount or 0 for r in reservations)
        for pk, reservations in recognized_orders.items()
    }
    if date_basis == 'completed':
        groups = [g for g in groups if g.pk in recognized_orders]
    total_orders = len(groups)
    active_users = len({g.user_id for g in groups if g.user_id is not None})
    total_revenue = sum(revenue_by_group.values())
    completed_orders = len(recognized_orders)
    avg_order = (total_revenue // completed_orders) if completed_orders else 0
    student_visits = 0
    teaching_slots = {}
    for reservations in recognized_orders.values():
        for reservation in reservations:
            for booking in reservation.bookings.all():
                student_visits += reservation.number_of_people
                key = (('shared', reservation.shared_course_class_id, booking.date, booking.start_time, booking.end_time)
                       if reservation.shared_course_class_id else ('booking', booking.pk))
                teaching_slots[key] = max((datetime.combine(booking.date, booking.end_time)
                    - datetime.combine(booking.date, booking.start_time)).total_seconds(), 0)
    teaching_hours = round(sum(teaching_slots.values()) / 3600, 2)
    payment_counts = dict.fromkeys(('paid', 'pending', 'unpaid', 'expired', 'refunded'), 0)
    for group in groups:
        payment = max(group.payments.all(), key=lambda p: (p.created_at, p.pk), default=None)
        payment_counts[payment.status if payment else 'unpaid'] += 1

    # 熱門課程 TOP 5
    top_items = []
    booking_counts = {}
    for reservations in recognized_orders.values():
        for r in reservations:
            bookings = list(r.bookings.all())
            base, remainder = divmod(r.payment_amount or 0, len(bookings))
            for index, b in enumerate(bookings):
                key = b.course_name or '未命名課程'
                if key not in booking_counts:
                    booking_counts[key] = {'name': key, 'quantity': 0, 'revenue': 0}
                booking_counts[key]['quantity'] += 1
                booking_counts[key]['revenue'] += base + (index < remainder)
    top_items = sorted(booking_counts.values(), key=lambda x: -x['quantity'])[:5]
    for i, item in enumerate(top_items):
        item['id'] = i + 1

    marketing_sources = {}
    campus_summary = {}
    for g in groups:
        amount = revenue_by_group.get(g.pk, 0)
        source = display_marketing_source(g.marketing_source_override or g.marketing_source)
        marketing_sources.setdefault(source, {'name': source, 'orders': 0, 'revenue': 0})
        marketing_sources[source]['orders'] += 1
        marketing_sources[source]['revenue'] += amount
        campus_name = g.campus.name if g.campus else '未分校區'
        campus_summary.setdefault(campus_name, {
            'name': campus_name, 'orders': 0, 'revenue': 0,
            'is_active': g.campus.is_active if g.campus else None,
        })
        campus_summary[campus_name]['orders'] += 1
        campus_summary[campus_name]['revenue'] += amount

    # 最近訂單
    profile = staff_profile(request.user, getattr(request, 'tenant', None))
    restricted_order_details = bool(
        not request.user.is_superuser
        and profile and profile.role in ('campus_manager', 'campus_principal')
    )
    recent_orders = []
    for g in sorted(groups, key=lambda g: (g.effective_ordered_at, g.pk), reverse=True)[:5]:
        item = {
            'sn': f'SL{g.created_at.year}-{g.id:04d}',
            'member': (
                (g.user.first_name or '學員') if g.user else (g.name or '學員')
            ) if restricted_order_details else (
                (g.user.get_full_name() or g.user.username) if g.user else (g.name or '訪客')
            ),
            'created_at': timezone.localtime(g.effective_ordered_at).strftime('%Y-%m-%d %H:%M'),
        }
        if not restricted_order_details:
            p = max(g.payments.all(), key=lambda p: (p.created_at, p.pk), default=None)
            item['amount'] = sum((r.payment_amount or 0) for r in g.reservations.all()
                                 if r.status not in ('cancelled', 'deleted') and (not resort_id or r.billing_resort_key == resort_id))
            item['status'] = p.status if p else 'unpaid'
        recent_orders.append(item)

    data = {
            'stats': {
                'orders': total_orders,
                'revenue': total_revenue,
                'completed_orders': completed_orders,
                'members': active_users,
                'avg_order_value': avg_order,
                'student_visits': student_visits,
                'teaching_hours': teaching_hours,
            },
            'resort_options': resort_options,
            'payment_statuses': [
                {'status': key, 'name': dict(Payment.STATUS_CHOICES)[key], 'orders': count}
                for key, count in payment_counts.items()
            ],
            'top_items': top_items,
            'recent_orders': recent_orders,
            'restricted_order_details': restricted_order_details,
            'marketing_sources': sorted(marketing_sources.values(), key=lambda item: (-item['orders'], item['name'])),
            'campus_summary': sorted(campus_summary.values(), key=lambda item: (-item['revenue'], item['name'])),
        }
    if export_format:
        from .dashboard_reports import dashboard_report
        return dashboard_report(data, file_format=export_format, start=start.date().isoformat(),
            end=(end.date() - timedelta(days=1)).isoformat(), date_basis=date_basis,
            resort_name=resort_names[resort_id] if resort_id else '全部可查看雪場')
    return Response({'code': 200, 'msg': 'OK', 'data': data})


# ==================== 員工權限管理 ====================

@api_view(['GET'])
@permission_classes([IsTenantManager])
def staff_list(request, client_code):
    from django.middleware.csrf import get_token

    denied = _require_admin_permission(request, 'staff')
    if denied:
        return denied
    _require_headquarters(request)
    get_token(request._request)
    """
    列出所有有權限的使用者（is_manager 或 is_coach）+ 可選搜尋 user
    GET /api/admin/<client>/staff/?q=name
    """
    from Control.models import UserProfile, TenantStaffMembership

    q = (request.query_params.get('q') or '').strip()

    tenant_user_ids = {request.user.id}
    tenant_user_ids.update(
        UserProfile.objects.filter(manager_client=request.tenant).values_list('user_id', flat=True)
    )
    tenant_user_ids.update(TenantStaffMembership.objects.filter(client=request.tenant).values_list('user_id', flat=True))
    tenant_user_ids.update(
        Coach.objects.filter(client=request.tenant, user_id__isnull=False).values_list('user_id', flat=True)
    )
    profiles = UserProfile.objects.filter(user_id__in=tenant_user_ids).filter(
        Q(is_manager=True) | Q(is_coach=True)
    ).select_related('user')

    # 完整 Email 可指定既有登入帳號，僅回傳其在目前學校的角色。
    if q:
        invitees = User.objects.filter(email__iexact=q, is_superuser=False)
        if request.query_params.get('invite') == '1':
            _require_headquarters(request)
        else:
            invitees = invitees.exclude(Q(userprofile__is_manager=True) | Q(userprofile__is_coach=True) |
                Q(tenant_staff_memberships__is_manager=True) | Q(tenant_staff_memberships__is_coach=True))
        invitee_ids = invitees.values_list('id', flat=True)
        users = User.objects.filter(
            Q(username__icontains=q) | Q(email__icontains=q) |
            Q(first_name__icontains=q) | Q(last_name__icontains=q)
        ).filter(pk__in=tenant_user_ids.union(invitee_ids))[:50]
    else:
        superusers = list(User.objects.filter(pk__in=tenant_user_ids, is_superuser=True))
        users = superusers + list(User.objects.filter(pk__in=tenant_user_ids, is_superuser=False))

    users = list(users)
    user_ids = [u.id for u in users]
    reservation_counts = dict(
        exclude_test_orders(ReservationGroup.objects.live()).filter(client=request.tenant, user_id__in=user_ids)
        .values('user_id')
        .annotate(count=Count('id'))
        .values_list('user_id', 'count')
    )

    from .staff_positions import COACH_POSITION_ID

    positions_by_user = {}
    for user_id, position_id, position_name in TenantStaffMembership.objects.filter(
        client=request.tenant, user_id__in=user_ids, positions__client=request.tenant,
    ).values_list('user_id', 'positions__id', 'positions__name').order_by('positions__id'):
        positions_by_user.setdefault(user_id, []).append((position_id, position_name))

    # 組裝資料
    items = []
    seen_ids = set()
    for u in users:
        if u.id in seen_ids:
            continue
        seen_ids.add(u.id)

        try:
            profile = staff_profile(u, request.tenant)
            is_manager = False if u.is_superuser else profile.is_manager
            is_coach = profile.is_coach
            admin_permissions = get_user_admin_permissions(u, request.tenant)
            role = profile.role
            campus_ids = list(profile.campuses.filter(client=request.tenant).values_list('id', flat=True))
            all_campuses = bool(is_manager and _staff_all_campuses(profile))
        except Exception:
            profile = None
            is_manager = False
            is_coach = False
            admin_permissions = []
            role = ''
            campus_ids = []
            all_campuses = u.is_superuser

        # 找對應的 Coach 紀錄（如果有）
        coach_record = Coach.objects.filter(user=u, client=request.tenant).first()

        reservation_count = reservation_counts.get(u.id, 0)

        items.append({
            'id': u.id,
            'username': u.username,
            'email': u.email,
            'name': u.get_full_name() or u.username,
            'is_member': reservation_count > 0,
            'reservation_count': reservation_count,
            'is_superuser': u.is_superuser,
            'is_manager': is_manager,
            'is_coach': is_coach,
            'permissions': admin_permissions,
            'position_ids': [*([COACH_POSITION_ID] if is_coach else []), *(pk for pk, _ in positions_by_user.get(u.id, []))],
            'position_names': [name for _, name in positions_by_user.get(u.id, [])],
            'vehicle_petty_cash_apply': bool(getattr(profile, 'vehicle_petty_cash_apply', False) and is_coach),
            'role': role,
            'campus_ids': campus_ids,
            'all_campuses': all_campuses,
            'has_coach_record': bool(coach_record),
            'coach_id': coach_record.id if coach_record else None,
            'coach_name': coach_record.name if coach_record else None,
            'date_joined': u.date_joined.strftime('%Y-%m-%d') if u.date_joined else '',
            'last_login': u.last_login.strftime('%Y-%m-%d %H:%M') if u.last_login else None,
        })

    return Response({
        'code': 200, 'msg': 'OK',
        'data': {'list': items, 'total': len(items)},
    })


# ==================== 客戶權限管理 ====================

@api_view(['POST'])
@permission_classes([IsTenantManager])
@transaction.atomic
def update_customer_permission(request, client_code, user_id):
    from rest_framework.authentication import SessionAuthentication

    denied = _require_admin_permission(request, 'staff')
    if denied:
        return denied
    """
    設定使用者的 is_superuser / is_manager / is_coach 權限
    POST /api/admin/<client>/customers/<user_id>/permission/
    最大管理員與後台人員只能擇一。
    """
    _require_headquarters(request)
    SessionAuthentication().enforce_csrf(request)
    Client.objects.select_for_update().get(pk=request.tenant.pk)
    try:
        target_user = User.objects.select_for_update().get(pk=user_id)
    except User.DoesNotExist:
        return Response({'code': 404, 'msg': '使用者不存在'}, status=404)

    if target_user.is_superuser and not request.user.is_superuser:
        return Response({'code': 403, 'msg': '只有 Superuser 可以調整 Superuser 權限'}, status=403)

    if set(request.data) == {'is_superuser'}:
        if not request.user.is_superuser:
            raise PermissionDenied('只有最大管理員可以調整最大管理員。')
        value = request.data['is_superuser']
        if type(value) is not bool:
            raise ValidationError({'msg': '最大管理員設定格式不正確。'})
        if not value and target_user.pk == request.user.pk:
            raise ValidationError({'msg': '請由另一位最大管理員調整此帳號。'})
        target_user.is_superuser = value
        target_user.save(update_fields=['is_superuser'])
        return Response({'code': 200, 'msg': '最大管理員已更新', 'data': {'is_superuser': value}})

    if 'position_ids' in request.data:
        from .staff_positions import assign_staff_positions

        if set(request.data) - {'position_ids', 'vehicle_petty_cash_apply'}:
            raise ValidationError({'msg': '員工職位與最大管理員請分開設定。'})
        if 'vehicle_petty_cash_apply' in request.data and type(request.data['vehicle_petty_cash_apply']) is not bool:
            raise ValidationError({'msg': '車輛零用金申請權限格式不正確'})
        assign_staff_positions(request, writable_staff_profile(target_user, request.tenant), request.data['position_ids'],
                               request.data.get('vehicle_petty_cash_apply'))
        return Response({'code': 200, 'msg': '員工職位已更新'})

    raw_permissions = request.data.get('permissions', None)
    admin_permissions = normalize_admin_permissions(raw_permissions) if raw_permissions is not None else None

    try:
        from Control.models import UserProfile
        _require_headquarters(request)
        profile = writable_staff_profile(target_user, request.tenant)
        if profile.pk and profile.positions.exists():
            return Response({'code': 409, 'msg': '此員工已改用職位指派，請重新整理新版後台後再設定。'}, status=409)
        was_manager = profile.is_manager
        requested_superuser = request.data.get('is_superuser', None)
        if requested_superuser is not None:
            if not request.user.is_superuser:
                return Response({'code': 403, 'msg': '只有最大管理員可以調整最大管理員'}, status=403)
            if type(requested_superuser) is not bool:
                return Response({'code': 400, 'msg': '最大管理員設定格式不正確。'}, status=400)
            if not requested_superuser and target_user.pk == request.user.pk:
                return Response({'code': 400, 'msg': '請由另一位最大管理員調整此帳號。'}, status=400)

        is_manager = bool(request.data.get('is_manager', False))
        will_be_superuser = bool(requested_superuser) if requested_superuser is not None else target_user.is_superuser
        if will_be_superuser and is_manager:
            is_manager = False
        is_coach = bool(request.data.get('is_coach', False))
        role = (request.data.get('role') or '').strip()
        valid_roles = {choice[0] for choice in profile.ROLE_CHOICES}
        if role and role not in valid_roles:
            return Response({'code': 400, 'msg': '員工角色不正確'}, status=400)
        raw_campus_ids = request.data.get('campus_ids', [])
        if not isinstance(raw_campus_ids, list):
            return Response({'code': 400, 'msg': '校區必須是清單'}, status=400)
        if any(
            isinstance(value, bool) or not isinstance(value, (int, str))
            or not str(value).isascii() or not str(value).isdecimal()
            for value in raw_campus_ids
        ):
            return Response({'code': 400, 'msg': '校區編號格式不正確'}, status=400)
        campus_ids = [int(value) for value in raw_campus_ids]
        campuses = list(Campus.objects.filter(client=request.tenant, id__in=campus_ids))
        if len(campuses) != len(campus_ids):
            return Response({'code': 400, 'msg': '包含無效或其他公司的校區'}, status=400)
        all_campuses = request.data.get('all_campuses', role in HEADQUARTERS_ROLES)
        if not isinstance(all_campuses, bool):
            return Response({'code': 400, 'msg': '全部校區設定格式不正確'}, status=400)
        if 'all_campuses' in request.data and all_campuses and campuses:
            return Response({'code': 400, 'msg': '全部校區與指定校區只能擇一'}, status=400)
        if is_manager and not all_campuses:
            if not campuses:
                return Response({'code': 400, 'msg': '請先選擇這位後台人員負責的校區'}, status=400)
            if any(not campus.is_active for campus in campuses):
                return Response({'code': 400, 'msg': '不能指派已停用的校區'}, status=400)
        if requested_superuser is not None:
            target_user.is_superuser = will_be_superuser
            target_user.save(update_fields=['is_superuser'])
        profile.is_manager = is_manager
        profile.is_coach = is_coach
        if not is_coach:
            profile.vehicle_petty_cash_apply = False
        profile.role = role
        profile.all_campuses = all_campuses if is_manager else None
        if is_manager:
            if admin_permissions is not None:
                profile.admin_permissions = admin_permissions
            elif not was_manager and profile.admin_permissions is None:
                profile.admin_permissions = []
        else:
            profile.admin_permissions = []
        profile.save()
        profile.campuses.set(campuses)
        return Response({
            'code': 200, 'msg': '權限已更新',
            'data': {
                'is_superuser': target_user.is_superuser,
                'is_manager': profile.is_manager,
                'is_coach': profile.is_coach,
                'permissions': get_user_admin_permissions(target_user, request.tenant),
                'role': profile.role,
                'campus_ids': list(profile.campuses.values_list('id', flat=True)),
                'all_campuses': profile.all_campuses,
            },
        })
    except PermissionDenied:
        raise
    except Exception as e:
        return Response({'code': 500, 'msg': f'更新失敗：{e}'}, status=500)


# ==================== 雪場費用批量更新 ====================

@api_view(['POST'])
@permission_classes([IsTenantManager])
def bulk_update_resort_fees(request, client_code, resort_id):
    denied = _require_admin_permission(request, 'resorts')
    if denied:
        return denied
    """
    批量更新一個雪場的所有費用
    POST /api/admin/<client>/resorts/<resort_id>/bulk-fees/
    Body: { fees: [{ fee_type, price, is_active, description }] }
    沒提交的 fee_type 會被設為 is_active=false
    """
    try:
        resort = Resorts.objects.get(pk=resort_id, client=request.tenant)
    except Resorts.DoesNotExist:
        return Response({'code': 404, 'msg': '雪場不存在'}, status=404)

    fees_data = request.data.get('fees', [])
    if not isinstance(fees_data, list):
        return Response({'code': 400, 'msg': 'fees 需為陣列'}, status=400)

    from django.db import transaction
    from Resorts.models import ResortFee

    submitted_types = []
    with transaction.atomic():
        for item in fees_data:
            fee_type = item.get('fee_type')
            price = item.get('price')
            if not fee_type or price is None:
                continue
            ResortFee.objects.update_or_create(
                resort=resort, fee_type=fee_type,
                defaults={
                    'price': price,
                    'is_active': bool(item.get('is_active', True)),
                    'description': item.get('description', ''),
                },
            )
            submitted_types.append(fee_type)

        # 沒提交的設為 inactive（不刪除，保留歷史）
        ResortFee.objects.filter(resort=resort).exclude(fee_type__in=submitted_types).update(is_active=False)

    return Response({'code': 200, 'msg': f'已更新 {len(submitted_types)} 筆費用'})


# ==================== 教練視角：待確認課程 + 接受/拒絕 ====================

@api_view(['GET'])
@permission_classes([IsTenantCoach])
def coach_pending_confirmations(request, client_code):
    """
    教練本人的待確認課程列表
    GET /api/admin/<client>/coach/pending/
    （任何登入的教練都能看自己的，不要 IsTenantManager）
    """
    from django.middleware.csrf import get_token
    get_token(request._request)
    # 找當前 user 的 Coach
    try:
        coach = Coach.objects.get(user=request.user, client=request.tenant)
    except Coach.DoesNotExist:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    qs = Reservation.objects.live().filter(
        preferred_coach=coach,
        group__client=request.tenant,
        status='pending_coach_confirmation',
    ).filter(
        Q(shared_course_class__isnull=True) | Q(shared_course_class__status='ready'),
    ).select_related(
        'resort', 'course_type__category', 'course_template__course_type__category', 'group__user',
    ).prefetch_related('bookings', 'members').distinct().order_by('-mdt_add')

    items = []
    for r in qs:
        category = reservation_course_category(r, request.tenant.pk)
        items.append({
            'id': r.id,
            'group_id': r.group_id,
            'user_name': _reservation_user_alias(r),
            'resort': r.resort.display_name if r.resort else '',
            'course_type': r.course_type.name if r.course_type else '',
            'course_category': category.name if category else '',
            'ability_level': r.max_ability_level or '',
            'language': r.language,
            'language_label': r.get_language_display(),
            'number_of_people': r.number_of_people,
            'age_ranges': [member.get_age_range_display() for member in r.members.live().all()],
            'is_preferred_coach': bool(r.is_preferred_coach),
            'bookings': [
                {'date': str(b.date), 'start_time': str(b.start_time), 'end_time': str(b.end_time)}
                for b in sorted(r.bookings.live().all(), key=lambda b: (str(b.date or ''), str(b.start_time or '')))
            ],
        })

    return Response({'code': 200, 'msg': 'OK', 'data': {'list': items, 'total': len(items), 'visibility_mode': 'all_pending'}})


@api_view(['POST'])
@permission_classes([IsTenantCoach])
@collect_scheduling_metrics
@transaction.atomic
def coach_confirm_course(request, client_code, reservation_id):
    """
    教練接受 / 拒絕指派
    POST /api/admin/<client>/coach/confirm/<reservation_id>/
    Body: { action: 'accept' | 'reject' }
    """
    from rest_framework.authentication import SessionAuthentication
    SessionAuthentication().enforce_csrf(request)
    try:
        coach = Coach.objects.get(user=request.user, client=request.tenant)
    except Coach.DoesNotExist:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    Client.objects.select_for_update().get(pk=request.tenant.pk)
    try:
        r = Reservation.objects.live().get(pk=reservation_id, preferred_coach=coach, group__client=request.tenant)
    except Reservation.DoesNotExist:
        return Response({'code': 404, 'msg': '課程不存在或非指派給您'}, status=404)

    action = request.data.get('action')
    if r.shared_course_class_id:
        if action not in ('accept', 'reject'):
            return Response({'code': 400, 'msg': '未知 action'}, status=400)
        with transaction.atomic():
            shared_class = SharedCourseClass.objects.select_for_update().get(pk=r.shared_course_class_id)
            if action == 'accept' and shared_class.status != 'ready':
                return Response({'code': 409, 'msg': '此班仍在湊班或已取消，暫不能確認接課'}, status=409)
            siblings = list(Reservation.objects.live().select_for_update().filter(
                shared_course_class=shared_class,
            ).exclude(status__in=['cancelled', 'deleted']).order_by('id'))
            if not siblings or any(
                item.status != 'pending_coach_confirmation' or item.preferred_coach_id != coach.id
                for item in siblings
            ):
                return Response({'code': 409, 'msg': '整班指派狀態已變更，請重新整理'}, status=409)
            if action == 'accept':
                Reservation.objects.live().filter(pk__in=[item.id for item in siblings]).update(status='manually_assigned')
                message = '已接受整班課程'
            else:
                for item in siblings:
                    item.rejected_coaches.add(coach)
                Reservation.objects.live().filter(pk__in=[item.id for item in siblings]).update(
                    preferred_coach=None, is_preferred_coach=False, status='created',
                )
                Booking.objects.live().filter(reservation_id__in=[item.id for item in siblings]).update(is_scheduled=False)
                message = '已拒絕整班課程，需由總部重新指派教練'
            from booking.operations import record_order_revision, sync_group_payment_window
            for group_id in {item.group_id for item in siblings}:
                sync_group_payment_window(ReservationGroup.objects.live().get(pk=group_id))
                record_order_revision(
                    ReservationGroup.objects.live().get(pk=group_id), user=request.user,
                    reason=f'教練{message}',
                )
        return Response({'code': 200, 'msg': message})
    return _confirm_individual_course(request, coach, r.pk, action)


@transaction.atomic
def _confirm_individual_course(request, coach, reservation_id, action):
    # Recheck ownership and state under the row lock, so concurrent accept /
    # reject requests cannot both act on the same pending assignment.
    r = Reservation.objects.live().select_for_update().filter(
        pk=reservation_id, preferred_coach=coach, group__client=request.tenant,
    ).first()
    if r is None:
        return Response({'code': 404, 'msg': '課程不存在或非指派給您'}, status=404)
    if r.shared_course_class_id:
        return Response({'code': 409, 'msg': '課程已改為團體班，請重新整理後再操作'}, status=409)
    if action == 'accept':
        if r.status != 'pending_coach_confirmation':
            return Response({'code': 400, 'msg': '此課程目前狀態不可接受'}, status=400)
        r.status = 'manually_assigned'
        r.save(update_fields=['status'], recalculate_fees=False)
        from booking.operations import sync_group_payment_window
        from .split_coach_substitution import release_accepted_substitution_notices

        sync_group_payment_window(r.group)
        release_accepted_substitution_notices(r)
        return Response({'code': 200, 'msg': '已接受'})

    if action == 'reject':
        if r.status != 'pending_coach_confirmation':
            return Response({'code': 400, 'msg': '此課程目前狀態不可拒絕'}, status=400)
        # 加入 rejected_coaches、清除指派、重排
        r.rejected_coaches.add(coach)
        from .split_coach_substitution import return_declined_substitution
        if return_declined_substitution(r, coach):
            from booking.operations import sync_group_payment_window
            sync_group_payment_window(r.group)
            return Response({'code': 200, 'msg': '已拒絕，請由行政改派其他代班教練'})
        r.preferred_coach = None
        r.is_preferred_coach = False
        r.status = 'created'
        r.save(update_fields=['preferred_coach', 'is_preferred_coach', 'status'], recalculate_fees=False)
        from booking.operations import sync_group_payment_window
        sync_group_payment_window(r.group)
        for b in r.bookings.live().all():
            b.is_scheduled = False
            b.save()
        # 嘗試重新排課
        try:
            from booking.scheduler import reassign_single_reservation
            # A failed attempt must not leave partial scheduler writes behind;
            # keep the already successful rejection for manual assignment.
            with transaction.atomic():
                reassigned = measure_scheduling(
                    request.tenant.pk, SchedulingSource.REJECTION, reassign_single_reservation, r.pk,
                )
            r.refresh_from_db()
            sync_group_payment_window(r.group)
            if reassigned and r.preferred_coach_id:
                message = ('已拒絕，已重新安排替代教練，等待對方確認'
                           if r.status == 'pending_coach_confirmation' else '已拒絕，已重新安排可接課教練')
            else:
                message = '已拒絕，目前沒有可用的替代教練，請由行政安排'
            return Response({'code': 200, 'msg': message})
        except Exception:
            return Response({'code': 200, 'msg': '已拒絕，自動重排暫時未完成，請由行政核對安排'})

    return Response({'code': 400, 'msg': '未知 action'}, status=400)


# ==================== 教練視角：我的所有課程 ====================

@api_view(['GET'])
@permission_classes([IsTenantCoach])
def coach_my_courses(request, client_code):
    """
    教練的所有課程（不只 pending，包含已排定/已完成）
    GET /api/admin/<client>/coach/my-courses/
    Query: status=created|auto_assigned|... (optional), date_from, date_to
    """
    try:
        coach = Coach.objects.get(user=request.user, client=request.tenant)
    except Coach.DoesNotExist:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    local_now = timezone.localtime(timezone=ZoneInfo('Asia/Taipei'))
    today = local_now.date()
    display_start, display_end = _coach_visible_window(coach, today)
    qs = exclude_test_orders(Reservation.objects.live(), 'group').filter(
        visible_assignments(),
        preferred_coach=coach,
        group__client=request.tenant,
    ).exclude(status__in=['deleted', 'cancelled']).select_related(
        'resort', 'course_type__category', 'course_template__course_type__category', 'group__user', 'group__client'
    ).prefetch_related('bookings', 'members').distinct().order_by('-mdt_add')
    qs = _with_current_schedule_payment(qs, 'group_id')

    # 篩選
    status_filter = request.query_params.get('status')
    if status_filter:
        qs = qs.filter(status=status_filter)
    parsed_date_from, parsed_date_to = _query_date_bounds(request, 'date_from', 'date_to')
    if parsed_date_from and (display_start is None or parsed_date_from > display_start):
        display_start = parsed_date_from
    if parsed_date_to and (display_end is None or parsed_date_to < display_end):
        display_end = parsed_date_to
    booking_date_filter = {'bookings__is_deleted': False}
    if display_start:
        booking_date_filter['bookings__date__gte'] = display_start
    if display_end:
        booking_date_filter['bookings__date__lte'] = display_end
    if display_start and display_end and display_start > display_end:
        qs = qs.none()
    elif booking_date_filter:
        qs = qs.filter(**booking_date_filter).distinct()

    from booking.learning_portal import CONFIRMED_COURSE_STATES
    now = timezone.now()
    places = course_timezone_settings(request.tenant.pk)
    items = []
    for r in qs:
        category = reservation_course_category(r, request.tenant.pk)
        course_zone = course_timezone(r, places)
        items.append({
            'id': r.id,
            'group_id': r.group_id,
            'user_name': _reservation_user_alias(r),
            'resort': r.resort.display_name if r.resort else '',
            'course_type': r.course_type.name if r.course_type else '',
            'course_category': category.name if category else '',
            'ability_level': r.max_ability_level or '',
            'language': r.language,
            'language_label': r.get_language_display(),
            'number_of_people': r.number_of_people,
            'age_ranges': [member.get_age_range_display() for member in r.members.live().all()],
            'status': r.status,
            'is_preferred_coach': bool(r.is_preferred_coach),
            'shared_class_id': r.shared_course_class_id,
            'bookings': [
                {
                    'id': b.id,
                    'date': str(b.date),
                    'start_time': str(b.start_time),
                    'end_time': str(b.end_time),
                    'is_scheduled': b.is_scheduled,
                    'album_available': (
                        r.status in CONFIRMED_COURSE_STATES and lesson_ends_at(b, course_zone) <= now
                    ),
                }
                for b in r.bookings.live().all()
                if _booking_in_date_range(b, display_start, display_end)
            ],
            'mdt_add': r.mdt_add.strftime('%Y-%m-%d %H:%M') if r.mdt_add else '',
        })

    return Response({
        'code': 200,
        'msg': 'OK',
        'data': {
            'list': items,
            'total': len(items),
            'visibility_mode': _coach_schedule_visibility_mode(coach),
        },
    })


@api_view(['GET'])
@permission_classes([IsTenantCoach])
def coach_my_course_summary(request, client_code):
    coach = Coach.objects.filter(user=request.user, client=request.tenant).first()
    if coach is None:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    today = timezone.localdate(timezone=ZoneInfo('Asia/Taipei'))
    month = request.query_params.get('month', today.isoformat()[:7])
    try:
        first_day = date.fromisoformat(f'{month}-01')
    except ValueError:
        raise ValidationError({'month': '請使用 YYYY-MM 格式'})
    last_day = first_day.replace(day=monthrange(first_day.year, first_day.month)[1])
    data = {'month': first_day.isoformat()[:7], 'mode': 'scheduled'}
    if coach_course_payroll_summary_enabled(request.tenant):
        _, visible_end = _coach_visible_window(coach, today)
        if visible_end is not None:
            last_day = min(last_day, visible_end)
        bookings = Booking.objects.live().filter(
            visible_assignments('reservation__'),
            reservation__preferred_coach=coach,
            reservation__group__client=request.tenant,
            date__range=(first_day, last_day),
        ).exclude(reservation__status__in=['deleted', 'cancelled']).select_related(
            'reservation__course_type__category', 'reservation__course_template',
        ).order_by('date', 'start_time')
        data.update(mode='payroll', **summarize_course_payroll(bookings, coach=coach))
    return Response({'code': 200, 'msg': 'OK', 'data': data})


@api_view(['GET'])
@permission_classes([IsTenantCoach])
def coach_my_calendar(request, client_code):
    """
    教練本人的月曆課程及已核准休假
    GET /api/admin/<client>/coach/my-calendar/?start=&end=
    """
    try:
        coach = Coach.objects.get(user=request.user, client=request.tenant)
    except Coach.DoesNotExist:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    _, visible_end = _coach_visible_window(coach)
    qs = Booking.objects.live().filter(
        visible_assignments('reservation__'),
        reservation__preferred_coach=coach,
        reservation__group__client=request.tenant,
        reservation__status__in=SCHEDULED_RESERVATION_STATUSES,
    ).select_related(
        'reservation',
        'reservation__resort',
        'reservation__course_type__category',
        'reservation__course_template__course_type__category',
        'reservation__preferred_coach',
        'reservation__group__user',
    ).distinct().order_by('date', 'start_time')
    qs = _with_current_schedule_payment(qs, 'reservation__group_id')

    query_start, query_end = _query_date_bounds(request)
    end_date = min(query_end, visible_end) if query_end and visible_end else query_end or visible_end
    if query_start:
        qs = qs.filter(date__gte=query_start)
    if end_date:
        qs = qs.filter(date__lte=end_date)

    items = []
    for b in qs:
        user_name = _reservation_user_alias(b.reservation)
        category = reservation_course_category(b.reservation, request.tenant.pk)
        items.append({
            'id': b.id,
            'reservation_id': b.reservation_id,
            'group_id': b.reservation.group_id if b.reservation else None,
            'date': str(b.date),
            'start_time': str(b.start_time),
            'end_time': str(b.end_time),
            'course_name': b.course_name,
            'course_type': b.reservation.course_type.name if b.reservation and b.reservation.course_type else '',
            'course_category': category.name if category else '',
            'ability_level': b.reservation.max_ability_level if b.reservation else '',
            'language': b.reservation.language if b.reservation else '',
            'language_label': b.reservation.get_language_display() if b.reservation else '',
            'equipment': b.reservation.equipment if b.reservation else '',
            'equipment_label': b.reservation.get_equipment_display() if b.reservation and b.reservation.equipment else '',
            'equipment_assistance_time_label': b.reservation.get_equipment_assistance_time_display() if b.reservation else '',
            'is_preferred_coach': bool(b.reservation.is_preferred_coach) if b.reservation else False,
            'coach_name': b.reservation.preferred_coach.name if b.reservation and b.reservation.preferred_coach else '',
            'user_name': user_name,
            'resort': b.reservation.resort.display_name if b.reservation and b.reservation.resort else '',
            'number_of_people': b.reservation.number_of_people if b.reservation else 0,
            'status': b.reservation.status if b.reservation else 'unknown',
            'is_scheduled': b.is_scheduled,
            'event_type': 'course',
        })

    items.extend(_equipment_assistance_calendar_items(
        tenant=request.tenant,
        coach=coach,
        start_date=query_start,
        end_date=end_date,
        include_coach=False,
        scheduled_only=True,
        completed_orders_only=True,
        require_booking_scheduled=False,
    ))
    items = _sort_calendar_items(items)
    # Leave is personal across campuses and follows the requested month, not the course visibility window.
    leaves = [dates for _, dates in _calendar_approved_leave_ranges([coach.pk], query_start, query_end)]

    return Response({
        'code': 200,
        'msg': 'OK',
        'data': {
            'list': items,
            'total': len(items),
            'visibility_mode': _coach_schedule_visibility_mode(coach),
            'leaves': leaves,
        },
    })


# ==================== 教練本人請假 ====================

@api_view(['GET'])
@permission_classes([IsTenantCoach])
def coach_my_leaves(request, client_code):
    """教練本人的請假紀錄"""
    try:
        coach = Coach.objects.get(user=request.user, client=request.tenant)
    except Coach.DoesNotExist:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    qs = CoachLeaveRequest.objects.filter(coach=coach).order_by('-created_at')
    items = []
    for l in qs:
        items.append({
            'id': l.id,
            'start_date': str(l.start_date),
            'end_date': str(l.end_date),
            'leave_days': l.leave_days,
            'reason': l.reason,
            'status': l.status,
            'processing_result': l.processing_result or '',
            'reviewed_at': timezone.localtime(l.reviewed_at).strftime('%Y-%m-%d %H:%M') if l.reviewed_at else None,
            'created_at': timezone.localtime(l.created_at).strftime('%Y-%m-%d %H:%M'),
            'affected_count': l.affected_reservations.live().count(),
        })
    return Response({'code': 200, 'msg': 'OK', 'data': {'list': items, 'total': len(items)}})


def _coach_leave_policy(request, coach, campus_id):
    campus = None
    if campus_id not in (None, ''):
        value = str(campus_id)
        if isinstance(campus_id, bool) or not value.isascii() or not value.isdecimal() or len(value) > 19 or not 0 < int(value) <= 9223372036854775807:
            raise ValueError('校區編號格式不正確')
        campus = coach.campuses.filter(id=int(value), client=request.tenant).first()
        if not campus:
            raise ValueError('請選擇您所屬的校區')
    elif coach.campuses.count() == 1:
        campus = coach.campuses.first()
    default = OperatingPolicy.objects.filter(client=request.tenant, campus__isnull=True).first() or OperatingPolicy(client=request.tenant)
    campuses = list(coach.campuses.filter(client=request.tenant).order_by('pk'))
    saved = {row.campus_id: row for row in OperatingPolicy.objects.filter(client=request.tenant, campus__in=campuses)}
    policies = [(item, saved.get(item.pk, default)) for item in campuses] or [(None, default)]
    # Leave removes the coach from every campus. Selecting one campus must not
    # bypass another campus's notice period, duration or daily capacity rules.
    policy = OperatingPolicy(client=request.tenant,
        leave_advance_days=max(row.leave_advance_days for _, row in policies),
        leave_max_consecutive_days=min(row.leave_max_consecutive_days for _, row in policies),
        leave_daily_coach_limit=min(row.leave_daily_coach_limit for _, row in policies))
    policy.leave_campus_policies = policies
    return campus, policy


@api_view(['GET', 'POST'])
@permission_classes([IsTenantCoach])
@transaction.atomic
def coach_apply_leave(request, client_code):
    """
    教練提交請假申請
    POST /api/admin/<client>/coach/apply-leave/
    Body: { start_date, end_date, reason }
    """
    try:
        coach = Coach.objects.get(user=request.user, client=request.tenant)
    except Coach.DoesNotExist:
        return Response({'code': 403, 'msg': '您不是教練'}, status=403)

    today = timezone.localdate()
    try:
        campus, policy = _coach_leave_policy(request, coach,
            request.query_params.get('campus_id') if request.method == 'GET' else request.data.get('campus_id'))
    except ValueError as exc:
        return Response({'code': 400, 'msg': str(exc)}, status=400)
    if request.method == 'GET':
        from django.middleware.csrf import get_token
        get_token(request._request)
        return Response({'code': 200, 'data': {
            'today': today.isoformat(), 'minimum_start_date': (today+timedelta(days=policy.leave_advance_days)).isoformat(),
            'leave_advance_days': policy.leave_advance_days,
            'leave_max_consecutive_days': policy.leave_max_consecutive_days,
            'leave_daily_coach_limit': policy.leave_daily_coach_limit,
        }})

    from rest_framework.authentication import SessionAuthentication
    SessionAuthentication().enforce_csrf(request)
    Client.objects.select_for_update().get(pk=request.tenant.pk)
    start_date = request.data.get('start_date')
    end_date = request.data.get('end_date')
    raw_reason = request.data.get('reason')
    if not isinstance(start_date, str) or not isinstance(end_date, str) or not isinstance(raw_reason, str):
        return Response({'code': 400, 'msg': '日期及請假原因格式不正確'}, status=400)
    reason = raw_reason.strip()
    if len(reason) > 1000:
        return Response({'code': 400, 'msg': '請假原因最多1000字'}, status=400)

    if not start_date or not end_date or not reason:
        return Response({'code': 400, 'msg': '請填寫完整資料'}, status=400)

    # 日期驗證
    from datetime import datetime
    try:
        sd = datetime.strptime(start_date, '%Y-%m-%d').date()
        ed = datetime.strptime(end_date, '%Y-%m-%d').date()
    except ValueError:
        return Response({'code': 400, 'msg': '日期格式錯誤（YYYY-MM-DD）'}, status=400)

    if sd < today:
        return Response({'code': 400, 'msg': '不能申請過去的日期'}, status=400)
    if ed < sd:
        return Response({'code': 400, 'msg': '結束日期不能早於開始日期'}, status=400)

    leave_days = (ed - sd).days + 1
    if (sd - today).days < policy.leave_advance_days:
        return Response({
            'code': 400,
            'msg': f'請假需至少提前 {policy.leave_advance_days} 天；緊急狀況請聯絡主管代為核准',
        }, status=400)
    if leave_days > policy.leave_max_consecutive_days:
        return Response({
            'code': 400,
            'msg': f'一般申請最多連續 {policy.leave_max_consecutive_days} 天；較長假期請聯絡主管特別核准',
        }, status=400)

    day = sd
    while day <= ed:
        daily_leaves = CoachLeaveRequest.objects.filter(
            coach__client=request.tenant,
            status__in=['pending', 'approved'],
            start_date__lte=day,
            end_date__gte=day,
        )
        for leave_campus, campus_policy in policy.leave_campus_policies:
            scoped = daily_leaves.filter(coach__campuses=leave_campus) if leave_campus else daily_leaves
            if scoped.values('coach_id').distinct().count() >= campus_policy.leave_daily_coach_limit:
                label = f'（{leave_campus.name}）' if leave_campus else ''
                return Response({
                    'code': 400,
                    'msg': f'{day}{label} 已達每日 {campus_policy.leave_daily_coach_limit} 位教練請假上限，請改選日期或聯絡主管',
                }, status=400)
        day += timedelta(days=1)

    # 檢查是否已有重疊的 pending/approved 請假
    overlap = CoachLeaveRequest.objects.filter(
        coach=coach, status__in=['pending', 'approved'],
        start_date__lte=ed, end_date__gte=sd,
    ).exists()
    if overlap:
        return Response({'code': 400, 'msg': '該日期區間已有請假申請'}, status=400)

    # 找這段期間有沒有指派給這個教練的課
    affected = Reservation.objects.live().filter(
        preferred_coach=coach,
        group__client=request.tenant,
        bookings__is_deleted=False, bookings__date__gte=sd,
        bookings__date__lte=ed,
    ).exclude(status__in=['deleted', 'cancelled']).distinct()

    leave = CoachLeaveRequest.objects.create(
        coach=coach,
        start_date=sd,
        end_date=ed,
        reason=reason,
        status='pending',
    )
    if affected.exists():
        leave.affected_reservations.set(affected)

    return Response({
        'code': 200, 'msg': '請假申請已送出',
        'data': {
            'id': leave.id,
            'affected_count': affected.count(),
        },
    })


# ==================== 訂單寄信 ====================

@api_view(['GET', 'POST'])
@permission_classes([IsTenantManager])
def send_order_email(request, client_code, order_id):
    denied = _require_admin_permission(request, 'order_edit')
    if denied:
        return denied
    """
    寄信給訂單聯絡人
    POST /api/admin/<client>/orders/<id>/send-email/
    Body: { recipient_email, subject, message }
    """
    from .manual_notifications import require_target_permission, scoped_groups
    from .order_email_notifications import OrderEmailInput, deliver_order_email, prepare_email, mail_mode
    require_target_permission(request, 'order')
    group = scoped_groups(request).filter(pk=order_id).select_related('user', 'campus').first()
    if group is None:
        return Response({'code': 404, 'msg': '找不到目前校區範圍內的訂單'}, status=404)
    if request.method == 'GET':
        return Response({'code': 200, 'data': mail_mode()})
    serializer = OrderEmailInput(data=request.data)
    serializer.is_valid(raise_exception=True)
    delivery_id = prepare_email(request, group, serializer.validated_data)
    response_status, response = deliver_order_email(delivery_id)
    return Response(response, status=response_status)

# ==================== 後台登入 / 登出 / 當前用戶 ====================

@api_view(['POST'])
@permission_classes([AllowAny])
def admin_login(request, client_code):
    """
    後台帳號密碼登入
    POST /api/admin/<client>/login/
    Body: { "username": "...", "password": "..." }
    """
    username = request.data.get('username', '').strip()
    password = request.data.get('password', '')

    if not username or not password:
        return Response({'code': 400, 'msg': '請輸入帳號與密碼'}, status=400)

    user = authenticate(request, username=username, password=password)
    if not user:
        return Response({'code': 401, 'msg': '帳號或密碼錯誤'}, status=401)

    # 必須是 manager 或 superuser
    is_admin = user.is_superuser
    try:
        tenant = _resolve_tenant(request, type('V', (), {'kwargs': {'client_code': client_code}})())
        profile = staff_profile(user, tenant) if tenant else None
        if profile and profile.is_manager:
            is_admin = True
    except Exception:
        pass

    if not is_admin:
        return Response({'code': 403, 'msg': '此帳號無管理員權限'}, status=403)

    login(request, user)
    return Response({
        'code': 200, 'msg': '登入成功',
        'data': {
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'name': user.get_full_name() or user.username,
        },
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def admin_logout(request, client_code):
    """登出"""
    logout(request)
    return Response({'code': 200, 'msg': '已登出'})


@api_view(['GET'])
@permission_classes([AllowAny])
def admin_me(request, client_code):
    from .admin_permissions import console_permissions_for_user, has_vehicle_petty_cash_apply_grant

    if not request.user.is_authenticated:
        return Response({'code': 401, 'msg': '未登入'}, status=401)

    tenant = _resolve_tenant(request, None)
    if not tenant:
        return Response({'code': 404, 'msg': '找不到公司資料'}, status=404)

    is_superuser = request.user.is_superuser
    is_manager = False
    is_coach = False
    role = ''
    assigned_campus_ids = []
    profile = None
    tenant_coach = Coach.objects.filter(user=request.user, client=tenant).first()

    try:
        profile = staff_profile(request.user, getattr(request, 'tenant', None))
        is_manager = bool(profile.is_manager and profile.manager_client_id == tenant.pk)
        is_coach = bool(profile.is_coach and tenant_coach)
        role = profile.role if is_manager else ('coach' if is_coach else '')
        if is_manager:
            assigned_campus_ids = list(profile.campuses.filter(client=tenant).values_list('id', flat=True))
    except Exception:
        pass

    accessible_campuses, can_view_all = _campus_scope_for_user(request.user, tenant)
    campus_items = list(accessible_campuses.values('id', 'name', 'code', 'is_active'))
    if is_manager and not is_superuser and (
        not get_user_admin_permissions(request.user, request.tenant) or (not can_view_all and not campus_items)
    ):
        is_manager = False
        role = 'coach' if is_coach else ''
        assigned_campus_ids = []
    if is_coach and not is_manager and not is_superuser:
        campus_items = list(tenant_coach.campuses.filter(client=tenant, is_active=True).values('id', 'name', 'code', 'is_active'))
        can_view_all = False
        assigned_campus_ids = [campus['id'] for campus in campus_items]
    if not (is_superuser or is_manager or is_coach):
        return Response({'code': 403, 'msg': '此帳號沒有本公司可用的後台權限，請聯絡總部確認角色與校區指派'}, status=403)

    return Response({
        'code': 200,
        'msg': 'OK',
        'data': {
            'id': request.user.id,
            'username': request.user.username,
            'email': request.user.email,
            'name': request.user.get_full_name() or request.user.username,
            'is_superuser': is_superuser,
            'is_manager': is_manager,
            'is_coach': is_coach,
            'vehicle_petty_cash_apply': bool(is_coach and has_vehicle_petty_cash_apply_grant(profile)),
            'role': role,
            'assigned_campus_ids': assigned_campus_ids,
            'campuses': campus_items,
            'can_view_all_campuses': can_view_all,
            'permissions': console_permissions_for_user(request.user, request.tenant) if (is_superuser or is_manager) else [],
            'permission_definitions': ADMIN_PERMISSION_DEFINITIONS,
            'order_refund_charge_enabled': order_refund_charge_enabled(tenant),
            'order_import_enabled': order_import_enabled(tenant),
        },
    })


# ==================== 付款設定（銀行資訊 / 訂單表單選項）====================

BOOKING_FORM_OPTIONS_LOCATION_KEY = 'booking.form.options'
DEFAULT_MESSENGER_OPTIONS = ['LINE', 'WhatsApp', 'WeChat']
DEFAULT_REFERRAL_SOURCE_OPTIONS = [
    '朋友介紹',
    '舊生推薦',
    'Instagram',
    'Facebook',
    'Google 搜尋',
    '小紅書',
    'Dcard / PTT',
    'YouTube',
    '講座 / 限時活動',
    '抽獎活動',
    '其他',
]


def _normalize_string_options(value, fallback):
    if not isinstance(value, list):
        return list(fallback)
    seen = set()
    options = []
    for item in value:
        text = str(item or '').strip()
        if not text or text in seen:
            continue
        seen.add(text)
        options.append(text)
    return options or list(fallback)


def _get_booking_form_options(tenant):
    item = SiteContent.objects.filter(
        client=tenant,
        content_type='setting',
        location_key=BOOKING_FORM_OPTIONS_LOCATION_KEY,
    ).first()
    metadata = item.metadata if item and isinstance(item.metadata, dict) else {}
    return {
        'messenger_options': _normalize_string_options(
            metadata.get('messenger_options'),
            DEFAULT_MESSENGER_OPTIONS,
        ),
        'referral_source_options': _normalize_string_options(
            metadata.get('referral_source_options'),
            DEFAULT_REFERRAL_SOURCE_OPTIONS,
        ),
    }


def _save_booking_form_options(tenant, payload):
    current = _get_booking_form_options(tenant)
    messenger_options = _normalize_string_options(
        payload.get('messenger_options', current['messenger_options']),
        DEFAULT_MESSENGER_OPTIONS,
    )
    referral_source_options = _normalize_string_options(
        payload.get('referral_source_options', current['referral_source_options']),
        DEFAULT_REFERRAL_SOURCE_OPTIONS,
    )
    item = SiteContent.objects.filter(
        client=tenant,
        content_type='setting',
        location_key=BOOKING_FORM_OPTIONS_LOCATION_KEY,
    ).first()
    defaults = {
        'title': '訂單表單選項',
        'summary': '通訊軟體與訂單來源選項',
        'status': 'active',
        'metadata': {
            'messenger_options': messenger_options,
            'referral_source_options': referral_source_options,
        },
    }
    if item:
        for key, value in defaults.items():
            setattr(item, key, value)
        item.save()
    else:
        SiteContent.objects.create(
            client=tenant,
            content_type='setting',
            location_key=BOOKING_FORM_OPTIONS_LOCATION_KEY,
            **defaults,
        )
    return {
        'messenger_options': messenger_options,
        'referral_source_options': referral_source_options,
    }

@api_view(['GET', 'PUT'])
@permission_classes([IsTenantManager])
@transaction.atomic
def newebpay_settings_view(request, client_code=None):
    from django.middleware.csrf import get_token
    from rest_framework.authentication import SessionAuthentication
    from booking.newebpay_settings import configuration_status, save_configuration

    _require_headquarters(request)
    if not user_has_admin_permission(request.user, 'payment_accounts', request.tenant):
        raise PermissionDenied('沒有收款設定管理權限')
    if request.method == 'GET':
        get_token(request._request)
        return Response({'code': 200, 'data': configuration_status(request.tenant)})
    SessionAuthentication().enforce_csrf(request)
    tenant = Client.objects.select_for_update().get(pk=request.tenant.pk)
    try:
        if not isinstance(request.data, dict):
            raise ValueError('藍新設定格式錯誤')
        result = save_configuration(tenant, request.data)
    except ValueError as exc:
        return Response({'code': 400, 'msg': str(exc)}, status=400)
    return Response({'code': 200, 'data': result})


@api_view(['GET', 'PUT'])
@permission_classes([IsTenantManager])
@transaction.atomic
def payment_settings_view(request, client_code=None):
    permissions = set(get_user_admin_permissions(request.user, request.tenant))
    section = request.query_params.get('section')
    account_fields = {'bank_name', 'bank_branch', 'bank_account_number', 'bank_account_holder',
                      'order_management_email', 'currency_settings'}
    option_fields = {'messenger_options', 'referral_source_options'}
    selected_fields = set()
    if section in (None, 'accounts') and 'payment_accounts' in permissions:
        selected_fields.update(account_fields)
    if section in (None, 'booking-form') and 'booking_form_options' in permissions:
        selected_fields.update(option_fields)
    if not selected_fields or (request.method == 'PUT' and set(request.data) - selected_fields):
        raise PermissionDenied('沒有此設定的管理權限')
    if request.method == 'PUT' and not getattr(request, 'can_view_all_campuses', False):
        raise PermissionDenied('全公司付款設定只能由總部管理員修改')
    """
    GET  /api/admin/<client_code>/payment-settings/  讀取
    PUT  /api/admin/<client_code>/payment-settings/  更新
    """
    tenant = _resolve_tenant(request, type('V', (), {'kwargs': {'client_code': client_code}})())
    if not tenant:
        return Response({'code': 404, 'msg': '找不到客戶'}, status=404)

    if request.method == 'GET':
        from django.middleware.csrf import get_token

        get_token(request._request)
        form_options = _get_booking_form_options(tenant)
        from booking.currency import currency_settings_payload
        return Response({
            'code': 200, 'msg': 'OK',
            'data': {key: value for key, value in {
                'bank_name': tenant.bank_name,
                'bank_branch': tenant.bank_branch,
                'bank_account_number': tenant.bank_account_number,
                'bank_account_holder': tenant.bank_account_holder,
                'order_management_email': tenant.order_management_email,
                'currency_settings': currency_settings_payload(tenant),
                **form_options,
            }.items() if key in selected_fields},
        })

    # PUT
    payload = request.data or {}
    if 'order_management_email' in payload:
        from rest_framework.authentication import SessionAuthentication

        from Client.email_policy import PolicyError, clean_management_emails

        SessionAuthentication().enforce_csrf(request)
        try:
            # 最多 3 個信箱，以逗號分隔存在原欄位；單一舊值照舊可用。
            tenant.order_management_email = clean_management_emails(payload['order_management_email'])
        except PolicyError as exc:
            return Response({'code': 400, 'msg': exc.message, 'data': {'order_management_email': [exc.message]}}, status=400)
    from booking.currency import currency_settings_payload, validate_currency_settings
    currency_values = None
    if 'currency_settings' in payload:
        try:
            currency_values = validate_currency_settings(payload['currency_settings'])
        except ValueError as exc:
            return Response({'code': 400, 'msg': str(exc)}, status=400)
    for f in ('bank_name', 'bank_branch', 'bank_account_number', 'bank_account_holder'):
        if f in payload:
            setattr(tenant, f, (payload[f] or '').strip())
    tenant.save()
    form_options = _save_booking_form_options(tenant, payload) if option_fields.intersection(payload) else {}
    if currency_values is not None:
        from Resorts.models import PaymentCurrencySettings
        PaymentCurrencySettings.objects.update_or_create(client=tenant, defaults=currency_values)
    return Response({
        'code': 200, 'msg': '已更新',
        'data': {key: value for key, value in {
            'bank_name': tenant.bank_name,
            'bank_branch': tenant.bank_branch,
            'bank_account_number': tenant.bank_account_number,
            'bank_account_holder': tenant.bank_account_holder,
            'order_management_email': tenant.order_management_email,
            'currency_settings': currency_settings_payload(tenant),
            **form_options,
        }.items() if key in selected_fields},
    })
