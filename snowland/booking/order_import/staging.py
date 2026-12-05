"""Tenant-scoped review queue for general order imports."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from time import monotonic

from cryptography.fernet import InvalidToken
from django.db import DatabaseError, transaction
from django.utils import timezone

from Client.models import Client
from Client.tenant_settings import order_import_enabled
from Coach.models import Coach
from booking.models import Booking, OrderAmendment, OrderImportBatch, Payment, Reservation, ReservationGroup
from booking.order_scheduler import CoursePart, ReoptimizationTimedOut, _deadline_check, _solve
from booking.scheduler import check_manual_assignment, coaches_covering_bookings, get_feasible_coaches, manual_assignment_occupancy

from .parser import GENERAL, HEADERS, MAX_CELL, InputRow, parse_file
from .service import (
    COACH_MESSAGES, MEMBER_MESSAGES, PREVIEW_TTL, SOURCE, CommitError, already_imported, batch_cipher, create_order, has_error,
    import_balance_setup, json_bytes, lesson_units, lock_batch, order_fingerprint, order_result, placement_issues, purge_expired_previews,
)
from .validation import ADDON_FEE, CAMPUS, COACH, COACH_FEE, CUSTOMER_COACH, EMAIL, KEY, ORIGINAL, PHONE, TAIPEI, Validator, group_rows, issue, redact

STAGING_VERSION = 1
REVIEW_CODES = {'price_mismatch', 'lesson_price_gap', 'order_price_gap', 'equipment_pending',
                'replacement_receipt', 'closed', 'full', 'manual_schedule', 'use_first_contact', 'use_first_campus'}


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

    @property
    def first(self):
        return self.rows[0].number

    def add_issue(self, code, message, *columns, warning=False, row=None):
        self.issues.append(issue(row or self.first, self.key, 'warning' if warning else 'error', code, message, *columns))

    def result(self, status=None, **extra):
        if status is None:
            status = 'error' if has_error(self.issues) else 'full' if self.full else 'ready'
        return order_result(
            self.first, self.key, status, self.issues,
            source_rows=len(self.rows), source_row_numbers=[row.number for row in self.rows],
            lessons=len(self.order.lessons) if self.order else len(self.totals.get('lesson_amounts', [])),
            review_required=status in ('error', 'full') or any(item['code'] in REVIEW_CODES for item in self.issues),
            **({'member': issue(self.first, self.key, 'ok', self.order.member_code,
                               MEMBER_MESSAGES[self.order.member_code], EMAIL)} if self.order else {}),
            **self.totals, **extra,
        )

    @property
    def full(self):
        return any(item['code'] == 'full' for item in self.issues)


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
        if lesson.designated or coach_fee or equipment_fee:
            try:
                course_price = compute_course_price_authoritative(
                    template_id=template.pk, resort_name=lesson.resort.name, people_count=lesson.people,
                    course_date=lesson.slot.date, client=lesson.resort.client,
                )
            except PriceCalculationError:
                course_price = None
            if course_price is not None:
                system_total = course_price + coach_fee + equipment_fee + (addon_fee or 0)
                if system_total != lesson.original:
                    candidate.add_issue('price_mismatch',
                                        f'折扣前總額：系統 {system_total:,} 元，Excel {lesson.original:,} 元。',
                                        ORIGINAL, warning=True, row=lesson.row_number)
        priced.append(adjusted)
    amounts = {row['row_number']: row for row in candidate.totals.get('lesson_amounts', [])}
    for lesson in priced:
        amounts[lesson.row_number].update(course_fee=lesson.course_fee, coach_fee=lesson.coach_fee)
        if lesson.equipment_fee:
            amounts[lesson.row_number]['equipment_fee'] = lesson.equipment_fee
    candidate.order = replace(order, lessons=priced)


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
        reservation_group__client=validator.tenant, reservation_group__is_deleted=True,
        reservation_group__is_test=False, DataJSON__source_order_number=order.key,
    )
    if lock:
        receipts = receipts.select_for_update()
    receipts = [payment for payment in receipts.order_by('pk') if payment.DataJSON.get('source_order_number') == order.key]
    if not receipts:
        return
    original = receipts[0]
    same_receipt = (
        len(receipts) == 1 and original.is_deleted and original.status == 'paid'
        and original.DataJSON.get('import_source') in (SOURCE, '2627_訂單清單表_匯入系統')
        and original.DataJSON.get('amount') == order.amount and original.payment_method == order.fields['付款方式']
        and original.user_id == getattr(order.user, 'pk', None)
        and not original.DataJSON.get('settlement') and not order.balance_amount
        and not Payment.all_objects.filter(reservation_group_id=original.reservation_group_id).exclude(pk=original.pk).exists()
        and not OrderAmendment.all_objects.filter(group_id=original.reservation_group_id).exists()
    )
    if not same_receipt:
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
    for candidate, lesson in sorted(fixed, key=lambda item: (not item[1].designated, item[1].row_number)):
        booking = lesson_booking(tenant, candidate.order, lesson)
        slot = (booking.date, booking.start_time, booking.end_time)
        checked, = check_manual_assignment(booking.reservation, [booking], [lesson.coach], busy, slots=[slot])
        if checked.reason_codes:
            message = '、'.join(COACH_MESSAGES.get(code, '教練不符合指派條件') for code in checked.reason_codes)
            candidate.add_issue('coach_conflict', message, CUSTOMER_COACH if lesson.designated else COACH, row=lesson.row_number)
        else:
            busy[lesson.coach.pk].append((0, slot))
            candidate.assignments[lesson.row_number] = lesson.coach
    planned = defaultdict(list)
    for candidate, lesson in fixed:
        if not has_error(candidate.issues):
            slot = lesson.slot
            planned[lesson.coach.pk].append((slot.date, slot.start_time, slot.end_time))

    requested_slots = Counter()
    now = timezone.localtime(timezone=TAIPEI)
    prioritized = sorted(candidates, key=lambda row: (
        min((0 if lesson.designated else 1 if lesson.coach else 2 for lesson in row.order.lessons), default=2)
        if row.order else 3, row.first,
    ))
    for candidate in prioritized:
        if candidate.order is None or has_error(candidate.issues):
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
            assign_automatic(tenant, candidate, automatic, planned)
        if not has_error(candidate.issues) and not candidate.full:
            requested_slots.update(lesson.slot for lesson in order.lessons)


def assign_automatic(tenant, candidate, automatic, planned):
    from booking.scheduler import is_conflict

    days = {lesson.slot.date for lesson in automatic}
    check = _deadline_check(monotonic() + min(10, 2 * len(days)))
    parts = []
    try:
        for lesson in automatic:
            booking = lesson_booking(tenant, candidate.order, lesson)
            row = booking.reservation
            choices = get_feasible_coaches(row.language, row.resort, row.course_type_id, row.max_ability_level,
                                          course_template=row.course_template, automatic_only=True, check=check)
            covered = coaches_covering_bookings([booking], [coach.pk for coach in choices], check=check)
            choices = [coach for coach in choices if coach.pk in covered and not is_conflict(
                booking.date, booking.start_time, booking.end_time, planned[coach.pk],
            )]
            parts.append(CoursePart(row, [booking], choices))
        solution = _solve(parts, tenant.pk, days, check)
    except (ReoptimizationTimedOut, RecursionError):
        solution = None
    if solution is None:
        for lesson in automatic:
            candidate.add_issue('no_available_coach', '無可用教練可完成本單排課。請調整教練或時段。', COACH, row=lesson.row_number)
        return
    for index, coach in solution.items():
        candidate.assignments[automatic[index].row_number] = coach
        if not candidate.full:
            planned[coach.pk].extend(parts[index].slots)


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
    return candidates


def draft_rows(results, candidates):
    by_order = {candidate.first: candidate for candidate in candidates}
    return [
        {**finding, 'order_row_number': result['row_number']}
        for result in results if result['row_number'] in by_order
        for row in by_order[result['row_number']].rows
        for finding in ([item for item in result['issues'] if item['row_number'] == row.number] or [
            issue(row.number, by_order[result['row_number']].key, 'ok', 'ok', '欄位驗證通過'),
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


def edited_rows(rows, edits):
    existing = {row.number: row for row in rows}
    changes = defaultdict(dict)
    for edit in edits:
        number, column, value = edit.get('row_number'), edit.get('column'), edit.get('value')
        if (type(number) is not int or number not in existing or column not in HEADERS
                or not isinstance(value, str) or len(value) > MAX_CELL or value.lstrip().startswith('=')
                or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value)):
            raise CommitError('欄位修改無效，請輸入一般文字或數字。')
        changes[number][HEADERS.index(column)] = value
    result = []
    for row in rows:
        replacements = changes[row.number]
        values = tuple(replacements.get(index, value) for index, value in enumerate(row.values))
        result.append(InputRow(row.number, values, tuple(index for index in row.invalid_cells if index not in replacements)))
    return result


@transaction.atomic
def review_batch(tenant, actor, batch_id, *, operation, row_number=None, edits=(), allow_overbook=False, reason=''):
    tenant = Client.objects.select_for_update().get(pk=tenant.pk)
    if not order_import_enabled(tenant):
        raise CommitError('此學校已停用訂單匯入。')
    batch = lock_batch(tenant, batch_id, include_input=True)
    if batch.summary.get('staging_version') != STAGING_VERSION:
        raise CommitError('匯入規則已更新，請重新上傳。')
    if batch.status != 'previewed':
        return batch

    old = {result['row_number']: result for result in batch.order_results}
    pending = set(old) - {int(number) for number in batch.commit_results}
    if row_number is not None and row_number not in old:
        raise CommitError('找不到此批次的待確認單。')
    if row_number is not None and row_number not in pending:
        return batch
    stamp = {'reviewed_by_id': actor.pk, 'reviewed_at': timezone.now().isoformat()}
    if operation == 'discard':
        for number in ({row_number} if row_number is not None else pending):
            batch.commit_results[str(number)] = {**old[number], 'status': 'skipped', 'discarded': True, **stamp}
        entries = decode_rows(batch) if row_number is not None and len(pending) > 1 else []
        entries = [rows for rows in entries if rows[0].number != row_number]
    else:
        entries = decode_rows(batch)
        if edits:
            entries = [edited_rows(rows, edits) if rows[0].number == row_number else rows for rows in entries]
        # Serialize occupancy changes against the other tenant-locked booking
        # paths and lock coach rows before taking the validation snapshot.
        list(Coach.objects.select_for_update().filter(client=tenant).order_by('pk').values_list('pk', flat=True))
        candidates = prepare_candidates(tenant, entries, lock=True)
        results = []
        validator = Validator(tenant)
        for candidate in candidates:
            result = candidate.result()
            if old[candidate.first]['review_required']:
                result['review_required'] = True
            results.append(result)
            selected = (operation == 'confirm' and row_number == candidate.first) or (
                operation == 'bulk' and not result['review_required']
            )
            if not selected or has_error(candidate.issues) or (candidate.full and not allow_overbook):
                continue
            if operation == 'confirm':
                priced_codes = {'price_mismatch', 'lesson_price_gap', 'order_price_gap', 'replacement_receipt'}
                previous_prices = {(item['code'], item['row_number'], item['message_zh'])
                                   for item in old[candidate.first]['issues'] if item['code'] in priced_codes}
                current_prices = {(item['code'], item['row_number'], item['message_zh'])
                                  for item in candidate.issues if item['code'] in priced_codes}
                if current_prices - previous_prices:
                    candidate.add_issue('price_changed_during_review', '金額或收款來源有變動，請核對更新後的數字再確認。', warning=True)
                    results[-1] = {**candidate.result(), 'review_required': True}
                    continue
            batch.overbook_reason = redact(reason) if candidate.full else ''
            try:
                with transaction.atomic():
                    fields = candidate.order.fields
                    user, member_code = validator.pick_member(fields[EMAIL], fields[PHONE])
                    candidate.order = replace(candidate.order, user=user, member_code=member_code)
                    group, scheduling, split = create_order(
                        tenant, actor, batch, candidate.order, candidate.fingerprint, overbooked=candidate.full,
                        bank_snapshot=candidate.bank, assignments=candidate.assignments, inherited_payment=candidate.paid,
                    )
            except (DatabaseError, ValueError):
                candidate.add_issue('write_failed', '這張訂單的資料未寫入，請重新核對後再確認。')
                results[-1] = candidate.result()
                continue
            if split:
                candidate.add_issue('split_coaches', '同日或連續天已安排不同教練，請核對。', warning=True)
            batch.commit_results[str(candidate.first)] = {
                **candidate.result('created', order_id=group.pk, order_number=group.order_number,
                                   overbooked=candidate.full, scheduling=scheduling), **stamp,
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
