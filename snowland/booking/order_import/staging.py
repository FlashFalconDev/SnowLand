"""Tenant-scoped review queue for general order imports."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from time import monotonic

from cryptography.fernet import InvalidToken
from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from Client.models import Client, ClientMemberProfile
from Client.tenant_settings import order_import_enabled
from Coach.models import Coach
from booking.models import Booking, OrderAmendment, OrderAmendmentEvent, OrderImportBatch, Payment, Reservation, ReservationGroup
from booking.order_scheduler import CoursePart, ReoptimizationTimedOut, _deadline_check, _solve
from booking.scheduler import check_manual_assignment, coaches_covering_bookings, get_feasible_coaches, is_conflict, manual_assignment_occupancy

from .parser import GENERAL, HEADERS, MAX_CELL, InputRow, blank, parse_file
from .service import (
    COACH_MESSAGES, MEMBER_MESSAGES, PREVIEW_TTL, SOURCE, CommitError, already_imported, batch_cipher, create_order, has_error,
    import_balance_setup, json_bytes, lesson_units, lock_batch, mask_contact_key, order_fingerprint, order_result, placement_issues,
    purge_expired_previews, resort_slot, serialize, split_reason_issues,
)
from .validation import (
    ABILITY, ADDON_FEE, CAMPUS, COACH, COACH_FEE, CUSTOMER_COACH, DAY, DISCOUNT, EMAIL, END, EQUIPMENT, FEE,
    IMPORT_CURRENCY, KEY, LANGUAGE, METHOD, ORIGINAL, PEOPLE, PHONE, RECEIVED, RESORT, START, TAIPEI, TEMPLATE,
    Validator, group_rows, issue, redact,
)

STAGING_VERSION = 2
REVIEW_CODES = {'price_mismatch', 'price_unavailable', 'lesson_price_gap', 'order_price_gap', 'equipment_pending',
                'replacement_receipt', 'closed', 'full', 'manual_schedule', 'use_first_contact', 'use_first_campus',
                'member_phone_review', 'member_changed_during_review', 'issues_changed_during_review'}
MANUAL_ASSIGNMENT_CODES = {'coach_conflict', 'no_available_coach', 'schedule_timeout'}
PREVIEW_FIELDS = {
    CUSTOMER_COACH, COACH, CAMPUS, RESORT, TEMPLATE, DAY, START, END, PEOPLE, ABILITY,
    FEE, RECEIVED, ORIGINAL, DISCOUNT, COACH_FEE, ADDON_FEE, EQUIPMENT, LANGUAGE,
}
AUDIT_VALUE_FIELDS = {DAY, START, END, PEOPLE, FEE, RECEIVED, ORIGINAL, DISCOUNT, COACH_FEE, ADDON_FEE}


@dataclass
class Candidate:
    key: str
    rows: list
    order: object = None
    issues: list = field(default_factory=list)
    totals: dict = field(default_factory=dict)
    assignments: dict = field(default_factory=dict)
    fingerprint: str = ''
    paid: Payment | None = None
    bank: dict = field(default_factory=dict)
    phone_members: dict = field(default_factory=dict)
    shared_phone: bool = False
    has_phone_match: bool = False

    @property
    def first(self):
        return self.rows[0].number

    def add_issue(self, code, message, *columns, warning=False, row=None):
        self.issues.append(issue(row or self.first, self.key, 'warning' if warning else 'error', code, message, *columns))

    def result(self, status=None, **extra):
        # Same grouping create_order() will use, so the preview shows one group per Reservation.
        groups = {
            lesson.row_number: number
            for number, unit in enumerate(lesson_units(self.order.lessons, self.assignments), 1) for lesson in unit
        } if self.order else {}
        if status is None:
            status = 'error' if has_error(self.issues) else 'full' if self.full else 'ready'
        return mask_contact_key(order_result(
            self.first, self.key, status, self.issues,
            source_rows=len(self.rows), source_row_numbers=[row.number for row in self.rows],
            lessons=len(self.order.lessons) if self.order else len(self.totals.get('lesson_amounts', [])),
            review_required=status in ('error', 'full') or any(item['code'] in REVIEW_CODES for item in self.issues),
            **({'member': issue(self.first, self.key, 'ok', self.order.member_code,
                               MEMBER_MESSAGES[self.order.member_code], EMAIL)} if self.order else {}),
            **({
                'member_snapshot': self.member_snapshot,
                'member_choices': [{'ref': ref, 'label': masked_account(user)} for ref, user in self.phone_members.items()]
                if self.phone_review else None,
                'lesson_details': [
                    {'row_number': lesson.row_number, 'date': lesson.slot.date.isoformat(),
                     'start': serialize(lesson.slot.start_time), 'end': serialize(lesson.slot.end_time),
                     'course': lesson.slot.template.name, 'resort': lesson.resort.display_name or lesson.resort.name,
                     'duration_hours': lesson.slot.template.duration_hours, 'course_fee': lesson.course_fee,
                     'group': groups[lesson.row_number],
                     'coach': self.assignments[lesson.row_number].name if lesson.row_number in self.assignments else None,
                     # 客人指定教練的列要在預覽上標出來，審查的人才不會把它當成一般人工排定。
                     'designated': bool(lesson.designated),
                     'requested_coach': lesson.coach.name if lesson.designated and lesson.coach else None}
                    for lesson in self.order.lessons
                ],
            } if self.order else {}),
            can_defer_assignment=bool(self.manual_reasons) and all(
                item['code'] in MANUAL_ASSIGNMENT_CODES for item in self.issues if item['level'] == 'error'
            ),
            **self.totals, **extra,
        ), self.rows)

    @property
    def full(self):
        return any(item['code'] == 'full' for item in self.issues)

    @property
    def phone_review(self):
        return self.has_phone_match or self.shared_phone

    @property
    def member_snapshot(self):
        if self.order is None:
            return None
        order = self.order
        identity = [order.member_code, getattr(order.user, 'pk', None), order.fields[EMAIL],
                    list(self.phone_members), self.phone_review]
        return salted_hmac('snowland.order_import.member', json.dumps(identity), algorithm='sha256').hexdigest()

    @property
    def manual_reasons(self):
        return {item['row_number']: item['message_zh'] for item in self.issues if item['code'] in MANUAL_ASSIGNMENT_CODES}


def masked_account(user):
    local, _, domain = user.email.partition('@')
    suffix = local[-1:] if len(local) > 2 else ''
    return f'{local[:1]}＊＊＊{suffix}@{domain[:1]}＊＊＊' if domain else '未設定信箱'


def prepare_member_choices(tenant, candidates):
    addresses = defaultdict(set)
    for candidate in candidates:
        if candidate.order:
            fields = candidate.order.fields
            addresses[fields[PHONE]].add(fields[EMAIL])
    for candidate in candidates:
        order = candidate.order
        if order is None or order.user is not None:
            continue
        phone = order.fields[PHONE]
        phone_users = ReservationGroup.all_objects.filter(
            client=tenant, is_test=False, user_id__isnull=False, booking_contact__phone=phone,
        ).values('user_id')
        # The opaque reference changes when the actual login identity changes.
        matched_users = list(User.objects.filter(pk__in=phone_users).order_by('pk'))
        candidate.has_phone_match = bool(matched_users)
        candidate.phone_members = {
            salted_hmac('snowland.order_import.phone_match', f'{tenant.pk}:{user.pk}:{user.email}',
                        algorithm='sha256').hexdigest(): user
            for user in matched_users if user.is_active
        }
        candidate.shared_phone = len(addresses[phone]) > 1
        if candidate.phone_review:
            candidate.add_issue(
                'member_phone_review', '同一電話對應不同信箱，請逐筆核對並選擇帳號。', PHONE, EMAIL, warning=True,
            )


def price_lessons(candidate):
    from booking.api_views import PriceCalculationError, compute_addon_fees_authoritative, compute_course_price_authoritative

    order = candidate.order
    units = lesson_units(order.lessons, {lesson.row_number: lesson.coach for lesson in order.lessons})
    equipment_owners = {unit[0].row_number for unit in units if unit[0].equipment == 'purchaseAssistanceTime'}
    priced = []
    for lesson in order.lessons:
        template = lesson.slot.template
        coach_fee, _, equipment_fee = compute_addon_fees_authoritative(
            resort=lesson.resort, coach=lesson.coach if lesson.designated else None,
            course_type=template.course_type, language=lesson.language,
            equipment_value=lesson.equipment if lesson.row_number in equipment_owners else None,
            people_count=lesson.people, bookings_count=1, course_template=template,
        )
        # Y is the agreed total for this past purchase. Changing the breakdown
        # must preserve it and the actual receipt in Q.
        for column, excel, calculated in (
            (COACH_FEE, lesson.coach_fee, coach_fee),
            (ADDON_FEE, lesson.addon_fee if not order.addons else None, equipment_fee),
        ):
            comparable = (lesson.designated or coach_fee > 0) if column == COACH_FEE else lesson.equipment == 'purchaseAssistanceTime'
            if comparable and excel is not None and excel != calculated:
                candidate.add_issue('price_mismatch', f'{column}：系統 {calculated:,} 元，Excel {excel:,} 元。',
                                    column, warning=True, row=lesson.row_number)
        addon_fee = lesson.addon_fee
        if lesson.equipment == 'purchaseAssistanceTime' and not order.addons:
            addon_fee = None
        actual_coach_fee = coach_fee if lesson.designated or coach_fee else lesson.coach_fee
        adjusted = replace(lesson, coach_fee=actual_coach_fee, equipment_fee=equipment_fee, addon_fee=addon_fee)
        if adjusted.course_fee < 0:
            candidate.add_issue('fee_split_exceeds_original', '系統費用加總超過 Excel 原價，請核對原價與加購。',
                                COACH_FEE, ADDON_FEE, warning=False, row=lesson.row_number)
        try:
            course_price = compute_course_price_authoritative(
                template_id=template.pk, resort_name=lesson.resort.name, people_count=lesson.people,
                course_date=lesson.slot.date, client=lesson.resort.client,
            )
        except PriceCalculationError:
            candidate.add_issue(
                'price_unavailable', f'系統無法計算此堂原價，請核對 Excel 原價 {lesson.original:,} 元。',
                ORIGINAL, warning=True, row=lesson.row_number,
            )
        else:
            system_total = course_price + coach_fee + equipment_fee + (addon_fee or 0)
            if system_total != lesson.original:
                candidate.add_issue(
                    'price_mismatch', f'折扣前總額：系統 {system_total:,} 元，Excel {lesson.original:,} 元。',
                    ORIGINAL, warning=True, row=lesson.row_number,
                )
        priced.append(adjusted)
    amounts = {row['row_number']: row for row in candidate.totals.get('lesson_amounts', [])}
    for lesson in priced:
        amounts[lesson.row_number].update(course_fee=lesson.course_fee, coach_fee=lesson.coach_fee)
        if lesson.equipment_fee:
            amounts[lesson.row_number]['equipment_fee'] = lesson.equipment_fee
    candidate.order = replace(order, lessons=priced)


def replacement_history_archived(original, receipts, tenant):
    group_ids = {original.reservation_group_id, *(original.DataJSON.get('import_predecessor_ids') or [])}
    if any(payment.reservation_group_id not in group_ids for payment in receipts):
        return False
    archived = ReservationGroup.all_objects.filter(pk__in=group_ids, client=tenant, is_deleted=True, is_test=False)
    if archived.count() != len(group_ids):
        return False
    # The live managers hide descendants of an archived order even when the
    # descendants themselves were never archived. Check their own flags.
    amendments = OrderAmendment.all_objects.filter(Q(group_id__in=group_ids) | Q(revision__group_id__in=group_ids))
    return (
        not Payment.all_objects.filter(reservation_group_id__in=group_ids, is_deleted=False).exists()
        and not amendments.filter(
            Q(is_deleted=False) | Q(revision__is_deleted=False) | ~Q(group_id=F('revision__group_id')),
        ).exists()
        and not OrderAmendmentEvent.all_objects.filter(amendment__in=amendments, is_deleted=False).exists()
    )


def check_source(validator, candidate, *, lock):
    order = candidate.order
    fingerprint = order_fingerprint(order)
    candidate.fingerprint = fingerprint
    _, duplicate = already_imported(validator, order, fingerprint)
    if duplicate:
        candidate.add_issue('source_order_conflict', duplicate['message_zh'], KEY)
        return
    # Older imports can have a source key in their original payment without a
    # fingerprint. Multiple archived receipts are never silently consolidated.
    receipts = Payment.all_objects.filter(
        reservation_group__client=validator.tenant, reservation_group__is_test=False,
        DataJSON__source_order_number=order.key,
    )
    if lock:
        receipts = receipts.select_for_update()
    receipts = [payment for payment in receipts.order_by('pk') if payment.DataJSON.get('source_order_number') == order.key]
    if not receipts:
        return
    originals = [payment for payment in receipts if payment.DataJSON.get('import_source') in (
        SOURCE, '2627_訂單清單表_匯入系統',
    )]
    original = originals[0] if len(originals) == 1 else None
    settlement = original.DataJSON.get('settlement') if original else None
    same_receipt = (
        original and original.is_deleted and original.status == 'paid'
        and original.DataJSON.get('amount') == order.amount and original.payment_method == order.fields[METHOD]
        and (original.user_id == getattr(order.user, 'pk', None)
             or any(user.pk == original.user_id for user in candidate.phone_members.values()))
        and (settlement in (None, {}) or (
            isinstance(settlement, dict) and settlement.get('currency') == IMPORT_CURRENCY
            and settlement.get('base_amount') == settlement.get('amount') == order.amount
        ))
    )
    if not same_receipt or not replacement_history_archived(original, receipts, validator.tenant):
        candidate.add_issue('replacement_receipt_conflict', '原收款與本列無法安全核對。請先由財務確認同源款項。', KEY)
        return
    candidate.paid = original
    candidate.add_issue('replacement_receipt', '已核對到同源原收款。逐筆確認後沿用該筆收款。', warning=True)


def lesson_booking(tenant, order, lesson):
    slot = lesson.slot
    return Booking(
        reservation=Reservation(group=ReservationGroup(client=tenant, campus=order.fields[CAMPUS]),
                                resort=lesson.resort, course_template=slot.template, course_type=slot.template.course_type,
                                max_ability_level=lesson.highest_level, language=lesson.language),
        course_template=slot.template, date=slot.date, start_time=slot.start_time, end_time=slot.end_time,
    )


def proposed_assignments(tenant, candidates):
    fixed = []
    for candidate in candidates:
        if candidate.order is not None and not has_error(candidate.issues):
            fixed.extend((candidate, lesson) for lesson in candidate.order.lessons if lesson.coach)
    coach_ids = {lesson.coach.pk for _, lesson in fixed}
    dates = {lesson.slot.date for _, lesson in fixed}
    busy = manual_assignment_occupancy(coach_ids, dates, hold_client_id=tenant.pk) if coach_ids else defaultdict(list)
    planned = defaultdict(list)
    holders = defaultdict(list)
    for designated in (True, False):
        eligible = defaultdict(list)
        for candidate, lesson in fixed:
            if lesson.designated != designated:
                continue
            booking = lesson_booking(tenant, candidate.order, lesson)
            slot = (booking.date, booking.start_time, booking.end_time)
            checked, = check_manual_assignment(booking.reservation, [booking], [lesson.coach], busy, slots=[slot])
            if checked.reason_codes:
                message = '、'.join(COACH_MESSAGES.get(code, '教練不符合指派條件') for code in checked.reason_codes)
                candidate.add_issue('coach_conflict', message, CUSTOMER_COACH if designated else COACH, row=lesson.row_number)
            else:
                eligible[lesson.coach.pk].append((candidate, lesson, slot))
        for coach_id, lessons in eligible.items():
            if designated:
                # Eligible designations awaiting review still block lower-priority manual assignments.
                busy[coach_id].extend((0, slot) for _, _, slot in lessons)
            for index, (candidate, lesson, slot) in enumerate(lessons):
                # Automatic orders must avoid eligible fixed slots, including conflicts awaiting review.
                planned[coach_id].append(slot)
                holders[coach_id].append((slot, candidate.first))
                if is_conflict(*slot, (other for i, (_, _, other) in enumerate(lessons) if i != index)):
                    candidate.add_issue(
                        'coach_conflict', '同批次有同優先級的訂單指定此教練在重疊時段上課。',
                        CUSTOMER_COACH if designated else COACH, row=lesson.row_number,
                    )
                else:
                    candidate.assignments[lesson.row_number] = lesson.coach

    requested_slots = Counter()
    now = timezone.localtime(timezone=TAIPEI)
    prioritized = sorted(candidates, key=lambda row: (
        min((0 if lesson.designated else 1 if lesson.coach else 2 for lesson in row.order.lessons), default=2)
        if row.order else 3, row.first,
    ))
    for candidate in prioritized:
        if candidate.order is None or any(
            item['level'] == 'error' and item['code'] not in MANUAL_ASSIGNMENT_CODES for item in candidate.issues
        ):
            continue
        order = candidate.order
        candidate.issues.extend(placement_issues(tenant, order, prior_slots=requested_slots, check_coach=False))
        automatic = []
        for lesson in order.lessons:
            if lesson.coach:
                continue
            if (lesson.slot.date, lesson.slot.start_time) <= (now.date(), now.time()):
                candidate.add_issue('manual_schedule', '課程已開始，請確認是否先建單待人工排課。',
                                    COACH, warning=True, row=lesson.row_number)
                continue
            if not lesson.resort.auto_scheduling_enabled:
                continue
            automatic.append(lesson)
        if automatic and not has_error(candidate.issues):
            assign_automatic(tenant, candidate, automatic, planned, holders)
        if not has_error(candidate.issues) and not candidate.full:
            requested_slots.update(resort_slot(lesson) for lesson in order.lessons)


NO_COACH_MESSAGE = '這一堂沒有符合雪場、課程、語言與時段的可排教練。請調整教練或時段。'
BUSY_MESSAGE = '可排的教練在這個時段都已有其他課程、保留或休假，沒有教練可接這一堂。請調整教練或時段。'
TIMEOUT_MESSAGE = '試排逾時（不是沒有教練），這一堂還沒有排。請先建單待人工排課，或稍後重新核對。'
CONTINUITY_MESSAGE = '同一張單最多只能換一次教練、同一天須同一位教練，這一堂在此限制下沒有教練可接。請調整教練或時段。'


def occupied_message(rows):
    labels = '、'.join(f'第 {row} 列' for row in sorted(rows))
    return (f'可排的教練在這個時段被同批待確認的{labels}暫時占用（那些單還沒建立）。'
            '請先確認或排除那些單後重新核對，或先建單待人工排課。')


def assign_automatic(tenant, candidate, automatic, planned, holders):
    """試排一張單的不指定課。

    只把真的排不進的那一堂標成需人工（沒有教練、被同批待確認單占用、逾時、同單換教練限制），
    其他堂照常排；整張單不會因為一堂失敗而全部失敗。

    併組（小陌 2026-12-13）：``lesson_units`` 可併成一筆預約的堂次（同雪場、課程類型、人數、程度…，不論是否連續天）
    先當成「一組」，只提供給各堂都有資格且時段都空的教練，整組丟 ``_solve``；無解時從最後一組開始逐組退回逐堂，
    最後才走下面逐堂標記的流程。併組後的 part 與逐堂 part 一樣受規則 1A（換教練 ≤1、禁 A→B→A、同天同教練）約束，
    因為 ``_solve`` 的限制是以每一堂 booking 的 (日期, 時段, 教練) 檢查，與 part 大小無關。
    """
    days = {lesson.slot.date for lesson in automatic}
    check = _deadline_check(monotonic() + min(10, 2 * len(days)))
    flagged = {}
    candidates = []
    held = {}
    unreached = list(automatic)
    # 規則 1A：同一張單已固定（客人指定／人工排定）的堂次要算進換教練與同日同教練的限制。
    # 預覽用的暫時預約都沒有訂單編號，所以同一張單共用鍵 None。
    fixed_entries = [
        (lesson.slot.date, lesson.slot.start_time, lesson.slot.end_time, candidate.assignments[lesson.row_number].pk)
        for lesson in candidate.order.lessons if lesson.row_number in candidate.assignments
    ]
    fixed = {None: fixed_entries} if fixed_entries else None
    try:
        singles, choices_by_row = [], {}
        for lesson in automatic:
            booking = lesson_booking(tenant, candidate.order, lesson)
            row = booking.reservation
            choices = get_feasible_coaches(row.language, row.resort, row.course_type_id, row.max_ability_level,
                                          course_template=row.course_template, automatic_only=True, check=check)
            covered = coaches_covering_bookings([booking], [coach.pk for coach in choices], check=check)
            slot = (booking.date, booking.start_time, booking.end_time)
            free, held_by = [], set()
            for coach in choices:
                if coach.pk not in covered:
                    continue
                if is_conflict(*slot, planned[coach.pk]):
                    held_by.update(number for held, number in holders[coach.pk]
                                   if is_conflict(*slot, [held]) and number != candidate.first)
                else:
                    free.append(coach)
            unreached.remove(lesson)
            held[lesson.row_number] = held_by
            if free:
                candidates.append((lesson, CoursePart(row, [booking], free)))
            elif held_by:
                flagged[lesson.row_number] = ('no_available_coach', occupied_message(held_by))
            else:
                flagged[lesson.row_number] = ('no_available_coach', NO_COACH_MESSAGE)
    except (ReoptimizationTimedOut, RecursionError):
        pass
    for lesson in unreached:
        flagged[lesson.row_number] = ('schedule_timeout', TIMEOUT_MESSAGE)

    solved, solved_parts, solved_groups = {}, [], []
    try:
        # 先單獨看每一堂：可排的教練在那個時段都已有課或請假，就是真的沒有教練。
        solvable = []
        for lesson, part in candidates:
            if _solve([part], tenant.pk, check, fixed) is None:
                # 有同批待確認單暫時占用的教練時，要把占用原因講出來，不能只說一般忙碌。
                holders_here = held.get(lesson.row_number)
                flagged[lesson.row_number] = ('no_available_coach', occupied_message(holders_here) if holders_here else BUSY_MESSAGE)
            else:
                solvable.append((lesson, part))
        candidates = solvable
        parts = [part for _, part in candidates]
        groups = [[lesson] for lesson, _ in candidates]
        solved_parts, solved_groups = parts, groups
        solution = None
        # 併組：先把可併的堂次整組丟給同一位教練（規則 1A 照樣由 _solve 的 fixed／連續性限制把關）；
        # 無解時從最後一組開始逐組退回逐堂，最後（merged_count=0）才走原本逐堂流程。
        part_of = {lesson.row_number: part for lesson, part in candidates}
        units = []
        for unit in lesson_units([lesson for lesson, _ in candidates], {}):
            members = [part_of[lesson.row_number] for lesson in unit]
            shared = set.intersection(*(set(coach.pk for coach in part.coaches) for part in members))
            merged = None
            if len(unit) > 1 and shared:
                coaches = [coach for coach in members[0].coaches if coach.pk in shared]
                merged = CoursePart(members[0].reservation, [part.bookings[0] for part in members], coaches)
            units.append((unit, members, merged))
        for merged_count in range(sum(1 for *_, merged in units if merged), 0, -1):
            kept, trial_parts, trial_groups = 0, [], []
            for unit, members, merged in units:
                if merged and kept < merged_count:
                    kept += 1
                    trial_parts.append(merged)
                    trial_groups.append(list(unit))
                else:
                    for lesson, part in zip(unit, members):
                        trial_parts.append(part)
                        trial_groups.append([lesson])
            attempt = _solve(trial_parts, tenant.pk, check, fixed)
            if attempt is not None:
                solution, solved_parts, solved_groups = attempt, trial_parts, trial_groups
                break
        if solution is None:
            solution = _solve(parts, tenant.pk, check, fixed) if parts else {}
        if solution is None:
            # 一起排不進去（例如同單換教練限制）：照日期從早到晚逐堂加入，只標真正加不進去的那一堂。
            accepted, solution = [], {}
            for index in sorted(range(len(candidates)), key=lambda i: candidates[i][1].slots[0]):
                trial = accepted + [index]
                attempt = _solve([parts[i] for i in trial], tenant.pk, check, fixed)
                if attempt is None:
                    flagged[candidates[index][0].row_number] = ('no_available_coach', CONTINUITY_MESSAGE)
                else:
                    accepted, solution = trial, {trial[position]: coach for position, coach in attempt.items()}
        solved = solution
    except (ReoptimizationTimedOut, RecursionError):
        for lesson, _ in candidates:
            flagged.setdefault(lesson.row_number, ('schedule_timeout', TIMEOUT_MESSAGE))
        solved = {}
    for lesson in automatic:
        if lesson.row_number in flagged:
            code, message = flagged[lesson.row_number]
            candidate.add_issue(code, message, COACH, row=lesson.row_number)
    for index, coach in solved.items():
        part = solved_parts[index]
        members = [lesson for lesson in solved_groups[index] if lesson.row_number not in flagged]
        if not members:
            continue
        for lesson in members:
            candidate.assignments[lesson.row_number] = coach
        # 有錯誤（含這次標出的需人工堂次）或已額滿的單不會被批次建立，不可替它預占教練時段而擋住後面的正常單。
        if not candidate.full and not has_error(candidate.issues):
            planned[coach.pk].extend(part.slots)
            holders[coach.pk].extend((slot, candidate.first) for slot in part.slots)


def prepare_candidates(tenant, entries, *, lock=False):
    validator = Validator(tenant)
    candidates = []
    key_counts = Counter()
    for rows in entries:
        groups, issues = group_rows(rows)
        key = next(iter(groups), '')
        candidate = Candidate(key, rows, issues=issues)
        candidates.append(candidate)
        if len(groups) != 1 or issues:
            if not issues:
                candidate.add_issue('order_key_changed', '同一張單的所有列須使用相同匯入單號。', KEY)
            continue
        key_counts[key] += 1
        candidate.order, findings, candidate.totals = validator.validate(key, rows)
        candidate.issues.extend(findings)
    prepare_member_choices(tenant, candidates)
    for candidate in candidates:
        if candidate.order is None:
            continue
        check_source(validator, candidate, lock=lock)
        price_lessons(candidate)
        candidate.bank, findings = import_balance_setup(tenant, candidate.order, lock=lock)
        candidate.issues.extend(findings)
    for candidate in candidates:
        if key_counts[candidate.key] > 1:
            candidate.add_issue('source_order_conflict', '同一批次的不同待確認單使用相同匯入單號。', KEY)
    proposed_assignments(tenant, candidates)
    for candidate in candidates:
        if candidate.order is not None and not any(
            item['level'] == 'error' and item['code'] not in MANUAL_ASSIGNMENT_CODES for item in candidate.issues
        ):
            candidate.issues.extend(split_reason_issues(candidate.key, candidate.order.lessons, candidate.assignments))
    return candidates


def draft_rows(results, candidates):
    by_order = {candidate.first: candidate for candidate in candidates}
    return [
        {**finding, 'order_row_number': result['row_number']}
        for result in results if result['row_number'] in by_order
        for row in by_order[result['row_number']].rows
        for finding in ([item for item in result['issues'] if item['row_number'] == row.number] or [
            {**issue(row.number, by_order[result['row_number']].key, 'ok', 'ok', '欄位驗證通過'), 'group_key': result['group_key']},
        ])
    ]


def summarize(batch):
    statuses = Counter(row['status'] for row in batch.commit_results.values())
    pending = [result for result in batch.order_results if str(result['row_number']) not in batch.commit_results]
    ready = [result for result in pending if not result['review_required']]
    batch.summary.update(
        committable=len(ready), amount=sum(result['amount'] for result in ready),
        full_amount=sum(result.get('amount') or 0 for result in pending if result['status'] == 'full'),
        errors=sum(item['level'] == 'error' for result in pending for item in result['issues']),
        full=sum(result['status'] == 'full' for result in pending), closed=sum(
            any(item['code'] == 'closed' for item in result['issues']) for result in pending),
        warning_orders=sum(any(item['level'] == 'warning' for item in result['issues']) for result in pending),
        blocked_orders=sum(result['review_required'] for result in pending),
        skipped_full=sum(result['status'] == 'full' for result in pending),
        already_imported=sum(any(item['code'] == 'source_order_conflict' for item in result['issues']) for result in pending),
        pending=len(pending), created=statuses['created'], skipped=statuses['skipped'], failed=statuses['failed'],
    )


def encode_rows(entries):
    return batch_cipher().encrypt(json_bytes([
        [[row.number, row.values, row.invalid_cells] for row in rows] for rows in entries
    ]))


def preview_general(tenant, actor, filename, content):
    parsed = parse_file(filename, content, import_type=GENERAL)
    grouped, invalid = group_rows(parsed.rows)
    invalid_numbers = {item['row_number'] for item in invalid}
    entries = [*grouped.values(), *([row] for row in parsed.rows if row.number in invalid_numbers)]
    candidates = prepare_candidates(tenant, entries)
    results = sorted((row.result() for row in candidates), key=lambda result: (not result['review_required'], result['row_number']))
    batch = OrderImportBatch(
        client=tenant, uploaded_by=actor, filename=redact(filename)[:255],
        file_sha256=hashlib.sha256(content).hexdigest(),
        summary={'import_type': GENERAL, 'staging_version': STAGING_VERSION,
                 'orders': len(entries), 'lessons': len(parsed.rows), 'skipped_examples': parsed.skipped_examples},
        order_results=results, row_results=draft_rows(results, candidates), staged_input=encode_rows(entries) if entries else None,
    )
    summarize(batch)
    purge_expired_previews(tenant=tenant)
    batch.save()
    return batch


def decode_rows(batch):
    if not batch.staged_input or timezone.now() - batch.created_at >= PREVIEW_TTL:
        raise CommitError('待確認區已過期或沒有資料，請重新上傳。')
    try:
        raw = json.loads(batch_cipher().decrypt(bytes(batch.staged_input), ttl=int(PREVIEW_TTL.total_seconds())))
    except InvalidToken:
        raise CommitError('待確認區已過期或無法讀取，請重新上傳。') from None
    return [[InputRow(number, tuple(values), tuple(invalid)) for number, values, invalid in rows] for rows in raw]


def close_expired_batch(batch, now):
    for result in batch.order_results:
        number = str(result['row_number'])
        if number not in batch.commit_results:
            finding = issue(result['row_number'], result['group_key'], 'warning', 'expired', '待確認已逾 24 小時，自動結案。')
            batch.commit_results[number] = {**finding, 'status': 'skipped', 'issues': [finding]}
    batch.summary['expired'] = True
    summarize(batch)
    batch.status = 'partial' if batch.summary['skipped'] else 'committed'
    batch.committed_at = now
    batch.staged_input = None
    batch.save(update_fields=['commit_results', 'summary', 'status', 'committed_at', 'staged_input'])


def review_field_values(batch, *, order_row_number=None):
    if batch.status != 'previewed' or batch.summary.get('staging_version') != STAGING_VERSION:
        return {}
    try:
        entries = decode_rows(batch)
    except CommitError:
        return {}
    fields_by_order = {}
    for rows in entries:
        first = rows[0].number
        if order_row_number is not None and first != order_row_number:
            continue
        columns = HEADERS[1:] if order_row_number is not None else PREVIEW_FIELDS
        fields_by_order[first] = {
            row.number: {
                column: '' if value is None else str(value if isinstance(value, (str, int, float, bool)) else serialize(value))
                for column, value in zip(HEADERS, row.values) if column in columns
            }
            for row in rows
        }
    return fields_by_order


def audit_value(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value if re.fullmatch(r'[0-9]{1,10}(?:[-:./][0-9]{1,4}){0,2}', value) else None
    return value if isinstance(value, (int, float)) else serialize(value)


def edited_rows(rows, edits):
    existing = {row.number: row for row in rows}
    changes = defaultdict(dict)
    for edit in edits:
        number, column, value = edit.get('row_number'), edit.get('column'), edit.get('value')
        clear = edit.get('clear', False)
        if (type(number) is not int or number not in existing or column not in HEADERS
                or not isinstance(value, str) or len(value) > MAX_CELL or value.lstrip().startswith('=')
                or type(clear) is not bool or (blank(value) != clear)
                or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value)):
            raise CommitError('欄位修改無效，請輸入內容，或明確選擇清除欄位。')
        changes[number][HEADERS.index(column)] = None if clear else value
    result = []
    audit = []
    for row in rows:
        replacements = changes[row.number]
        for index, value in replacements.items():
            before = row.values[index]
            if before != value or index in row.invalid_cells:
                column = HEADERS[index]
                item = {'row_number': row.number, 'column': column, 'cleared': value is None}
                if column in AUDIT_VALUE_FIELDS:
                    item.update(before=audit_value(before), after=audit_value(value))
                audit.append(item)
        values = tuple(replacements.get(index, value) for index, value in enumerate(row.values))
        result.append(InputRow(row.number, values, tuple(index for index in row.invalid_cells if index not in replacements)))
    return result, audit


def issue_keys(findings):
    # Split explanations are informational and follow the current coach proposal; they never block a confirmation.
    return {(item['level'], item['code'], item['row_number'], item['message_zh'], tuple(item['columns']))
            for item in findings if item['code'] != 'split_reason'}


def review_result_token(result):
    content = [result.get('member_snapshot'), result['issues'], result.get('can_defer_assignment')]
    return salted_hmac('snowland.order_import.review', json_bytes(content), algorithm='sha256').hexdigest()


@transaction.atomic
def review_batch(tenant, actor, batch_id, *, operation, row_number=None, edits=(), allow_overbook=False, reason='',
                 member_choice=None, defer_assignment=False, expected_review=None):
    tenant = Client.objects.select_for_update().get(pk=tenant.pk)
    if not order_import_enabled(tenant):
        raise CommitError('此學校已停用訂單匯入')
    batch = lock_batch(tenant, batch_id, include_input=True)
    if batch.summary.get('staging_version') != STAGING_VERSION:
        raise CommitError('匯入規則已更新，請重新上傳。')
    if batch.status != 'previewed':
        return batch
    now = timezone.now()
    if now - batch.created_at >= PREVIEW_TTL:
        close_expired_batch(batch, now)
        return batch

    old = {result['row_number']: result for result in batch.order_results}
    pending = set(old) - {int(number) for number in batch.commit_results}
    if row_number is not None and row_number not in old:
        raise CommitError('找不到所選批次的這筆訂單。')
    if row_number is not None and row_number not in pending:
        return batch
    if expected_review is not None and expected_review != review_result_token(old[row_number]):
        return batch
    stamp = {'reviewed_by_id': actor.pk, 'reviewed_at': now.isoformat()}
    if operation == 'discard':
        for number in ({row_number} if row_number is not None else pending):
            batch.commit_results[str(number)] = {**old[number], 'status': 'skipped', 'discarded': True, **stamp}
        entries = decode_rows(batch) if row_number is not None and len(pending) > 1 else []
        entries = [rows for rows in entries if rows[0].number != row_number]
    else:
        entries = decode_rows(batch)
        if edits:
            for index, rows in enumerate(entries):
                if rows[0].number == row_number:
                    entries[index], audit = edited_rows(rows, edits)
                    if audit:
                        batch.summary.setdefault('edit_history', []).append({**stamp, 'changes': audit})
                    break
        # Serialize occupancy changes against the other tenant-locked booking
        # paths and lock coach rows before taking the validation snapshot.
        list(Coach.objects.select_for_update().filter(client=tenant).order_by('pk').values_list('pk', flat=True))
        candidates = prepare_candidates(tenant, entries, lock=True)
        results = []
        for candidate in candidates:
            result = candidate.result()
            previous = old[candidate.first]
            if previous['review_required']:
                result['review_required'] = True
            results.append(result)
            selected = (operation == 'confirm' and row_number == candidate.first) or (
                operation == 'bulk' and not result['review_required']
            )
            if not selected:
                continue
            if result.get('member_snapshot') != previous.get('member_snapshot'):
                candidate.add_issue(
                    'member_changed_during_review', '會員帳號比對結果已變更，請重新核對後確認。', EMAIL, warning=True,
                )
                results[-1] = candidate.result()
                continue
            if operation == 'confirm' and issue_keys(candidate.issues) - issue_keys(previous['issues']):
                candidate.add_issue(
                    'issues_changed_during_review', '重新核對時發現新問題，請查看更新後的內容再確認。', warning=True,
                )
                results[-1] = candidate.result()
                continue

            manual_reasons = candidate.manual_reasons if defer_assignment and result['can_defer_assignment'] else {}
            if ((has_error(candidate.issues) and not manual_reasons) or (candidate.full and not allow_overbook)
                    or (defer_assignment and not manual_reasons)):
                continue
            order = candidate.order
            if candidate.phone_review:
                user = candidate.phone_members.get(member_choice)
                if member_choice != 'new' and user is None:
                    continue
                if candidate.paid and candidate.paid.user_id != getattr(user, 'pk', None):
                    candidate.add_issue('replacement_account_required', '承接原收款時須選擇原訂單帳號。', EMAIL, warning=True)
                    results[-1] = {**candidate.result(), 'review_required': True}
                    continue
                if user:
                    member_code = ('existing_member' if ClientMemberProfile.objects.filter(client=tenant, user=user).exists()
                                   else 'new_membership')
                    order = replace(order, user=user, member_code=member_code)
            # 只有真的排不進的那幾堂（manual_reasons）標成需人工；同單其他堂照預覽的結果建立，
            # 沒有預排到的自動課會建成待排課，不會被連累。
            overbook_reason = redact(reason) if candidate.full else ''
            try:
                with transaction.atomic():
                    group, scheduling, split = create_order(
                        tenant, actor, batch, order, candidate.fingerprint, overbooked=candidate.full,
                        bank_snapshot=candidate.bank, assignments=candidate.assignments, inherited_payment=candidate.paid,
                        manual_reasons=manual_reasons, overbook_reason=overbook_reason,
                    )
            except (DatabaseError, ValueError):
                candidate.add_issue('write_failed', '這張訂單的資料未寫入，請重新核對後再試。')
                results[-1] = candidate.result()
                continue
            if candidate.full:
                batch.overbook_reason = overbook_reason
            candidate.order = order
            if split:
                candidate.add_issue('split_coaches', '同日或連續天已安排不同教練，請核對。', warning=True)
            batch.commit_results[str(candidate.first)] = {
                **candidate.result('created', order_id=group.pk, order_number=group.order_number,
                                   overbooked=candidate.full, scheduling=scheduling),
                **({'overbook_reason': overbook_reason} if overbook_reason else {}), **stamp,
            }
        updates = {row['row_number']: row for row in results}
        old.update(updates)
        batch.row_results = draft_rows(results, candidates)
        entries = [rows for rows in entries if str(rows[0].number) not in batch.commit_results]

    batch.order_results = sorted(old.values(), key=lambda result: (not result['review_required'], result['row_number']))
    summarize(batch)
    if not batch.summary['pending']:
        batch.status = 'partial' if batch.summary['skipped'] else 'committed'
        batch.committed_at = timezone.now()
    batch.staged_input = encode_rows(entries) if entries else None
    batch.save(update_fields=['order_results', 'row_results', 'commit_results', 'summary', 'status', 'committed_at', 'staged_input', 'overbook_reason'])
    return batch
