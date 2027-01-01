from .tenant_scope import resort_for_course
import random
from collections import defaultdict
from datetime import datetime, time, timedelta
from dataclasses import dataclass

from django.db.models import F, Max, Min, Q

from .models import Reservation, Booking
from .capacity import coach_occupancy_bookings, held_coach_slots
from .lesson_member_origins import conflicting_origin_slots, live_origins
from .order_testing import exclude_test_orders
from .schedule_publication import photo_lessons
from .season_fairness import TIED, load_season_fairness
from Coach.employment import is_employed_on
from Coach.models import (
    Coach, CoachResort, CoachCourseLevel, CoachLeaveRequest,
    ABILITY_LEVEL_CHOICES, normalize_ability_level,
)
from Resorts.models import Resorts
from Coursekit.models import CourseCategory, CourseSession, CourseTemplate

COACH_PRICE_LEVEL_RANK = {
    'Lv1': 1,
    'Lv2': 2,
    'Lv3': 3,
    'director': 4,
}

ASSIGNED_RESERVATION_STATUSES = [
    'auto_assigned',
    'manually_assigned',
    'pending_coach_confirmation',
    'completed',
    'form_filled',
]

SCHEDULER_MUTABLE_STATUSES = ['created', 'auto_assigned', 'pending_coach_confirmation']


def _assignment_status_for_coach(coach, previous_status='created'):
    if coach.availability_status == 'passive':
        return 'pending_coach_confirmation'
    if previous_status == 'manually_assigned':
        return 'manually_assigned'
    return 'auto_assigned'


def _snapshot_reservation_state(reservation, snapshots):
    if reservation.id in snapshots:
        return
    snapshots[reservation.id] = {
        'preferred_coach_id': reservation.preferred_coach_id,
        'status': reservation.status,
        'bookings': [
            (booking.id, booking.is_scheduled)
            for booking in reservation.bookings.live().all()
        ],
    }


def _restore_reservation_snapshots(snapshots):
    for reservation_id, snapshot in snapshots.items():
        Reservation.objects.live().filter(id=reservation_id).update(
            preferred_coach_id=snapshot['preferred_coach_id'],
            status=snapshot['status'],
        )
        for booking_id, is_scheduled in snapshot['bookings']:
            Booking.objects.live().filter(id=booking_id).update(is_scheduled=is_scheduled)


def _coach_assignment_status_rank(coach):
    return 0 if coach.availability_status == 'active' else 1


def _week_start(day):
    # Booking.date is already the Taipei calendar date.
    return day - timedelta(days=day.weekday())


def _lesson_minutes(day, start, end):
    return max(0, (datetime.combine(day, end) - datetime.combine(day, start)).total_seconds() / 60)


def _weekly_lesson_minutes(bookings):
    minutes = defaultdict(int)
    for booking in bookings:
        minutes[_week_start(booking.date)] += _lesson_minutes(booking.date, booking.start_time, booking.end_time)
    return dict(minutes)


def _weekly_coach_load(coach_ids, weeks, *, exclude_ids=()):
    load = defaultdict(int)
    if not coach_ids or not weeks:
        return load

    week_ranges = Q(date__in=[])
    for week in sorted(weeks):
        week_ranges |= Q(date__range=(week, week + timedelta(days=6)))
    coach_tenant = F('reservation__preferred_coach__client_id')
    lessons = exclude_test_orders(Booking.objects.live(), 'reservation__group').filter(
        week_ranges,
        Q(reservation__group__client_id=coach_tenant)
        | Q(reservation__group__client__isnull=True, reservation__resort__client_id=coach_tenant),
        Q(reservation__status__in=ASSIGNED_RESERVATION_STATUSES)
        | Q(reservation__status='created', reservation__is_preferred_coach=True),
        reservation__preferred_coach_id__in=coach_ids,
        is_scheduled=True,
    ).exclude(
        Q(reservation__shared_course_class__status='cancelled')
        | Q(reservation__course_type__category__service_type=CourseCategory.SERVICE_TYPE_PHOTO)
        | Q(course_template__course_type__category__service_type=CourseCategory.SERVICE_TYPE_PHOTO)
        | Q(reservation_id__in=exclude_ids),
    ).values_list(
        'reservation__preferred_coach_id', 'reservation__shared_course_class_id',
        'date', 'start_time', 'end_time',
    )
    shared_slots = set()
    for coach_id, shared_id, day, start, end in lessons.iterator():
        week = _week_start(day)
        if week not in weeks:
            continue
        if shared_id is not None:
            key = (coach_id, shared_id, day, start, end)
            if key in shared_slots:
                continue
            shared_slots.add(key)
        load[coach_id, week] += _lesson_minutes(day, start, end)
    return load


def _weekly_assignment_cost(coach_id, minutes_by_week, weekly_load):
    # Expanded form of (old + added)**2 - old**2 for each affected week.
    return sum(added * (2 * weekly_load[coach_id, week] + added) for week, added in minutes_by_week.items())


def _load_fairness(resv_list, bookings_by_id, designated=()):
    """Season fairness per tenant: one aggregate query for a normal single-tenant run."""
    runs, coaches, designated_ids = defaultdict(dict), defaultdict(set), defaultdict(set)
    for resv, candidates in resv_list:
        tenant_id = resv.group.client_id
        runs[tenant_id][resv.pk] = bookings_by_id[resv.pk]
        coaches[tenant_id].update(coach.pk for coach in candidates)
    for resv, bookings in designated:
        tenant_id = resv.group.client_id
        runs[tenant_id][resv.pk] = bookings
        coaches[tenant_id].add(resv.preferred_coach_id)
        designated_ids[tenant_id].add(resv.pk)
    return {
        tenant_id: load_season_fairness(tenant_id, coaches[tenant_id], run, designated_ids=designated_ids[tenant_id])
        for tenant_id, run in runs.items() if tenant_id is not None
    }


def consecutive_reservation_groups(reservations):
    """Group automatically assigned, single-day reservations within one order."""
    ids = [reservation.pk for reservation in reservations if not reservation.is_preferred_coach]
    if len(ids) < 2:
        return []
    dates = Booking.objects.live().filter(reservation_id__in=ids).values('reservation_id').annotate(
        first_day=Min('date'), last_day=Max('date'),
    ).filter(first_day=F('last_day')).order_by('first_day', 'reservation_id')
    # Multi-day reservations already share a coach across all their bookings.
    blocks = []
    previous_day = None
    for reservation_id, day in dates.values_list('reservation_id', 'first_day'):
        if previous_day is None or (day - previous_day).days > 1:
            blocks.append([])
        blocks[-1].append(reservation_id)
        previous_day = day
    return [block for block in blocks if len(block) > 1]


def assign_coachs(reservations_to_assign=None, *, new_order=False, fallback=True):
    if reservations_to_assign is None:
        return _assign_same_coach()
    from .order_scheduler import assign_order
    return assign_order(reservations_to_assign, new_order=new_order, fallback=fallback)


def public_scheduling_conflict_details(report):
    details = report.get('conflict_details', {})
    public_reason = report.get('public_conflict_reason')
    return {**details, 'reason': public_reason} if public_reason else details


def _no_deadline():
    pass


def _keep_same_coach(resv_list, bookings_by_id, coach_busy_map, check):
    """Prefer the first reservation's coach in each coverable consecutive block."""
    by_order = defaultdict(list)
    for resv, _ in resv_list:
        if not resv.shared_course_class_id:
            by_order[resv.group_id].append(resv)
    positions = {resv.pk: index for index, (resv, _) in enumerate(resv_list)}
    continuity = {}
    for reservations in by_order.values():
        check()
        for group in consecutive_reservation_groups(reservations):
            check()
            members = [resv_list[index] for index in sorted(positions[pk] for pk in group)]
            bookings = [booking for pk in group for booking in bookings_by_id[pk]]
            if bookings_overlap(bookings):
                continue
            slots = _bookings_signature(bookings)
            common_ids = set.intersection(*({coach.pk for coach in candidates} for _, candidates in members))
            covering_ids = {coach_id for coach_id in common_ids if not any(
                is_conflict(*slot, coach_busy_map[coach_id]) for slot in slots
            )}
            if covering_ids:
                anchor = members[0][0]
                continuity.update((pk, (anchor, covering_ids)) for pk in group)
    return continuity


def _assign_same_coach(reservations_to_assign=None, *, keep_group_coach=False,
                       prefer_continuity=False, check=_no_deadline, order_coach_seed=None):
    """
    主要排程與分配教練的函數
    核心邏輯：
    1) 建立一個包含所有已存在且不可移動的預約的忙碌表。
    2) 處理傳入的、需要排程的預約。
    可以傳入一個 reservation 列表來只處理這些預約，否則會處理所有未分配的預約。
    返回: (success, report)
    """
    
    check()
    if reservations_to_assign is not None:
        # An administrative batch can include unchanged sibling lines. Manual
        # assignments and course history stay locked; explicitly changed lines
        # are reset to created by the caller before requesting a new assignment.
        reservations_to_assign = [reservation for reservation in reservations_to_assign
            if reservation.status not in ('manually_assigned', 'completed', 'form_filled', 'cancelled', 'deleted')]
        incoming_ids = {r.id for r in reservations_to_assign}
    else:
        incoming_ids = set()

    # 建立一個字典來儲存所有教練在特定日期的忙碌時段
    coach_busy_map = defaultdict(list)
    
    # --- 步驟 1: 建立基礎忙碌表，包含所有已確認且不可移動的預約 ---
    occupied = coach_occupancy_bookings().exclude(reservation_id__in=incoming_ids)
    dates = None
    if reservations_to_assign is not None:
        dates = set(Booking.objects.live().filter(reservation_id__in=incoming_ids).values_list('date', flat=True))
        tenant_ids = {reservation.group.client_id for reservation in reservations_to_assign}
        occupied = occupied.filter(date__in=dates)
        if None not in tenant_ids:
            occupied = occupied.filter(reservation__preferred_coach__client_id__in=tenant_ids)
    occupied = occupied.values_list(
        'reservation__preferred_coach_id', 'date', 'start_time', 'end_time',
    )
    for coach_id, day, start, end in occupied.iterator():
        check()
        coach_busy_map[coach_id].append((day, start, end))
    if reservations_to_assign is None:
        from Client.models import Client
        tenant_ids = Client.objects.values_list('pk', flat=True)
    else:
        tenant_ids = {reservation.group.client_id for reservation in reservations_to_assign}
    for tenant_id in tenant_ids:
        if tenant_id is not None:
            for coach_id, slot in held_coach_slots(client_id=tenant_id, dates=dates):
                check()
                coach_busy_map[coach_id].append(slot)

    # --- 處理手動指定的預約，確保它們不會與現有預約衝突 ---
    # 這部分邏輯在新的架構下需要重新審視，因為 'manually_assigned' 已經在上面被處理
    # 我們可以假設傳入的 reservations_to_assign 不包含手動指定的
    
    # 排序忙碌時間表
    for inst_id in coach_busy_map:
        coach_busy_map[inst_id].sort(key=lambda x: (x[0], x[1]))

    # --- 步驟 2: 收集並處理需要自動排程的預約 ---
    state_snapshots = {}
    if reservations_to_assign is not None:
        # 只處理傳入的預約
        all_unspecified = [r for r in reservations_to_assign if not r.is_preferred_coach]
    else:
        # 處理所有需要自動排程的預約
        all_unspecified = list(
            Reservation.objects.live().filter(is_preferred_coach=False, status='created', scheduling_locked=False)
        )
    origin_reservation_ids = set()
    
    # 處理指定教練的預約 (在傳入的列表中)
    order_coaches = {} if keep_group_coach else None
    designated_runs = []
    if reservations_to_assign is not None:
        origin_reservation_ids = set(live_origins().filter(
            booking__reservation_id__in=incoming_ids,
        ).values_list('booking__reservation_id', flat=True))
        preferred_in_request = [r for r in reservations_to_assign if r.is_preferred_coach]
        released_ids = incoming_ids.copy()
        for resv in preferred_in_request:
            check()
            _snapshot_reservation_state(resv, state_snapshots)
            coach = resv.preferred_coach
            if not coach:
                # 這裡應該不會發生，因為 is_preferred_coach=True
                continue
            if order_coaches is not None and order_coaches.setdefault(resv.group_id, coach.pk) != coach.pk:
                _restore_reservation_snapshots(state_snapshots)
                return False, {'error': '同一張訂單需要多位教練', 'reservation_id': resv.pk}

            specified_bookings = list(resv.bookings.live())
            profile = coach_profile_reasons(
                coach, client_id=resv.group.client_id or getattr(resv.resort, 'client_id', None),
                campus_id=resv.group.campus_id, language=resv.language,
                lesson_dates=(booking.date for booking in specified_bookings),
            )
            if profile:
                _restore_reservation_snapshots(state_snapshots)
                reason = coach_profile_message(coach, profile, resv.language)
                return False, {
                    'error': reason,
                    'reservation_id': resv.pk,
                    'reason_codes': profile,
                    'conflict_details': {
                        'identifier': f"於「{resv.resort.display_name if resv.resort else '?'}」的「{resv.get_course_type_display()}」",
                        'reason': reason,
                    },
                }
            if not coach_can_cover_bookings(specified_bookings, coach.id, check=check) or bookings_overlap(specified_bookings):
                _restore_reservation_snapshots(state_snapshots)
                reason = f'指定教練 {coach.name or coach.pk} 未開放此雪場、上課日期已有核准請假，或同組課程時段重疊'
                return False, {
                    'error': reason, 'reservation_id': resv.pk,
                    'conflict_details': {
                        'identifier': f"於「{resv.resort.display_name if resv.resort else '?'}」的「{resv.get_course_type_display()}」",
                        'reason': reason,
                    },
                }

            if not coach_matches_course_template(coach, resv.course_template):
                rule_label = course_template_restriction_label(resv.course_template) or '教練條件'
                error_msg = f"錯誤：指定教練 {coach.name} 不符合課程模板教練條件（{rule_label}）"
                resv.status = 'auto_assignment_failed'
                resv.save(update_fields=['preferred_coach', 'status'])
                _restore_reservation_snapshots(state_snapshots)
                return False, {
                    "error": error_msg,
                    "reservation_id": resv.id,
                    "conflict_details": {
                        "identifier": f"於「{resv.resort.display_name if resv.resort else '?'}」的「{resv.get_course_type_display()}」",
                        "reason": error_msg,
                    },
                }

            qualified_coaches = get_feasible_coaches(
                resv.language, resv.resort, resv.course_type_id,
                resv.max_ability_level, course_template=resv.course_template, check=check,
            )
            if coach not in qualified_coaches or not coach_matches_booking_templates(coach, resv, specified_bookings, qualified_template=resv.course_template):
                _restore_reservation_snapshots(state_snapshots)
                reason = '指定教練不符合此課程、語言或學員程度，請重新選擇教練'
                return False, {
                    'error': reason,
                    'reservation_id': resv.id,
                    'conflict_details': {
                        'identifier': f'「{resv.resort.display_name}」課程',
                        'reason': reason,
                    },
                }

            if resv.pk in origin_reservation_ids and conflicting_origin_slots(
                resv, specified_bookings, [(b.date, b.start_time, b.end_time) for b in specified_bookings],
                coach.pk, released_reservations=released_ids,
            ):
                _restore_reservation_snapshots(state_snapshots)
                return False, {'error': '同一原組同日堂次須由同一位教練授課', 'reservation_id': resv.pk,
                               'reason_codes': ['same_origin_day']}

            is_resv_conflict = False
            for b in resv.bookings.live().all():
                if is_conflict(b.date, b.start_time, b.end_time, coach_busy_map[coach.id]):
                    error_msg = f"錯誤：指定教練的預約 {resv.id} 與教練 {coach.name} 現有行程衝突"
                    resv.status = 'auto_assignment_failed'
                    resv.save(update_fields=['preferred_coach', 'status'])
                    _restore_reservation_snapshots(state_snapshots)
                    return False, {
                        "error": error_msg, "reservation_id": resv.id,
                        "failed_slots": [(b.date, b.start_time, b.end_time)],
                        "conflict_details": {"reason": "指定教練在此時段已有其他行程或暫留"},
                    }
            
            # 如果沒有衝突，則將其加入忙碌表並更新狀態
            booking_ids = []
            for b in resv.bookings.live().all():
                coach_busy_map[coach.id].append((b.date, b.start_time, b.end_time))
                booking_ids.append(b.id)
            
            resv.status = _assignment_status_for_coach(coach, resv.status)
            resv.save(update_fields=['preferred_coach', 'status'])
            Booking.objects.live().filter(id__in=booking_ids).update(is_scheduled=True)
            designated_runs.append((resv, specified_bookings))
            released_ids.discard(resv.pk)
            # print(f"成功鎖定指定教練預約 {resv.id} 給 {coach.name}")

    if order_coaches is not None and order_coach_seed:
        # 同單已排定的堂次所用的教練；本次請求裡客人指定的教練優先（setdefault 不覆蓋）。
        for group_id, coach_id in order_coach_seed.items():
            order_coaches.setdefault(group_id, coach_id)

    resv_list = []
    lesson_minutes = {}
    bookings_by_id = {}
    for resv in all_unspecified:
        check()
        _snapshot_reservation_state(resv, state_snapshots)
        rejected_ids = list(resv.rejected_coaches.values_list('id', flat=True))
        # 修正：傳遞 course_type 的 ID，而不是物件本身，以確保與預檢查的邏輯一致
        fi = get_feasible_coaches(
            resv.language,
            resv.resort,
            resv.course_type_id,
            resv.max_ability_level,
            rejected_coach_ids=rejected_ids,
            course_template=resv.course_template,
            automatic_only=True,
            check=check,
        )
        had_candidates = bool(fi)
        bookings = list(resv.bookings.live())
        covering_ids = coaches_covering_bookings(bookings, [coach.pk for coach in fi], check=check)
        fi = [coach for coach in fi if coach.pk in covering_ids
              and coach_matches_booking_templates(coach, resv, bookings, qualified_template=resv.course_template)]
        if not fi:
            # 細化原因，讓前端 / 後台能看出卡在哪
            reason = ('目前沒有同一位教練可上完這組所有日期。請核對教練的到離職日期、休假與開放校區。可嘗試進階排課，分日安排不同教練。'
                      if had_candidates else _diagnose_no_feasible_coach(resv))
            error_msg = f"預約 {resv.id} 找不到可行教練：{reason}"
            resv.status = 'auto_assignment_failed'
            resv.save(update_fields=['preferred_coach', 'status'])
            _restore_reservation_snapshots(state_snapshots)
            return False, {
                "error": error_msg,
                "reservation_id": resv.id,
                **({'public_conflict_reason': '目前沒有同一位教練可上完這組所有日期；教練可能已請假，或未開放此校區。可嘗試進階排課，分日安排不同教練。'}
                   if had_candidates else {}),
                "conflict_details": {
                    "identifier": f"於「{resv.resort.display_name if resv.resort else '?'}」的「{resv.get_course_type_display()}」",
                    "reason": reason,
                },
            }
        
        # 重置狀態以便重新分配
        resv.preferred_coach = None
        for b in bookings:
            b.is_scheduled = False
            b.save(update_fields=['is_scheduled'])
        resv.save(update_fields=['preferred_coach', 'status'])
        resv_list.append((resv, fi))
        bookings_by_id[resv.pk] = bookings
        lesson_minutes[resv.pk] = _weekly_lesson_minutes(bookings)

    # 根據可行教練數量排序，最難安排的先排
    resv_list.sort(key=lambda x: len(x[1]))

    capacity_report = _precheck_batch_capacity(resv_list, coach_busy_map, check=check)
    if capacity_report:
        _restore_reservation_snapshots(state_snapshots)
        return False, capacity_report

    # Preferred lessons already occupy their assigned slots.
    weekly_load = _weekly_coach_load(
        {coach.pk for _, candidates in resv_list for coach in candidates},
        {week for minutes in lesson_minutes.values() for week in minutes},
    )
    fairness = _load_fairness(resv_list, bookings_by_id, designated_runs)
    check()
    continuity = _keep_same_coach(resv_list, bookings_by_id, coach_busy_map, check) if prefer_continuity else None
    if reservations_to_assign is None:
        origin_reservation_ids = set(live_origins().filter(
            booking__reservation_id__in=bookings_by_id,
        ).values_list('booking__reservation_id', flat=True))
    success, report = backtrack_assign(
        resv_list, 0, coach_busy_map, weekly_load, lesson_minutes, order_coaches, continuity=continuity, check=check,
        fairness=fairness, origin_reservation_ids=origin_reservation_ids,
    )
    if success:
        affected_ids = set()
        affected_ids.update(resv.id for resv, _ in resv_list)
        if reservations_to_assign is not None:
            affected_ids.update(resv.id for resv in reservations_to_assign)
        pending_ids = list(
            Reservation.objects.live().filter(
                id__in=affected_ids,
                status='pending_coach_confirmation',
            ).values_list('id', flat=True)
        )
        report = {
            **report,
            'displaced_reservation_ids': [],
            'pending_coach_confirmation_reservation_ids': pending_ids,
        }
        return True, report
    else:
        _restore_reservation_snapshots(state_snapshots)
        return False, report

def _bookings_signature(bookings_list):
    return tuple(sorted((b.date, b.start_time, b.end_time) for b in bookings_list))


def _capacity_failure_report(resv, feasible_coaches, coach_busy_map, reason, *, check):
    resv.status = 'auto_assignment_failed'
    resv.save(update_fields=['status'], recalculate_fees=False)
    bookings_list = list(resv.bookings.live().all())
    conflict_dates = list(set(b.date for b in bookings_list))
    suggestions = _generate_suggestion_report(conflict_dates, feasible_coaches, coach_busy_map, check=check)
    return {
        "error": reason,
        "reservation_id": resv.id,
        "conflict_details": {
            "identifier": f"於「{resv.resort.display_name}」的「{resv.get_course_type_display()}」（最高能力：{resv.get_max_ability_level_display()}）課程",
            "reason": reason,
            "suggestions": suggestions.get("suggestions", {}),
        },
    }


def _precheck_batch_capacity(resv_list, coach_busy_map, *, check):
    groups = {}
    for resv, feasible_coaches in resv_list:
        check()
        bookings_list = list(resv.bookings.live().all())
        candidate_coaches = [
            coach for coach in feasible_coaches
            if can_assign_all_bookings(bookings_list, coach.id, coach_busy_map, check=check)
        ]
        if not candidate_coaches:
            return _capacity_failure_report(
                resv,
                feasible_coaches,
                coach_busy_map,
                "此日期時段目前沒有可用教練，請改選其他日期或等待客服協助安排。",
                check=check,
            )

        key = (
            _bookings_signature(bookings_list),
            tuple(sorted(coach.id for coach in candidate_coaches)),
        )
        if key not in groups:
            groups[key] = {
                "count": 0,
                "resv": resv,
                "candidate_coaches": candidate_coaches,
            }
        groups[key]["count"] += 1

    for group in groups.values():
        if group["count"] > len(group["candidate_coaches"]):
            return _capacity_failure_report(
                group["resv"],
                group["candidate_coaches"],
                coach_busy_map,
                f"此日期時段最多可安排 {len(group['candidate_coaches'])} 組，目前訂單需要 {group['count']} 組，請改選其他日期或等待客服協助安排。",
                check=check,
            )

    return None

def _diagnose_no_feasible_coach(resv):
    """逐項檢查為何找不到教練，回傳人話原因"""
    total = Coach.objects.exclude(availability_status='unavailable').count()
    if total == 0:
        return "後台尚未建立任何可上班的教練"

    by_lang = Coach.objects.exclude(availability_status='unavailable') \
        .filter(languages__contains=resv.language).count() if resv.language else total
    if by_lang == 0:
        return f"沒有教練會「{resv.language}」此語言"

    at_resort_ids = CoachResort.objects.filter(resort=resv.resort).values_list('coach_id', flat=True)
    by_resort = Coach.objects.filter(id__in=at_resort_ids).count()
    if by_resort == 0:
        return f"沒有教練在「{resv.resort.display_name}」執教"

    has_course = CoachCourseLevel.objects.filter(course_type=resv.course_type).count()
    if has_course == 0:
        return f"沒有教練設定可教「{resv.get_course_type_display()}」課程類型（請去後台「教練管理」設定教學項目）"

    template_obj = resolve_course_template(resv.course_template)
    template_rule = course_template_restriction_label(template_obj)
    if template_obj and template_obj.minimum_coach_price_level and template_rule:
        return f"符合語言/雪場/課程的教練，不符合模板教練條件（{template_rule}）"

    return "符合條件的教練都被排除（語言/雪場/課程/能力等級任一項不符）"


def _normalize_multiselect(value):
    if not value:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(',') if item.strip()]
    return list(value)


def _price_level_rank(value):
    return COACH_PRICE_LEVEL_RANK.get(value or '', 0)


def resolve_course_template(course_template):
    if not course_template:
        return None
    if isinstance(course_template, CourseTemplate):
        return course_template
    try:
        return CourseTemplate.objects.select_related('course_type').prefetch_related('allowed_coaches').get(id=course_template)
    except (TypeError, ValueError, CourseTemplate.DoesNotExist):
        return None


def course_template_restriction_label(course_template):
    course_template = resolve_course_template(course_template)
    if not course_template:
        return ''
    parts = []
    if course_template.minimum_coach_price_level:
        parts.append(course_template.get_minimum_coach_price_level_display())
    allowed_count = course_template.allowed_coaches.count()
    if allowed_count:
        parts.append(f'限定 {allowed_count} 位教練')
    return '、'.join(parts)


def coach_matches_course_template(coach, course_template, coach_course_level=None, allowed_coach_ids=None):
    course_template = resolve_course_template(course_template)
    if not course_template:
        return True

    if coach.client_id != course_template.course_type.category.client_id:
        return False

    if allowed_coach_ids is None:
        allowed_coach_ids = set(course_template.allowed_coaches.values_list('id', flat=True))
    if allowed_coach_ids and coach.pk not in allowed_coach_ids:
        return False

    minimum_level = course_template.minimum_coach_price_level
    if not minimum_level:
        return True

    if coach_course_level is None:
        coach_course_level = CoachCourseLevel.objects.filter(
            coach=coach,
            course_type=course_template.course_type,
        ).first()
    if not coach_course_level:
        return False

    return _price_level_rank(coach_course_level.price_level) >= _price_level_rank(minimum_level)


def get_feasible_coaches(language, resort, course_type, max_ability_level, rejected_coach_ids=None,
                         course_template=None, automatic_only=False, *, coach_ids=None, check=_no_deadline):
    """
    找出符合指定條件的可行教練列表。
    新的排序邏輯：
    1. 符合課程模板限定名單與最低等級
    2. 主動接課優先，需確認接課排在最後
    3. CoachCourseLevel 的 course_order (數字越小越優先)
    4. Coach 的 assignment_score (分數越低越優先)
    """
    check()
    if rejected_coach_ids is None:
        rejected_coach_ids = []

    course_template_obj = resolve_course_template(course_template)
    if course_template_obj and not course_type:
        course_type = course_template_obj.course_type_id
    allowed_coach_ids = set()
    if course_template_obj:
        allowed_coach_ids = set(course_template_obj.allowed_coaches.values_list('id', flat=True))

    # 0. 基礎查詢：只考慮可接課的教練
    available_coaches = Coach.objects.exclude(availability_status='unavailable')
    if coach_ids is not None:
        available_coaches = available_coaches.filter(pk__in=coach_ids)
    if resort.client_id:
        available_coaches = available_coaches.filter(client_id=resort.client_id)
    if automatic_only:
        available_coaches = available_coaches.filter(auto_assignment_enabled=True, is_support_coach=False)

    # 1. 語言能力
    available_coaches = available_coaches.filter(languages__contains=language)
    
    # 2. 雪場匹配
    coach_ids_at_resort = CoachResort.objects.filter(resort=resort).values_list('coach_id', flat=True)
    available_coaches = available_coaches.filter(id__in=coach_ids_at_resort)
    
    # 3. 課程與能力等級，並收集排序所需資訊
    
    available_coaches = list(available_coaches.exclude(pk__in=rejected_coach_ids))
    candidate_ids = [coach.pk for coach in available_coaches]
    levels = {}
    for level in CoachCourseLevel.objects.filter(coach_id__in=candidate_ids, course_type=course_type).order_by('pk'):
        check()
        levels.setdefault(level.coach_id, level)
    scores = {}
    for coach_id, score in CoachResort.objects.filter(
        resort=resort, coach_id__in=candidate_ids,
    ).order_by('pk').values_list('coach_id', 'assignment_score'):
        check()
        scores.setdefault(coach_id, score)

    qualified = []
    for coach in available_coaches:
        check()
        level = levels.get(coach.pk)
        if level and coach_teaches_ability(level, max_ability_level) and coach_matches_course_template(
            coach, course_template_obj, coach_course_level=level, allowed_coach_ids=allowed_coach_ids,
        ):
            qualified.append(coach)
    # Any template allowlist has already been applied to all remaining coaches.
    return sorted(qualified, key=lambda coach: (
        _coach_assignment_status_rank(coach), levels[coach.pk].course_order,
        scores.get(coach.pk, coach.assignment_score), coach.pk,
    ))


def coach_teaches_ability(course_level, desired_level):
    desired = ability_level_index(desired_level)
    return any(ability_level_index(level) >= desired for level in _normalize_multiselect(course_level.ability_levels))


class ManualAssignmentReason:
    TENANT_MISMATCH = 'tenant_mismatch'
    CAMPUS_MISMATCH = 'campus_mismatch'
    MISSING_RESORT = 'missing_resort'
    MISSING_LANGUAGE = 'missing_language'
    UNAVAILABLE_STATUS = 'unavailable_status'
    OUTSIDE_EMPLOYMENT = 'outside_employment'
    COURSE_TYPE = 'course_type'
    ABILITY_LEVEL = 'ability_level'
    TEMPLATE_ROSTER = 'template_roster'
    MIN_COACH_LEVEL = 'min_coach_level'
    REJECTED = 'rejected'
    ON_LEAVE = 'on_leave'
    SCHEDULE_CONFLICT = 'schedule_conflict'
    STAFF_LINK_HOLD = 'staff_link_hold'
    MISSING_BOOKINGS = 'missing_bookings'
    SAME_ORIGIN_DAY = 'same_origin_day'


@dataclass
class ManualAssignmentCandidate:
    coach: Coach
    reason_slots: dict[str, set[tuple]]

    @property
    def reason_codes(self):
        return list(self.reason_slots)


# Coach profile rules shared by the customer coach picker, checkout and the
# scheduler's designated-coach check, so a selectable coach is also schedulable.
LANGUAGE_LABELS = {'zh': '中文', 'en': '英文', 'yue': '粵語'}


def campus_coach_ids(coach_ids, campus_id, client_id):
    if not campus_id:
        return set()
    return set(Coach.objects.filter(
        pk__in=coach_ids, campuses__pk=campus_id, campuses__client_id=client_id,
    ).values_list('pk', flat=True))


def coach_profile_reasons(coach, *, client_id, campus_id=None, language=None, campus_coaches=None, lesson_dates=()):
    """Return the tenant, campus, language and availability rules this coach fails."""
    reason = ManualAssignmentReason
    reasons = []
    if not client_id or coach.client_id != client_id:
        reasons.append(reason.TENANT_MISMATCH)
    if campus_id:
        if campus_coaches is None:
            campus_coaches = campus_coach_ids([coach.pk], campus_id, client_id)
        if coach.pk not in campus_coaches:
            reasons.append(reason.CAMPUS_MISMATCH)
    if language and language not in _normalize_multiselect(coach.languages):
        reasons.append(reason.MISSING_LANGUAGE)
    if coach.availability_status == 'unavailable':
        reasons.append(reason.UNAVAILABLE_STATUS)
    if any(not is_employed_on(coach, day) for day in lesson_dates):
        reasons.append(reason.OUTSIDE_EMPLOYMENT)
    return reasons


def coach_profile_message(coach, reasons, language=None):
    reason = ManualAssignmentReason
    labels = {
        reason.TENANT_MISMATCH: '不屬於此公司',
        reason.CAMPUS_MISMATCH: '不屬於此校區',
        reason.MISSING_LANGUAGE: f'語言不含{LANGUAGE_LABELS.get(language, language)}',
        reason.UNAVAILABLE_STATUS: '目前不可接課',
        reason.OUTSIDE_EMPLOYMENT: '在所選上課日期不在職',
    }
    name = coach.name or f'教練 #{coach.pk}'
    return f"指定教練 {name} {'、'.join(labels[code] for code in reasons)}，請改選其他教練或「不指定教練」"


class CoachEligibilityError(ValueError):
    def __init__(self, coach, reasons, language=None):
        super().__init__(coach_profile_message(coach, reasons, language))
        self.reason_codes = list(reasons)


def require_coach_profile(coach, *, client_id, campus_id=None, language=None, lesson_dates=()):
    reasons = coach_profile_reasons(
        coach, client_id=client_id, campus_id=campus_id, language=language, lesson_dates=lesson_dates,
    )
    if reasons:
        raise CoachEligibilityError(coach, reasons, language)


def manual_assignment_occupancy(coach_ids, dates, *, released_reservations=(), released_bookings=(), hold_client_id=None):
    # A live, scheduled booking occupies its coach even for legacy reservation
    # statuses such as form_filled. The resort and campus do not limit occupancy.
    occupied = coach_occupancy_bookings(coach_ids).filter(date__in=dates).exclude(
        reservation_id__in=released_reservations,
    ).exclude(pk__in=released_bookings)
    busy = defaultdict(list)
    for coach_id, reservation_id, date, start, end in occupied.values_list(
        'reservation__preferred_coach_id', 'reservation_id', 'date', 'start_time', 'end_time',
    ):
        busy[coach_id].append((reservation_id, (date, start, end)))
    if hold_client_id is not None:
        for coach_id, slot in held_coach_slots(client_id=hold_client_id, dates=dates):
            if coach_id in coach_ids:
                busy[coach_id].append((None, slot))
    return busy


def check_manual_assignment(reservation, bookings, coaches, busy, *, slots, origin_released_reservations=()):
    """Check every lesson, using the saved or proposed slots supplied by the caller."""
    reason = ManualAssignmentReason
    client_id = reservation.group.client_id
    campus_id = reservation.group.campus_id
    coach_ids = [coach.pk for coach in coaches]
    dates = {date for date, _, _ in slots}
    template_slots = defaultdict(set)
    for booking, slot in zip(bookings, slots):
        template_slots[booking.course_template_id or reservation.course_template_id].add(slot)
    templates = {
        template.pk: template for template in CourseTemplate.objects.filter(pk__in=template_slots)
        .select_related('course_type__category').prefetch_related('allowed_coaches')
    }
    courses = []
    missing_course = set()
    for template_id, course_slots in template_slots.items():
        template = templates.get(template_id)
        kind = template.course_type if template else reservation.course_type
        if (template_id and template is None) or not kind or kind.category.client_id != client_id:
            missing_course.update(course_slots)
            continue
        roster = {coach.pk for coach in template.allowed_coaches.all()} if template else set()
        courses.append((kind.pk, roster, template.minimum_coach_price_level if template else None, course_slots))

    levels = {}
    for level in CoachCourseLevel.objects.filter(
        coach_id__in=coach_ids, course_type_id__in={kind_id for kind_id, _, _, _ in courses},
    ).order_by('pk'):
        levels.setdefault((level.coach_id, level.course_type_id), level)
    scores = {}
    if reservation.resort_id and reservation.resort.client_id in (None, client_id):
        for link in CoachResort.objects.filter(coach_id__in=coach_ids, resort_id=reservation.resort_id).order_by('pk'):
            scores.setdefault(link.coach_id, link.assignment_score)
    campus_coaches = campus_coach_ids(coach_ids, campus_id, client_id)
    rejected = {coach.pk for coach in reservation.rejected_coaches.all()} if reservation.pk else set()
    on_leave = defaultdict(set)
    if dates:
        for coach_id, start, end in CoachLeaveRequest.objects.filter(
            coach_id__in=coach_ids, status='approved', start_date__lte=max(dates), end_date__gte=min(dates),
        ).values_list('coach_id', 'start_date', 'end_date'):
            on_leave[coach_id].update(slot for slot in slots if start <= slot[0] <= end)

    available, unavailable = [], []
    for coach in coaches:
        coach_id = coach.pk
        reasons = defaultdict(set)

        def add(code, affected_slots=slots):
            reasons[code].update(affected_slots)

        profile = coach_profile_reasons(
            coach, client_id=client_id, campus_id=campus_id, language=reservation.language,
            campus_coaches=campus_coaches,
        )
        for code in (reason.TENANT_MISMATCH, reason.CAMPUS_MISMATCH):
            if code in profile:
                add(code)
        if coach_id not in scores:
            add(reason.MISSING_RESORT)
        for code in (reason.MISSING_LANGUAGE, reason.UNAVAILABLE_STATUS):
            if code in profile:
                add(code)
        if not slots:
            add(reason.MISSING_BOOKINGS)
        if missing_course:
            add(reason.COURSE_TYPE, missing_course)
        for kind_id, roster, minimum, course_slots in courses:
            level = levels.get((coach_id, kind_id))
            if level is None:
                add(reason.COURSE_TYPE, course_slots)
            elif not coach_teaches_ability(level, reservation.max_ability_level):
                add(reason.ABILITY_LEVEL, course_slots)
            if roster and coach_id not in roster:
                add(reason.TEMPLATE_ROSTER, course_slots)
            if minimum and (level is None or _price_level_rank(level.price_level) < _price_level_rank(minimum)):
                add(reason.MIN_COACH_LEVEL, course_slots)
        if coach_id in rejected:
            add(reason.REJECTED)
        if on_leave[coach_id]:
            add(reason.ON_LEAVE, on_leave[coach_id])
        origin_conflicts = conflicting_origin_slots(reservation, bookings, slots, coach_id,
                                                  released_reservations=origin_released_reservations)
        if origin_conflicts:
            add(reason.SAME_ORIGIN_DAY, origin_conflicts)
        busy_slots = [slot for pk, slot in busy.get(coach_id, ()) if pk is not None and pk != reservation.pk]
        held_slots = [slot for pk, slot in busy.get(coach_id, ()) if pk is None]
        for slot in slots:
            if not is_employed_on(coach, slot[0]):
                add(reason.OUTSIDE_EMPLOYMENT, (slot,))
            if is_conflict(*slot, busy_slots):
                add(reason.SCHEDULE_CONFLICT, (slot,))
            if is_conflict(*slot, held_slots):
                add(reason.STAFF_LINK_HOLD, (slot,))
            # Proposed lessons in the same save must also fit together.
            busy_slots.append(slot)

        candidate = ManualAssignmentCandidate(coach, dict(reasons))
        if reasons:
            unavailable.append(candidate)
        else:
            first_kind_id = courses[0][0]
            priority = (_coach_assignment_status_rank(coach), levels[coach_id, first_kind_id].course_order,
                        scores[coach_id], coach_id)
            available.append((priority, candidate))
    available.sort(key=lambda item: item[0])
    return [candidate for _, candidate in available] + unavailable


def ability_level_index(level):
    try:
        level = normalize_ability_level(level)
        # 修正：從 (key, value) 的 tuple 列表中，只取出 key 來尋找索引
        level_keys = [item[0] for item in ABILITY_LEVEL_CHOICES]
        return level_keys.index(level)
    except ValueError:
        # 如果找不到，回傳一個不可能的索引，避免錯誤
        return -1

def backtrack_assign(resv_list, idx, coach_busy_map, weekly_load, lesson_minutes, order_coaches=None, *,
                     continuity=None, check=_no_deadline, fairness=None, origin_reservation_ids=()):
    check()
    if idx == len(resv_list):
        return True, {}
        
    (resv, feasible_coaches) = resv_list[idx]
    bookings_list = list(resv.bookings.live().all())
    
    original_coach_id = resv.preferred_coach_id
    original_scheduled_status = [(b.id, b.is_scheduled) for b in bookings_list]
    original_status = resv.status

    if resv.pk in origin_reservation_ids:
        # Earlier tentative assignments are already scheduled in the database.
        # Recheck each branch against them and against existing assigned lessons.
        slots = [(b.date, b.start_time, b.end_time) for b in bookings_list]
        feasible_coaches = [coach for coach in feasible_coaches
                            if not conflicting_origin_slots(resv, bookings_list, slots, coach.pk)]

    minutes = lesson_minutes[resv.pk]
    preferred_ids = ()
    if continuity and resv.pk in continuity:
        anchor, covering_ids = continuity[resv.pk]
        preferred_ids = covering_ids if anchor == resv else (anchor.preferred_coach_id,)
    ranks = {}
    season = (fairness or {}).get(resv.group.client_id)
    if season is not None:
        open_coaches = [coach for coach in feasible_coaches
                        if can_assign_all_bookings(bookings_list, coach.pk, coach_busy_map, check=check)]
        ranks = season.rank(open_coaches, bookings_list)
    # Continuity (lost above the season band), active before passive, season band,
    # snowboard share, weekly load. The stable sort keeps the template/course/resort/ID
    # order (接課順序, 權重, pk) for the rest.
    ranked_coaches = sorted(feasible_coaches, key=lambda coach: (
        coach.pk not in preferred_ids or ranks.get(coach.pk, TIED)[0] > 0, _coach_assignment_status_rank(coach),
        *ranks.get(coach.pk, TIED), _weekly_assignment_cost(coach.pk, minutes, weekly_load),
    ))
    counted_minutes = {} if resv.group.is_test else minutes
    group_coach = order_coaches.get(resv.group_id) if order_coaches is not None else None
    # The order's coach may be replaced only when its season hours are above the band.
    forced_coach = group_coach if ranks.get(group_coach, TIED)[0] == 0 else None
    for inst in ranked_coaches:
        check()
        if forced_coach is not None and forced_coach != inst.pk:
            continue
        if can_assign_all_bookings(bookings_list, inst.id, coach_busy_map, check=check):
            added_group_coach = order_coaches is not None and group_coach is None
            if added_group_coach:
                order_coaches[resv.group_id] = inst.pk
            original_busy = []
            for b in bookings_list:
                coach_busy_map[inst.id].append((b.date, b.start_time, b.end_time))
                original_busy.append((b.date, b.start_time, b.end_time))
            coach_busy_map[inst.id].sort(key=lambda x: (x[0], x[1]))
            
            for week, added in counted_minutes.items():
                weekly_load[inst.pk, week] += added
            
            resv.preferred_coach_id = inst.id
            if original_status in SCHEDULER_MUTABLE_STATUSES:
                resv.status = _assignment_status_for_coach(inst, original_status)
            resv.save(update_fields=['preferred_coach', 'status'])
            for b in bookings_list:
                check()
                b.is_scheduled = True
                b.save(update_fields=['is_scheduled'])
                
            success, report = backtrack_assign(
                resv_list, idx + 1, coach_busy_map, weekly_load, lesson_minutes, order_coaches,
                continuity=continuity, check=check, fairness=fairness,
                origin_reservation_ids=origin_reservation_ids,
            )
            if success:
                return True, {}
            if added_group_coach:
                del order_coaches[resv.group_id]
                
            for week, added in counted_minutes.items():
                weekly_load[inst.pk, week] -= added
            for busy_slot in original_busy:
                coach_busy_map[inst.id].remove(busy_slot)
            coach_busy_map[inst.id].sort(key=lambda x: (x[0], x[1]))
            resv.preferred_coach_id = original_coach_id
            resv.status = original_status
            resv.save(update_fields=['preferred_coach', 'status'])
            for (b_id, old_sch) in original_scheduled_status:
                check()
                b = Booking.objects.live().get(id=b_id)
                b.is_scheduled = old_sch
                b.save(update_fields=['is_scheduled'])
            
    error_msg = f"預約 {resv.id} 在所有可行教練中都找不到無衝突的時段"

    # The caller restores the original snapshots on failure. Keep the state
    # intact here so the parent can retry this reservation with another coach.

    # Generate detailed suggestion report
    conflict_dates = list(set(b.date for b in bookings_list))
    suggestions = _generate_suggestion_report(conflict_dates, feasible_coaches, coach_busy_map, check=check)

    # 建立更詳細的報告，以便前端可以識別是哪個預約失敗了
    report = {
        "error": error_msg,
        "reservation_id": resv.pk,
        "conflict_details": {
            "identifier": f"於「{resv.resort.display_name}」的「{resv.get_course_type_display()}」（最高能力：{resv.get_max_ability_level_display()}）課程",
            "suggestions": suggestions.get("suggestions", {})
        }
    }
    return False, report

def coaches_covering_bookings(bookings, coach_ids, *, check=_no_deadline, check_employment=True):
    """Check date, tenant, campus, resort and leave for candidate coaches."""
    check()
    if not coach_ids:
        return set()
    available = Coach.objects.filter(pk__in=coach_ids).exclude(availability_status='unavailable')
    scopes = set()
    days = set()
    for booking in bookings:
        check()
        reservation = booking.reservation
        group = reservation.group
        client_id = group.client_id or getattr(reservation.resort, 'client_id', None)
        scopes.add((client_id, group.campus_id, reservation.resort_id))
        days.add(booking.date)
    for client_id, campus_id, resort_id in scopes:
        check()
        if client_id:
            available = available.filter(client_id=client_id)
        if campus_id:
            available = available.filter(campuses__pk=campus_id, campuses__client_id=client_id)
        if resort_id:
            available = available.filter(pk__in=CoachResort.objects.filter(resort_id=resort_id).values('coach_id'))
    if days:
        if check_employment:
            available = available.filter(
                Q(employment_start__isnull=True) | Q(employment_start__lte=min(days)),
                Q(employment_end__isnull=True) | Q(employment_end__gte=max(days)),
            )
        dates_on_leave = Q()
        for day in days:
            dates_on_leave |= Q(start_date__lte=day, end_date__gte=day)
        leave = CoachLeaveRequest.objects.filter(dates_on_leave, status='approved', coach_id__in=coach_ids)
        available = available.exclude(pk__in=leave.values('coach_id'))
    covered = set(available.values_list('pk', flat=True))
    check()
    return covered


def coach_can_cover_bookings(bookings_list, coach_id, *, check=_no_deadline, check_employment=True):
    return coach_id in coaches_covering_bookings(
        bookings_list, [coach_id], check=check, check_employment=check_employment,
    )


def can_assign_all_bookings(bookings_list, coach_id, coach_busy_map, *, check=_no_deadline, check_employment=True):
    if not coach_can_cover_bookings(bookings_list, coach_id, check=check, check_employment=check_employment):return False
    if bookings_overlap(bookings_list):return False
    busy_list = coach_busy_map[coach_id]
    for b in bookings_list:
        check()
        if is_conflict(b.date, b.start_time, b.end_time, busy_list):
            return False
    return True


def coach_matches_booking_templates(coach, reservation, bookings, *, qualified_template=None):
    templates = {booking.course_template or reservation.course_template for booking in bookings}
    qualified_type_id = qualified_template.course_type_id if qualified_template else reservation.course_type_id
    for template in templates - {qualified_template}:
        template_type_id = template.course_type_id if template else reservation.course_type_id
        if template_type_id != qualified_type_id:
            if not get_feasible_coaches(reservation.language, reservation.resort, template_type_id,
                    reservation.max_ability_level, course_template=template, coach_ids=[coach.pk]):
                return False
        elif not coach_matches_course_template(coach, template):
            return False
    return True


def bookings_overlap(bookings):
    ordered = sorted(bookings, key=lambda booking: (booking.date, booking.start_time))
    return any(first.date == second.date and first.end_time > second.start_time
               for first, second in zip(ordered, ordered[1:]))

def is_conflict(date, start, end, busy_list):
    for (d, s, e) in busy_list:
        if d == date:
            # time overlap => [start, end) 與 [s, e) 相交
            if not (end <= s or start >= e):
                return True
    return False

def _generate_suggestion_report(conflict_dates, all_potential_coaches, coach_busy_map, nearby_days=3, *, check=_no_deadline):
    """
    為衝突日期及前後 nearby_days 天，生成可用時段建議報告。
    報告每個日期包含上午/下午/全天的可用教練數量。
    """
    report = {}
    potential_coaches_set = set(all_potential_coaches)

    # 將衝突日期擴展為「衝突日 ± nearby_days」的集合
    dates_to_check = set()
    for cd in conflict_dates:
        for delta in range(-nearby_days, nearby_days + 1):
            dates_to_check.add(cd + timedelta(days=delta))

    approved_leaves = list(CoachLeaveRequest.objects.filter(
        coach_id__in=[coach.id for coach in potential_coaches_set],
        status='approved',
        start_date__lte=max(dates_to_check),
        end_date__gte=min(dates_to_check),
    ).values_list('coach_id', 'start_date', 'end_date')) if dates_to_check else []

    all_day_slots = [
        {'name': '上午', 'segments': [('09:00', '12:00')]},
        {'name': '下午', 'segments': [('13:00', '16:00')]},
        {'name': '全天', 'segments': [('09:00', '12:00'), ('13:00', '16:00')]},
    ]

    for check_date in sorted(dates_to_check):
        date_suggestions = {}
        for slot in all_day_slots:
            available = set()
            for coach in potential_coaches_set:
                check()
                if any(coach_id == coach.id and start <= check_date <= end
                       for coach_id, start, end in approved_leaves):
                    continue
                ok = True
                for start_s, end_s in slot['segments']:
                    start_t, end_t = _str_to_time(start_s), _str_to_time(end_s)
                    if is_conflict(check_date, start_t, end_t, coach_busy_map.get(coach.id, [])):
                        ok = False
                        break
                if ok:
                    available.add(coach.id)

            if available:
                date_suggestions[slot['name']] = {"available_sessions": len(available)}

        if date_suggestions:
            report[check_date.strftime('%Y-%m-%d')] = date_suggestions

    return {"suggestions": report}

def _parse_time_segments_from_db(slot_id):
    """
    透過 slot_id 從資料庫查詢 Course 物件，並解析其 main_time。
    取代舊的 _parse_time_ranges 函式。
    """
    try:
        # 首先嘗試從CourseTemplate模型查找
        course_template = CourseTemplate.objects.get(id=slot_id)
        # CourseTemplate沒有main_time，需要從CourseSession獲取時間段
        sessions = CourseSession.objects.filter(template=course_template, is_active=True)
        if sessions.exists():
            result = []
            for session in sessions:
                start_time_str = session.start_time.strftime('%H:%M')
                end_time_str = session.end_time.strftime('%H:%M')
                result.append((start_time_str, end_time_str))
            return result
        else:
            return []
    except CourseTemplate.DoesNotExist:
        try:
            # 如果CourseTemplate模型找不到，嘗試從CourseSession模型查找
            course_session = CourseSession.objects.get(id=slot_id)
            # 從CourseSession創建時間段
            start_time_str = course_session.start_time.strftime('%H:%M')
            end_time_str = course_session.end_time.strftime('%H:%M')
            return [(start_time_str, end_time_str)]
        except CourseSession.DoesNotExist:
            return []

def _str_to_time(time_s):
    return time(*map(int, time_s.split(':')))

def check_availability_and_get_suggestions(courses):
    """
    對一個包含多個課程請求的完整訂單進行可用性檢查。
    這是一個"全有或全無"的檢查。如果任何一個時段無法滿足，則整個訂單失敗，
    並返回詳細的衝突和建議報告。
    返回: (is_successful, report)
    """
    lang_map_reverse = {"中文": "zh", "英文": "en", "粵語": "yue"}
    
    # 步驟 1: 建立所有請求日期和可行教練的"世界狀態"
    all_requested_dates = set()
    all_potential_coaches = set()
    
    for course in courses:
        resort_name = course.get("resort")
        resort = resort_for_course(resort_name,template_id=course.get("courseTemplateId"),course_type_id=course.get("courseType"))
        
        # 收集所有請求的日期
        for slot in course.get("booking", []):
            all_requested_dates.add(datetime.strptime(slot['date'], '%Y-%m-%d').date())
        
        # 收集所有潛在的教練
        # 注意：這裡的 get_feasible_coachs 是一個簡化表示，我們需要根據課程要求來篩選
        # 直接傳遞參數，而不是創建臨時物件
        language_name = course.get("language", "中文")
        language_code = lang_map_reverse.get(language_name, language_name)
        feasible_coaches_for_course = get_feasible_coaches(
            language=language_code,
            resort=resort,
            course_type=course.get("courseType"),
            max_ability_level=course.get("abilityLevel"),
            course_template=course.get("courseTemplateId"),
            automatic_only=True,
        )
        all_potential_coaches.update(feasible_coaches_for_course)

    # 建立所有潛在教練在所有請求日期的忙碌時間表
    coach_busy_map = defaultdict(list)
    existing_bookings = Booking.objects.live().filter(
        reservation__preferred_coach__in=list(all_potential_coaches),
        date__in=list(all_requested_dates),
        is_scheduled=True,
        reservation__status__in=['auto_assigned', 'manually_assigned', 'pending_coach_confirmation', 'completed']
    )
    for b in existing_bookings:
        coach_busy_map[b.reservation.preferred_coach_id].append((b.date, b.start_time, b.end_time))

    # 步驟 2: 模擬預約並檢查衝突
    conflicts = {}
    is_order_successful = True
    
    for course in courses:
        resort_name = course.get("resort")
        resort = resort_for_course(resort_name,template_id=course.get("courseTemplateId"),course_type_id=course.get("courseType"))
        
        # 再次直接傳遞參數
        language_name = course.get("language", "中文")
        language_code = lang_map_reverse.get(language_name, language_name)
        feasible_coaches = get_feasible_coaches(
            language=language_code,
            resort=resort,
            course_type=course.get("courseType"),
            max_ability_level=course.get("abilityLevel"),
            course_template=course.get("courseTemplateId"),
            automatic_only=True,
        )
        
        for slot in course.get("booking", []):
            requested_date = datetime.strptime(slot['date'], '%Y-%m-%d').date()
            
            # 使用新的函式從資料庫獲取時間段
            time_segments = _parse_time_segments_from_db(slot.get("timeSlot"))
            
            if not time_segments:
                # 如果找不到時段，這是一個無效的請求，直接標記為失敗
                is_order_successful = False
                if requested_date not in conflicts:
                    conflicts[requested_date] = {"requested": slot.get("timeSlot"), "suggestions": {}}
                continue

            for start_s, end_s in time_segments:
                start_t, end_t = _str_to_time(start_s), _str_to_time(end_s)
                
                # 檢查是否有任何一個可行教練在該時段是空閒的
                is_slot_bookable = False
                for coach in feasible_coaches:
                    coach_busy = coach_busy_map[coach.id]
                    has_conflict = is_conflict(requested_date, start_t, end_t, coach_busy)
                    if not has_conflict:
                        is_slot_bookable = True
                        break # 找到一個就行
                
                if not is_slot_bookable:
                    is_order_successful = False
                    if requested_date not in conflicts:
                        conflicts[requested_date] = {"requested": slot.get("timeSlot"), "suggestions": {}}
    
    if is_order_successful:
        return True, {}

    # 步驟 3: 如果訂單失敗，生成詳細的建議報告
    conflict_date_objects = list(conflicts.keys())
    suggestions_report = _generate_suggestion_report(conflict_date_objects, list(all_potential_coaches), coach_busy_map)

    # 將請求的時段資訊加入報告中，以提供更完整的上下文
    final_report_conflicts = {}
    for date_obj, details in conflicts.items():
        date_str = date_obj.strftime('%Y-%m-%d')
        final_report_conflicts[date_str] = {
            "requested": details["requested"],
            "suggestions": suggestions_report.get("suggestions", {}).get(date_str, {})
        }

    return False, {"conflicts": final_report_conflicts}


def send_gmail(subject, body, to_email, *, client_id, bcc=()):
    from django.core.mail import EmailMessage
    from Client.outbound_email import send_tenant_email

    send_tenant_email(EmailMessage(subject, body, to=[to_email], bcc=list(bcc)), client_id=client_id)
    return 'ok'

def _reassign_by_splitting(reservation):
    """No single coach fits a merged multi-lesson reservation: reuse the order scheduler, which keeps one
    coach first and only splits per lesson template when it has to (小陌 2026-12-13). Rejected coaches are honoured."""
    if reservation.bookings.live().count() < 2:
        return False
    # Photo reservations are skipped by the order scheduler (it returns success without assigning), so never split them.
    if reservation.bookings.live().filter(photo_lessons()).exists():
        return False
    Reservation.objects.filter(pk=reservation.pk).update(status='created', preferred_coach=None)
    reservation.bookings.live().update(is_scheduled=False)
    success, _ = assign_coachs([reservation], new_order=False, fallback=True)
    reservation.refresh_from_db()
    # "success" alone can mean nothing was assigned; only a real coach counts.
    return bool(success and reservation.preferred_coach_id)


def reassign_single_reservation(reservation_id):
    """
    重新排課單個預約，不影響其他預約
    專門用於教練拒絕後的重新分配
    """
    print(f"\n=== 開始單個預約重新排課：Reservation ID {reservation_id} ===")
    
    try:
        reservation = Reservation.objects.live().get(id=reservation_id)
    except Reservation.DoesNotExist:
        print(f"錯誤：預約 {reservation_id} 不存在")
        return False
    if reservation.scheduling_locked:
        if reservation.status == 'created' and reservation.preferred_coach_id is None:
            reservation.status = 'auto_assignment_failed'
            reservation.save(update_fields=['status'])
        return False
    
    print(f"預約詳情：用戶={reservation.group.user}, 課程={reservation.course_type}, 狀態={reservation.status}")
    
    coach_ids = set(Coach.objects.values_list('pk', flat=True))
    dates = set(reservation.bookings.live().values_list('date', flat=True))
    occupancy = manual_assignment_occupancy(
        coach_ids, dates, released_reservations={reservation_id}, hold_client_id=reservation.group.client_id,
    )
    coach_busy_map = {coach_id: [slot for _, slot in occupancy[coach_id]] for coach_id in coach_ids}
    
    # 排序忙碌時間表
    for inst_id in coach_busy_map:
        coach_busy_map[inst_id].sort(key=lambda x: (x[0], x[1]))
    
    # 2. 檢查當前預約是否有可行的教練
    rejected_ids = list(reservation.rejected_coaches.values_list('id', flat=True))
    feasible_coaches = get_feasible_coaches(
        reservation.language,
        reservation.resort,
        reservation.course_type,
        reservation.max_ability_level,
        rejected_coach_ids=rejected_ids,
        course_template=reservation.course_template,
        automatic_only=True,
    )
    if not feasible_coaches:
        if _reassign_by_splitting(reservation):
            return True
        print(f"預約 {reservation_id} 沒有可行的教練，設為需要人工處理")
        reservation.status = 'auto_assignment_failed'  # 需人工排定教練
        reservation.preferred_coach = None
        reservation.save(update_fields=['preferred_coach', 'status'], recalculate_fees=False)
        
        # 清除 booking 的排程狀態
        for booking in reservation.bookings.live().all():
            booking.is_scheduled = False
            booking.save()
        
        return False
    
    print(f"可行教練：{[c.name for c in feasible_coaches]}")
    
    # 3. 備份當前狀態
    original_coach_id = reservation.preferred_coach_id
    original_bookings_scheduled = [(b.id, b.is_scheduled) for b in reservation.bookings.live().all()]
    
    # 4. 清除當前預約的教練和排程狀態
    reservation.preferred_coach = None
    reservation.save(update_fields=['preferred_coach'], recalculate_fees=False)
    for booking in reservation.bookings.live().all():
        booking.is_scheduled = False
        booking.save()
    
    # 5. 嘗試為這個預約分配教練
    bookings_list = list(reservation.bookings.live().all())
    
    minutes = _weekly_lesson_minutes(bookings_list)
    coach_ids = {coach.pk for coach in feasible_coaches}
    weekly_load = _weekly_coach_load(coach_ids, minutes.keys(), exclude_ids=(reservation_id,))
    fairness = load_season_fairness(
        reservation.group.client_id, coach_ids, {reservation.pk: bookings_list},
    )
    # 規則 1A：改派後同單不可同一天兩位教練、不可換超過一次（原本就違規的訂單不拿來擋）。
    from .order_scheduler import _fixed_coach_entries, violates_coach_continuity
    fixed = [] if reservation.shared_course_class_id else _fixed_coach_entries(
        {reservation.group_id}, {reservation.pk},
    ).get(reservation.group_id, [])

    def keeps_continuity(coach):
        if not fixed or violates_coach_continuity(fixed):
            return True
        return not violates_coach_continuity([*fixed, *((b.date, b.start_time, b.end_time, coach.pk) for b in bookings_list)])

    open_coaches = [
        coach for coach in feasible_coaches
        if coach_matches_booking_templates(coach, reservation, bookings_list, qualified_template=reservation.course_template)
        and can_assign_all_bookings(bookings_list, coach.id, coach_busy_map)
        and keeps_continuity(coach)
    ]
    ranks = fairness.rank(open_coaches, bookings_list)

    def coach_sort_key(coach):
        # Same order as the order scheduler. The stable sort keeps get_feasible_coaches'
        # 接課順序, 分派權重 (resort weight, else coach weight) and pk for equal keys.
        return (
            _coach_assignment_status_rank(coach),
            *ranks.get(coach.pk, TIED),
            _weekly_assignment_cost(coach.pk, minutes, weekly_load),
        )
    
    feasible_coaches.sort(key=coach_sort_key)
    
    # 6. 嘗試分配每個可行的教練
    for coach in feasible_coaches:
        print(f"嘗試分配教練：{coach.name} (ID: {coach.id})")
        
        # 檢查是否可以分配所有時段
        if (coach_matches_booking_templates(coach, reservation, bookings_list, qualified_template=reservation.course_template)
                and can_assign_all_bookings(bookings_list, coach.id, coach_busy_map)
                and keeps_continuity(coach)):
            print(f"教練 {coach.name} 無時間衝突，進行分配")
            
            # 分配成功
            reservation.preferred_coach = coach
            
            # 根據教練狀態設置預約狀態
            if coach.availability_status == 'passive':
                reservation.status = 'pending_coach_confirmation' # 等待教練確認
                print(f"教練 {coach.name} 為 passive 狀態，設置為等待確認")
            else:
                reservation.status = 'auto_assigned' # 已自動排定教練
                print(f"教練 {coach.name} 為 active 狀態，直接確認")
            
            reservation.save(update_fields=['preferred_coach', 'status'], recalculate_fees=False)
            
            # 設置 booking 為已排程
            for booking in bookings_list:
                booking.is_scheduled = True
                booking.save()
            
            print(f"成功將預約 {reservation_id} 分配給教練 {coach.name}")
            return True
        else:
            print(f"教練 {coach.name} 有時間衝突，跳過")
    
    # 7. 單一教練排不下：改走逐堂拆教練（同教練優先、真的不行才拆），仍不行才轉人工
    if _reassign_by_splitting(reservation):
        return True
    print(f"無法為預約 {reservation_id} 找到合適的教練")
    
    reservation.preferred_coach_id = original_coach_id
    reservation.status = 'manual_assignment_needed' # 需人工排定教練
    reservation.save(update_fields=['preferred_coach', 'status'], recalculate_fees=False)
    
    # 恢復 booking 狀態
    for booking_id, was_scheduled in original_bookings_scheduled:
        booking = Booking.objects.live().get(id=booking_id)
        booking.is_scheduled = was_scheduled
        booking.save()
    
    print(f"已將預約 {reservation_id} 設為需要人工處理")
    return False
