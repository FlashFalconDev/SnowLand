"""Preview, audit and commit already-paid orders using the public capacity rules."""

import base64
import datetime as dt
import hashlib
import json
import logging
from collections import Counter, defaultdict
from dataclasses import replace
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from Client.memberships import member_profile
from Client.models import Client
from Client.tenant_settings import order_import_enabled, order_refund_charge_enabled
from Coach.models import Coach
from Coursekit.models import CourseCategory
from booking.capacity import concurrent_requests, slot_unavailable_reasons
from booking.closures import active_booking_closures
from booking.currency import initialize_order_currency, settlement_summary
from booking.models import Booking, OrderAmendment, OrderImportBatch, Payment, Reservation, ReservationGroup
from booking.operations import record_order_revision, resolve_payment_account
from booking.participants import ensure_reservation_members
from booking.schedule_publication import initial_publication_deadline
from booking.scheduler import (
    _assignment_status_for_coach, assign_coachs, check_manual_assignment, consecutive_reservation_groups, manual_assignment_occupancy,
)

from .parser import ATTACH, GENERAL, HEADERS, PHOTO, PHOTO_HEADERS, InputRow, blank, parse_file
from .photography import (
    addon_recorded, attachment_committed_message, attachment_duplicate, attachment_preview_message, group_photo_rows,
    photo_identity, photo_mode, record_attachment, standalone_order, validate_attachment,
)
from .validation import (
    ABILITY, ADDON_MARKER, BANK_LAST_FIVE, CAMPUS, COACH, CUSTOMER_COACH, DAY, DISCOUNT_NOTE, EMAIL, END, EQUIPMENT,
    IMPORT_CURRENCY, KEY, LANGUAGE, MARKETING, METHOD, ORIGINAL_ORDERED, NAME, NAMES, NOTE, PEOPLE, PHONE, POSTED, RESORT, START, TEMPLATE,
    TAIPEI, Validator, group_rows, issue, order_key_display, redact,
)

logger = logging.getLogger(__name__)
SOURCE = '內部導入'
PREVIEW_TTL = dt.timedelta(hours=24)
PREVIEW_RULES_VERSION = 7
SPLIT_COACH_WARNING = '同日或連續天找不到同一位教練，已分給不同教練，請核對。'
MEMBER_MESSAGES = {
    'existing_member': '綁定既有會員',
    'new_membership': '將建立會員帳號的本校資料，沿用同信箱的登入帳號',
    'new_account': '將建立會員帳號',
}
COACH_MESSAGES = {
    'tenant_mismatch': '教練不屬於本校',
    'campus_mismatch': '教練未分配到此校區',
    'missing_resort': '教練未分配到此雪場',
    'missing_language': '教練未提供指定語言',
    'unavailable_status': '教練目前不可接課',
    'course_type': '教練沒有此課程資格',
    'ability_level': '教練沒有對應程度的資格',
    'template_roster': '教練不在此模板的可指派名單',
    'min_coach_level': '教練未達此模板的最低資格',
    'on_leave': '教練當日已請假',
    'schedule_conflict': '教練在此時段已有課程',
}


def serialize(value):
    if isinstance(value, dt.datetime):
        # 午夜維持舊的純日期格式（舊欄位與舊指紋不變）；有時間就保留，否則原始訂購日期的時間會被丟掉。
        if value.hour or value.minute or value.second:
            return value.strftime('%Y-%m-%d %H:%M:%S' if value.second else '%Y-%m-%d %H:%M')
        return value.date().isoformat()
    if isinstance(value, dt.time):
        return value.strftime('%H:%M')
    if isinstance(value, dt.date):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, default=serialize, sort_keys=True, separators=(',', ':')).encode()


def batch_cipher():
    secrets = [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]
    return MultiFernet([
        Fernet(base64.urlsafe_b64encode(
            salted_hmac('snowland.order_import.staged_input', 'v1', secret=secret, algorithm='sha256').digest()
        ))
        for secret in secrets
    ])


def order_fingerprint(order, *, include_addons=True):
    lessons = []
    for lesson in order.lessons:
        fields = [
            lesson.slot.template.pk, lesson.resort.pk, lesson.slot.date, lesson.slot.start_time, lesson.slot.end_time,
            lesson.people, lesson.abilities, lesson.learner_names, lesson.language, lesson.coach.pk if lesson.coach else None,
            lesson.fee,
        ]
        if lesson.designated:
            fields.append({'customer_designation': True})
        if lesson.discount or lesson.discount_note or lesson.equipment or lesson.note:
            fields.extend((lesson.discount, lesson.discount_note, lesson.equipment, lesson.note))
        # Equal-price rows retain their legacy hash. Include the explicit
        # price whenever it cannot be reconstructed from the receipt and discount.
        if lesson.original - lesson.discount != lesson.fee:
            fields.append({'original': lesson.original})
        split = {key: value for key, value in (('coach_fee', lesson.coach_fee), ('addon_fee', lesson.addon_fee))
                 if value is not None}
        if split:
            fields.append(split)
        lessons.append(json_bytes(fields).decode())
    lessons.sort()
    data = [order.contact, order.fields[CAMPUS].pk, order.fields[METHOD], order.fields[POSTED], order.fields[NOTE], lessons]
    # Keep identical legacy orders recognizable after adding optional fields.
    marketing = order.fields[MARKETING]
    if order.fields[BANK_LAST_FIVE] or marketing not in (None, SOURCE):
        data.extend((order.fields[BANK_LAST_FIVE], SOURCE if marketing is None else marketing))
    if order.fields[ORIGINAL_ORDERED]:
        data.append({'original_ordered_at': order.fields[ORIGINAL_ORDERED].isoformat()})
    if include_addons and order.addons:
        data.append(sorted(json_bytes([addon.label, addon.note, addon.resort_id]).decode() for addon in order.addons))
    return hashlib.sha256(json_bytes(data)).hexdigest()


def already_imported(validator, order, fingerprint):
    payments = Payment.objects.live().filter(
        reservation_group__client=validator.tenant, DataJSON__source_order_number=order.key,
    ).select_related('reservation_group').order_by('pk')
    matched = []
    conflict = False
    for payment in payments:
        # Keep the source key case-sensitive, including on case-insensitive MySQL.
        if payment.DataJSON.get('source_order_number') != order.key:
            continue
        previous_hash = payment.DataJSON.get('import_fingerprint')
        if previous_hash == fingerprint:
            matched.append((payment, 'already_imported'))
        elif (order.addons and previous_hash == order_fingerprint(order, include_addons=False)
              and all(addon_recorded(validator, payment, photo_identity(validator, addon.label)) for addon in order.addons)):
            matched.append((payment, 'photo_addon_already_recorded'))
        else:
            conflict = True
    if conflict or len(matched) > 1:
        return None, issue(order.first_row, order.key, 'error', 'source_order_conflict',
                           '此單號已存在，內容不同或無法核對。請核對原訂單及本檔單號。', KEY)
    if matched:
        payment, code = matched[0]
        return payment, issue(order.first_row, order.key, 'ok', code, '此單已匯入')
    if validator.photo and Payment.all_objects.filter(
        reservation_group__client=validator.tenant, reservation_group__is_deleted=True,
        DataJSON__source_order_number=order.key,
    ).exists():
        return None, issue(order.first_row, order.key, 'error', 'source_order_conflict',
                           '此單號的原收款需要先由財務核對。', KEY)
    return None, None


def import_balance_setup(tenant, order, *, lock=False):
    balance = order.balance_amount
    if not balance:
        return {}, []
    if not order_refund_charge_enabled(tenant):
        return {}, [issue(order.first_row, order.key, 'error', 'price_gap_workflow_disabled',
                          '此學校尚未啟用訂單補款與退款工作流，請啟用後再匯入有差額的訂單。')]
    if balance < 0:
        return {}, []

    group = ReservationGroup(client=tenant, campus=order.fields[CAMPUS])
    bank = resolve_payment_account(group, currency=IMPORT_CURRENCY, lock=lock,
                                   resort_ids={lesson.resort.pk for lesson in order.lessons})
    snapshot = {key: getattr(bank, key) for key in (
        'name', 'bank_name', 'bank_branch', 'account_number', 'account_holder', 'overseas_details',
    )} if bank else {}
    if not all(snapshot.get(key, '').strip() for key in ('bank_name', 'account_number', 'account_holder')):
        return {}, [issue(order.first_row, order.key, 'error', 'price_gap_bank_required',
                          '本單需補款。請先為此校區設定可用的台幣收款銀行、帳號及戶名，再重新預覽。', CAMPUS)]
    return snapshot, []


def resort_slot(lesson):
    """The lesson's slot tagged with its resort, so overlapping requests share one coach pool key."""
    return replace(lesson.slot, resort_id=lesson.resort.pk)


def placement_issues(tenant, order, *, prior_slots=None, prior_coaches=None, lock_coaches=False, check_coach=True):
    requested = Counter(resort_slot(lesson) for lesson in order.lessons)
    # Overlapping or cross-template lessons (this order plus preceding ones) need coaches at the same time.
    needed = concurrent_requests(requested + Counter(prior_slots or {}))
    dates = [slot.date for slot in requested]
    closures = active_booking_closures(tenant, min(dates), max(dates))
    assigned = [lesson for lesson in order.lessons if check_coach and lesson.coach]
    ids = {lesson.coach.pk for lesson in assigned}
    if lock_coaches and ids:
        list(Coach.objects.select_for_update().filter(client=tenant, pk__in=ids).order_by('pk').values_list('pk', flat=True))
    busy = manual_assignment_occupancy(ids, {lesson.slot.date for lesson in assigned}, hold_client_id=tenant.pk) if ids else {}
    for coach_id in ids:
        busy[coach_id].extend((0, slot) for slot in (prior_coaches or {}).get(coach_id, ()))

    group = ReservationGroup(client=tenant, campus=order.fields[CAMPUS])
    issues = []
    for lesson in order.lessons:
        slot = lesson.slot
        # The shared service counts reservations and staff-link holds.
        # Preview adds preceding orders to the requested count.
        for reason in slot_unavailable_reasons(
            resort_slot(lesson), requested=needed[resort_slot(lesson)],
            closures=closures, resort_id=lesson.resort.pk, include_support=True,
        ):
            message = (
                f'{reason.date} {reason.start_time}–{reason.end_time} 名額不足。此單預設跳過，請核對名額。'
                if reason.code == 'full' else reason.message_zh
            )
            issues.append(issue(lesson.row_number, order.key, 'warning', reason.code, message, TEMPLATE, DAY, START, END))
        if check_coach and lesson.coach:
            reservation = Reservation(
                group=group, resort=lesson.resort, course_template=slot.template, course_type=slot.template.course_type,
                max_ability_level=lesson.highest_level, language=lesson.language,
            )
            when = (slot.date, slot.start_time, slot.end_time)
            candidate, = check_manual_assignment(
                reservation, [Booking(course_template=slot.template)], [lesson.coach], busy, slots=[when],
            )
            if candidate.reason_codes:
                message = '、'.join(COACH_MESSAGES.get(code, '教練不符合指派條件') for code in candidate.reason_codes)
                issues.append(issue(lesson.row_number, order.key, 'error', 'coach_conflict',
                                    f'{message}。請更換教練，或留空讓行政補排後重傳。', COACH, DAY, START, END))
            else:
                busy[lesson.coach.pk].append((0, when))
    return issues


def has_error(issues):
    return any(item['level'] == 'error' for item in issues)


def order_result(row, key, status, issues, **details):
    summary = next((item for item in issues if item['level'] == 'error'), None)
    if summary is None:
        messages = {'ready': '訂單驗證通過', 'created': '匯入成功', 'skipped': '已跳過'}
        summary = issues[0] if issues else issue(row, key, 'ok', status, messages[status])
    return {
        **summary, 'row_number': row, 'group_key': order_key_display(key), 'status': status, 'issues': issues, **details,
    }


def mask_contact_key(result, rows, headers=HEADERS):
    """Mask the shown order key when it repeats the order's contact phone (see order_key_display)."""
    index = headers.index(PHONE)
    phones = [row.values[index] for row in rows if index < len(row.values) and not blank(row.values[index])]
    shown = order_key_display(result['group_key'], phones)
    if shown != result['group_key']:
        for item in [result, *result.get('issues', ()), *([result['member']] if result.get('member') else [])]:
            item['group_key'] = shown
    return result


def purge_expired_previews(*, tenant=None, now=None):
    from .staging import STAGING_VERSION, close_expired_batch

    now = now or timezone.now()
    expired = OrderImportBatch.objects.filter(
        status='previewed', created_at__lte=now - PREVIEW_TTL,
    )
    if tenant is not None:
        expired = expired.filter(client=tenant)
    general = expired.filter(summary__staging_version=STAGING_VERSION)
    for batch_id in general.values_list('pk', flat=True):
        with transaction.atomic():
            batch = general.select_for_update().defer('staged_input').filter(pk=batch_id).first()
            if batch:
                close_expired_batch(batch, now)
    expired.filter(staged_input__isnull=False).filter(
        Q(summary__staging_version__isnull=True) | ~Q(summary__staging_version=STAGING_VERSION),
    ).update(staged_input=None)


def preview_batch(tenant, actor, filename, content, *, import_type=GENERAL, campus_ids=None):
    parsed = parse_file(filename, content, import_type=import_type)
    photo = import_type == PHOTO
    groups, row_issues = (group_photo_rows if photo else group_rows)(parsed.rows)
    validator = Validator(tenant, photo=photo, campus_ids=campus_ids if photo else None)
    previous_slots = Counter()
    previous_coaches = defaultdict(list)
    results, staged = [], []
    for group_key, rows in groups.items():
        key = group_key[0] if photo else group_key
        first = rows[0].number
        raw_rows = [[row.number, row.values] for row in rows]
        status = 'error'
        order = None
        details = {'source_rows': len(rows)}
        if photo and photo_mode(rows[0]) == ATTACH:
            attachment, issues = validate_attachment(validator, key, rows[0])
            details.update(photo_mode='attach', amount=0, lessons=0)
            if attachment:
                details.update(attachment.details())
                duplicate = attachment_duplicate(validator, attachment, key)
                if duplicate:
                    issues.append(duplicate)
                    status = 'error' if has_error(issues) else 'skipped'
                else:
                    # The ready line names the chosen lesson, so it leads the order summary ahead of any warning.
                    issues.insert(0, issue(first, key, 'ok', 'photo_attach_ready', attachment_preview_message(attachment)))
                    staged.append([key, raw_rows, attachment.target])
                    status = 'ready'
        else:
            if photo:
                order, issues, totals = standalone_order(validator, key, rows)
                details.update(photo_mode='standalone')
            else:
                order, issues, totals = validator.validate(key, rows)
            details.update(**totals, lessons=len(order.lessons) if order else len(totals['lesson_amounts']))
        if order:
            if photo:
                details['expected_amount'] = order.expected_amount
            _, duplicate = already_imported(validator, order, order_fingerprint(order))
            if duplicate:
                issues.append(duplicate)
                status = 'error' if has_error(issues) else 'skipped'
            else:
                member = issue(first, key, 'ok', order.member_code, MEMBER_MESSAGES[order.member_code], EMAIL)
                details['member'] = member
                _, balance_issues = import_balance_setup(tenant, order)
                issues.extend(balance_issues)
                issues.extend(placement_issues(tenant, order, prior_slots=previous_slots, prior_coaches=previous_coaches))
                if not has_error(issues):
                    status = 'full' if any(item['code'] == 'full' for item in issues) else 'ready'
                    if photo:
                        issues.append(issue(first, key, 'ok', 'photo_standalone_ready',
                                            f'確認後將建立獨立攝影訂單。應收 {order.expected_amount:,} 元，'
                                            f'實收 {order.amount:,} 元，攝影人員待行政安排。'))
                    staged.append([key, raw_rows])
                if status == 'ready':
                    previous_slots.update(resort_slot(lesson) for lesson in order.lessons)
                    for lesson in order.lessons:
                        if lesson.coach:
                            slot = lesson.slot
                            previous_coaches[lesson.coach.pk].append((slot.date, slot.start_time, slot.end_time))

        result = mask_contact_key(order_result(first, key, status, issues, **details), rows,
                                  PHOTO_HEADERS if photo else HEADERS)
        results.append(result)
        issues_by_row = defaultdict(list)
        for item in issues:
            issues_by_row[item['row_number']].append(item)
        for row in rows:
            items = issues_by_row[row.number] or [
                {**issue(row.number, key, 'ok', 'ok', '欄位驗證通過'), 'group_key': result['group_key']},
            ]
            row_issues.extend({**item, 'order_row_number': first} for item in items)

    row_issues.sort(key=lambda item: item['row_number'])
    statuses = Counter(result['status'] for result in results)
    summary = {
        'rules_version': PREVIEW_RULES_VERSION,
        'import_type': import_type,
        'orders': len(groups),
        'lessons': len(parsed.rows),
        'amount': sum(result['amount'] for result in results if result['status'] == 'ready'),
        'full_amount': sum(result['amount'] for result in results if result['status'] == 'full'),
        'errors': sum(item['level'] == 'error' for item in row_issues),
        'full': sum(item['code'] == 'full' for item in row_issues),
        'closed': sum(item['code'] == 'closed' for item in row_issues),
        'skipped_examples': parsed.skipped_examples,
        'committable': statuses['ready'],
        'warning_orders': sum(any(item['level'] == 'warning' for item in result['issues']) for result in results),
        'blocked_orders': statuses['error'],
        'skipped_full': statuses['full'],
        'already_imported': statuses['skipped'],
    }
    digest = hashlib.sha256(content).hexdigest()
    # Only eligible input is kept for the second request. Audit JSON
    # contains row numbers, safe messages and masked keys, never cell values.
    encrypted = batch_cipher().encrypt(json_bytes(staged)) if staged else None
    purge_expired_previews(tenant=tenant)
    return OrderImportBatch.objects.create(
        client=tenant, uploaded_by=actor, filename=redact(filename)[:255], file_sha256=digest,
        summary=summary, row_results=row_issues, order_results=results, staged_input=encrypted,
    )


def member_for_order(tenant, order):
    user = order.user
    if user is None:
        # The legacy import provisions an unusable password. Use a stable
        # username per email so simultaneous imports at different schools
        # converge on one platform login.
        address = order.fields[EMAIL]
        username = 'snowland_import_' + hashlib.sha256(address.encode()).hexdigest()
        user, _ = User.objects.get_or_create(username=username, defaults={
            'email': address, 'first_name': order.fields[NAME], 'password': make_password(None),
        })
        if user.email.casefold() != address:
            raise ValueError('會員帳號衝突，請先核對信箱')
    if not User.objects.select_for_update().filter(
        pk=user.pk, is_active=True,
    ).exists():
        raise ValueError('會員帳號衝突或已停用')
    member_profile(user, tenant)
    return user


def _schedule_reservations(batch, group, reservations):
    """排一批預約；失敗時整批回復並回傳中文原因，成功回傳 None。"""
    try:
        with transaction.atomic():
            success, report = assign_coachs(reservations_to_assign=reservations, new_order=True)
            if not success:
                transaction.set_rollback(True)
                return redact(report.get('conflict_details', {}).get('reason') or report['error'])
    except Exception as exc:
        logger.warning('Could not schedule imported order %s in batch %s (%s)', group.pk, batch.pk, type(exc).__name__)
        return '排課服務發生錯誤，請在後台重試或由行政安排。'
    return None


def _fresh_rows(group, reservations):
    fresh = {row.pk: row for row in group.reservations.live().filter(pk__in=[row.pk for row in reservations])}
    return [fresh[row.pk] for row in reservations]


def _same_day_units(group, reservations):
    """把有共同上課日的預約合成一個單位（日期早的在前）；沒有共同日的各自一個單位。"""
    days = defaultdict(set)
    for reservation_id, day in Booking.objects.live().filter(
        reservation_id__in=[row.pk for row in reservations],
    ).values_list('reservation_id', 'date'):
        days[reservation_id].add(day)
    units = []
    for reservation in sorted(reservations, key=lambda row: (min(days[row.pk], default=None) is None,
                                                             min(days[row.pk], default=None), row.pk)):
        shared = [unit for unit in units if unit['days'] & days[reservation.pk]]
        merged = {'days': set(days[reservation.pk]), 'rows': [reservation]}
        for unit in shared:
            merged['days'] |= unit['days']
            merged['rows'] = unit['rows'] + merged['rows']
            units.remove(unit)
        units.append(merged)
    return [unit['rows'] for unit in units]


def schedule_imported_lessons(batch, group, lessons):
    candidates = [reservation for _, reservation, _ in lessons if reservation.status == 'created']
    same_coach_groups = consecutive_reservation_groups(candidates)
    failures = {}
    if candidates:
        reason = _schedule_reservations(batch, group, candidates)
        if reason and len(candidates) > 1:
            # 一組排不進去不可拖垮整張單：整批已回復，改成逐組各排一次，只有真的排不進的那一組標成需人工。
            # 規則 1A 同一天（含上午、下午）必須同一位教練，所以先以「同一天」為單位排，
            # 同一天的整組排不進去才退回逐組。
            for unit in _same_day_units(group, candidates):
                unit_reason = _schedule_reservations(batch, group, _fresh_rows(group, unit))
                if not unit_reason:
                    continue
                if len(unit) == 1:
                    failures[unit[0].pk] = unit_reason
                    continue
                for reservation in unit:
                    one_reason = _schedule_reservations(batch, group, _fresh_rows(group, [reservation]))
                    if one_reason:
                        failures[reservation.pk] = one_reason
        elif reason:
            failures[candidates[0].pk] = reason
        if failures:
            group.reservations.live().filter(pk__in=failures).update(status='auto_assignment_failed')

    assignments = {pk: (status, coach_id) for pk, status, coach_id in
                   group.reservations.live().values_list('pk', 'status', 'preferred_coach_id')}
    split_coaches = any(len({assignments[pk][1] for pk in ids} - {None}) > 1 for ids in same_coach_groups)
    results = []
    for row, reservation, reason in lessons:
        status, _ = assignments[reservation.pk]
        if status == 'pending_coach_confirmation':
            outcome = 'pending_confirmation'
        elif status in ('manually_assigned', 'auto_assigned'):
            outcome = 'assigned'
        else:
            outcome = 'manual'
            if not reason:
                reason = failures.get(reservation.pk) or '這一組沒有排到教練，請在後台重試或由行政安排。'
        item = {'row_number': row, 'status': outcome}
        if reason:
            item['reason'] = reason
        results.append(item)
    return sorted(results, key=lambda row: row['row_number']), split_coaches


def unit_identity(lesson, assignments):
    template = lesson.slot.template
    coach = assignments.get(lesson.row_number)
    return (
        lesson.resort.pk, template.course_type_id, lesson.people, tuple(sorted(lesson.abilities.items())),
        lesson.learner_names, lesson.language, coach.pk if coach else None,
        lesson.designated, getattr(lesson.coach, 'pk', None),
        lesson.equipment, lesson.discount_note,
    )


# Labels for each unit_identity() position. Learner names are only reported as different.
SPLIT_REASONS = (
    ('雪場不同', RESORT), ('課程類型不同', TEMPLATE), ('人數不同', PEOPLE), ('學員程度不同', ABILITY), ('學員姓名不同', NAMES),
    ('語言不同', LANGUAGE), ('教練不同', COACH), ('客人指定狀態不同', CUSTOMER_COACH), ('指定教練欄不同', COACH),
    ('協助狀況不同', EQUIPMENT), ('扣內容不同', DISCOUNT_NOTE),
)
SPLIT_COACH_INDEX = 6


def lesson_units(lessons, assignments):
    if assignments is None:
        return [[lesson] for lesson in lessons]
    grouped = defaultdict(list)
    for lesson in lessons:
        identity = unit_identity(lesson, assignments)
        units = grouped[identity]
        unit = next((unit for unit in units if all(other.slot.date != lesson.slot.date for other in unit)), None)
        if unit is None:
            units.append([lesson])
        else:
            unit.append(lesson)
    return sorted((unit for units in grouped.values() for unit in units), key=lambda unit: unit[0].row_number)


def row_span(rows):
    numbers = sorted(rows)
    if numbers == list(range(numbers[0], numbers[-1] + 1)) and len(numbers) > 1:
        return f'第 {numbers[0]}–{numbers[-1]} 列'
    return f'第 {"、".join(map(str, numbers))} 列'


def coach_label(coach):
    if coach is None:
        return '待人工安排'
    return getattr(coach, 'name', '') or f'教練 #{coach.pk}'


def split_reason_issues(key, lessons, assignments):
    """Explain why dated lessons of one order were not combined; read-only, never changes the grouping.

    Compares neighbouring dates that ended up in different units of lesson_units() and names the
    identity parts that differ. Returns warnings only, so ok/review status and confirmation are unchanged.
    """
    if assignments is None:
        return []
    units = lesson_units(lessons, assignments)
    if len(units) < 2 or len({lesson.slot.date for lesson in lessons}) < 2:
        return []
    unit_of = {lesson.row_number: index for index, unit in enumerate(units) for lesson in unit}
    ordered = sorted(lessons, key=lambda lesson: (lesson.slot.date, lesson.slot.start_time, lesson.row_number))
    issues, seen = [], set()
    for left, right in zip(ordered, ordered[1:]):
        pair = (unit_of[left.row_number], unit_of[right.row_number])
        if left.slot.date == right.slot.date or pair[0] == pair[1] or tuple(sorted(pair)) in seen:
            continue
        seen.add(tuple(sorted(pair)))
        left_rows = row_span(lesson.row_number for lesson in units[pair[0]])
        right_rows = row_span(lesson.row_number for lesson in units[pair[1]])
        differences = [
            index for index, (a, b) in enumerate(zip(unit_identity(left, assignments), unit_identity(right, assignments)))
            if a != b
        ]
        if not differences:
            continue
        reasons, columns = [], []
        for index in differences:
            label, column = SPLIT_REASONS[index]
            if index == SPLIT_COACH_INDEX:
                names = [coach_label(assignments.get(lesson.row_number)) for lesson in (left, right)]
                label += f'（{left_rows}：{names[0]}；{right_rows}：{names[1]}）'
            reasons.append(label)
            columns.append(column)
        issues.append(issue(
            right.row_number, key, 'warning', 'split_reason',
            f'{left_rows}與{right_rows}未合併為同一組：{"、".join(reasons)}。', *dict.fromkeys(columns),
        ))
    return issues


def create_order(tenant, actor, batch, order, fingerprint, *, overbooked, bank_snapshot,
                 assignments=None, inherited_payment=None, manual_reasons=None, overbook_reason=None):
    from booking.api_views import representative_course_template

    contact = order.contact
    balance = order.balance_amount
    user = member_for_order(tenant, order)
    marketing = order.fields[MARKETING]
    group = ReservationGroup.objects.create(
        client=tenant, campus=order.fields[CAMPUS], user=user, name=contact['name'],
        booking_contact=contact, marketing_source=SOURCE if marketing is None else marketing, is_test=False,
        original_ordered_at=order.fields[ORIGINAL_ORDERED],
    )
    lesson_notes = {}
    lesson_receipts = {}
    schedule_lessons = []
    manual_assignments = {}
    manual_reasons = manual_reasons or {}
    now = timezone.localtime(timezone=TAIPEI)
    addon_notes = [
        f'第 {addon.row_number} 列隨單加購，待後台補記（{addon.label}）'
        + (f'。{addon.note}' if addon.note and addon.note != ADDON_MARKER else '')
        for addon in order.addons
    ]
    for index, unit in enumerate(lesson_units(order.lessons, assignments)):
        lesson = unit[0]
        # One unit may mix templates (e.g. full-day and half-day on different days). Like online
        # booking, the reservation carries the representative template while every lesson keeps its own.
        template = representative_course_template([row.slot.template for row in unit])
        coach = lesson.coach if assignments is None else assignments.get(lesson.row_number)
        status = 'manual_assignment_needed'
        manual_reason = None
        if lesson.row_number in manual_reasons:
            manual_reason = manual_reasons[lesson.row_number]
        elif template.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO:
            manual_reason = '攝影人員待行政安排。'
        elif coach:
            status = _assignment_status_for_coach(coach, 'manually_assigned' if lesson.coach else 'created')
        elif (lesson.slot.date, lesson.slot.start_time) <= (now.date(), now.time()):
            manual_reason = '上課時間已到，請由行政核對。'
        elif not lesson.resort.auto_scheduling_enabled:
            manual_reason = '此雪場未開啟自動排課，請由行政安排。'
        else:
            status = 'created'
        reservation = Reservation.objects.create(
            group=group, resort=lesson.resort, course_template=template, course_type=template.course_type,
            number_of_people=lesson.people, ability_level_counts=lesson.abilities, max_ability_level=lesson.highest_level,
            course_fee=sum(row.course_fee for row in unit), coach_fee=sum(row.coach_fee or 0 for row in unit),
            addon_fee=sum(row.addon_fee or 0 for row in unit) if any(row.addon_fee is not None for row in unit) else None,
            equipment_rental_fee=sum(row.equipment_fee for row in unit),
            discount_amount=sum(row.discount for row in unit), discount_name=lesson.discount_note,
            equipment=lesson.equipment, need_equipment=lesson.equipment in ('rentWithoutyourself', 'assistDuringCourse', 'purchaseAssistanceTime'),
            language=lesson.language, preferred_coach=coach,
            is_preferred_coach=lesson.designated, status=status,
        )
        bookings = []
        for row in unit:
            row_template = row.slot.template
            booking = Booking.objects.create(
                reservation=reservation, course_template=row_template, course_type=row_template.course_type.name,
                course_name=row_template.name, date=row.slot.date, start_time=row.slot.start_time, end_time=row.slot.end_time,
                is_scheduled=bool(coach), fee_snapshot={
                    'course': row.course_fee, 'coach': row.coach_fee or 0,
                    'coach_fee_known': row.coach_fee is not None, 'addon': row.addon_fee,
                    **({'equipment': row.equipment_fee} if row.equipment_fee else {}),
                },
            )
            bookings.append(booking)
            schedule_lessons.append((row.row_number, reservation, manual_reasons.get(row.row_number, manual_reason)))
            if row.row_number in manual_reasons:
                manual_assignments[str(booking.pk)] = {
                    'reason': manual_reasons[row.row_number],
                    'requested_coach_id': row.coach.pk if row.coach else None,
                    'designated': row.designated,
                }
            notes = [row.note] if row.note else []
            if index == 0 and row == lesson:
                notes.extend(addon_notes)
            if notes:
                lesson_notes[str(booking.pk)] = '\n'.join(notes)
        if status == 'auto_assigned':
            deadline = initial_publication_deadline(reservation, bookings, coach, now, status=status)
            if deadline:
                reservation.assignment_unpublished_until = deadline
                reservation.save(update_fields=['assignment_unpublished_until'])
        lesson_receipts[str(reservation.pk)] = sum(row.fee for row in unit)
        members = ensure_reservation_members(reservation)
        for member, name in zip(members, lesson.learner_names):
            member.insurance_data = {'full_name': name}
            member.save(update_fields=['insurance_data'])

    initialize_order_currency(group, IMPORT_CURRENCY)
    metadata = {'import_batch_id': batch.pk}
    if manual_assignments:
        metadata['import_manual_assignments'] = manual_assignments
    reason = SOURCE
    if order.fields[NOTE]:
        reason += '：' + order.fields[NOTE]
    if addon_notes:
        reason += '\n' + '\n'.join(addon_notes)
    if overbooked:
        metadata['overbooked_import'] = True
        reason += f'（超賣匯入：{overbook_reason if overbook_reason is not None else batch.overbook_reason}）'
    receipt = {}
    if balance:
        receipt['settlement'] = {
            **settlement_summary(group, base_amount=order.amount),
            'confirmed_at': timezone.now().isoformat(),
            'confirmed_by_id': actor.pk,
        }
    payment_data = {
        'amount': order.amount, 'contact': contact, 'source_order_number': order.key,
        'import_source': SOURCE, 'import_fingerprint': fingerprint, **metadata, **receipt,
        **({'import_lesson_notes': lesson_notes} if lesson_notes else {}),
    }
    if inherited_payment is None:
        Payment.objects.create(
            reservation_group=group, user=user, status='paid', expires_at=None, payment_method=order.fields[METHOD],
            bank_posted_date=order.fields[POSTED], bank_account=order.fields[BANK_LAST_FIVE], DataJSON=payment_data,
        )
    else:
        previous = inherited_payment.reservation_group_id
        history = inherited_payment.DataJSON
        predecessors = sorted({previous, *history.get('import_predecessor_ids', [])})
        metadata.update(import_predecessor_ids=predecessors, import_source_order_number=order.key,
                        import_payment_id=inherited_payment.pk)
        original = history.get('import_original_receipt', {
            'group_id': previous, 'batch_id': history.get('import_batch_id'),
            'fingerprint': history.get('import_fingerprint'),
        })
        # Reuse the original receipt, including its original dates and amount. A
        # queryset update avoids posting, notification, and payment-save hooks.
        Payment.all_objects.filter(pk=inherited_payment.pk).update(
            reservation_group=group, is_deleted=False, deleted_at=None, deleted_by=None, DataJSON={
                **history, 'import_batch_id': batch.pk, 'import_fingerprint': fingerprint,
                'import_predecessor_ids': predecessors, 'import_original_receipt': original,
                'import_lesson_notes': lesson_notes,
            },
        )
    scheduling, split_coaches = schedule_imported_lessons(batch, group, schedule_lessons)
    if assignments is not None:
        # Lessons that share every unit_identity() field except the coach (any gap between days, or the same day)
        # but were given different coaches.
        by_identity = defaultdict(set)
        for lesson in order.lessons:
            coach = assignments.get(lesson.row_number)
            if not lesson.coach and coach:
                by_identity[unit_identity(lesson, {})].add(coach.pk)
        split_coaches = any(len(coaches) > 1 for coaches in by_identity.values())
    if split_coaches:
        reason += '\n' + SPLIT_COACH_WARNING
    revision = record_order_revision(
        group, user=actor, change_type='create', reason=reason, import_metadata=metadata,
        previous_total=order.amount if balance else None,
    )
    if balance:
        OrderAmendment.objects.create(
            group=group, revision=revision, created_by=actor, request_key=uuid4(),
            request_fingerprint=fingerprint, reason='匯入差額',
            previous_total=order.amount, new_total=order.expected_amount,
            difference_amount=balance, balance_amount=balance,
            status='topup_due' if balance > 0 else 'refund_account_due',
            bank_snapshot=bank_snapshot, before_snapshot={'lesson_receipts': lesson_receipts},
        )
    return group, scheduling, split_coaches


class CommitError(ValueError):
    pass


def lock_batch(tenant, batch_id, *, include_input=False):
    batches = OrderImportBatch.objects.select_for_update().filter(pk=batch_id, client=tenant)
    if not include_input:
        batches = batches.defer('staged_input', 'row_results', 'order_results')
    return batches.get()


@transaction.atomic
def prepare_commit(tenant, batch_id, allow_overbook, reason):
    batch = lock_batch(tenant, batch_id, include_input=True)
    if batch.status != 'previewed':
        return batch, []
    if batch.summary.get('rules_version') != PREVIEW_RULES_VERSION:
        raise CommitError('匯入規則已更新。請重新上傳檔案並核對新預覽。')
    if not (batch.summary['committable'] or batch.summary['skipped_full']):
        return batch, []
    if not batch.staged_input or timezone.now() - batch.created_at >= PREVIEW_TTL:
        raise CommitError('沒有可匯入的訂單，或預覽已過期。請重新上傳')
    try:
        staged = json.loads(batch_cipher().decrypt(bytes(batch.staged_input), ttl=int(PREVIEW_TTL.total_seconds())))
    except InvalidToken:
        raise CommitError('預覽已過期或無法讀取，請重新上傳') from None
    if batch.commit_started:
        if batch.allow_overbook != allow_overbook or batch.overbook_reason != reason:
            raise CommitError('此批次已開始匯入，重試時請沿用原本的超賣設定與原因')
    else:
        batch.commit_started = True
        batch.allow_overbook = allow_overbook
        batch.overbook_reason = reason
        batch.save(update_fields=['commit_started', 'allow_overbook', 'overbook_reason'])
    return batch, staged


def commit_one(tenant, actor, batch, key, rows, *, campus_ids=None, expected_target=None):
    first = rows[0].number
    if not order_import_enabled(tenant):
        return order_result(first, key, 'failed', [
            issue(first, key, 'error', 'import_disabled', '此學校已停用訂單匯入'),
        ])
    photo = batch.summary.get('import_type') == PHOTO
    validator = Validator(tenant, photo=photo, campus_ids=campus_ids if photo else None)
    if photo and photo_mode(rows[0]) == ATTACH:
        attachment, issues = validate_attachment(validator, key, rows[0], lock=True)
        if attachment is None:
            return order_result(first, key, 'failed', issues, photo_mode='attach')
        details = attachment.details()
        if attachment.target != expected_target:
            return order_result(first, key, 'failed', [
                issue(first, key, 'error', 'photo_attach_target_changed', '主課或付款紀錄已變更。請重新上傳並核對掛回堂次。'),
            ], **details)
        duplicate = attachment_duplicate(validator, attachment, key)
        if duplicate:
            return order_result(first, key, 'failed' if has_error([duplicate]) else 'skipped', [duplicate], **details)
        record_attachment(attachment, actor, batch)
        return order_result(first, key, 'created', [
            issue(first, key, 'ok', 'photo_attached', attachment_committed_message(attachment)),
        ], **details)

    order, issues, _ = standalone_order(validator, key, rows) if photo else validator.validate(key, rows)
    if order is None:
        return order_result(first, key, 'failed', issues)
    details = {'photo_mode': 'standalone', 'expected_amount': order.expected_amount, 'amount': order.amount} if photo else {}
    fingerprint = order_fingerprint(order)
    payment, duplicate = already_imported(validator, order, fingerprint)
    if duplicate:
        if payment and payment.DataJSON.get('import_batch_id') == batch.pk:
            group = payment.reservation_group
            return order_result(first, key, 'created', [duplicate], order_id=group.pk, order_number=group.order_number, **details)
        return order_result(first, key, 'failed' if has_error([duplicate]) else 'skipped', [duplicate], **details)
    bank_snapshot, balance_issues = import_balance_setup(tenant, order, lock=True)
    if balance_issues:
        return order_result(first, key, 'failed', [*issues, *balance_issues])
    issues.extend(placement_issues(tenant, order, lock_coaches=True))
    overbooked = any(item['code'] == 'full' for item in issues)
    if has_error(issues):
        return order_result(first, key, 'failed', issues)
    if overbooked and not batch.allow_overbook:
        return order_result(first, key, 'skipped', issues)
    group, scheduling, split_coaches = create_order(
        tenant, actor, batch, order, fingerprint, overbooked=overbooked, bank_snapshot=bank_snapshot,
    )
    if split_coaches:
        issues.append(issue(first, key, 'warning', 'split_coaches', SPLIT_COACH_WARNING))
    if photo:
        issues.append(issue(first, key, 'ok', 'photo_standalone_created',
                            f'已建立獨立攝影訂單。應收 {order.expected_amount:,} 元，實收 {order.amount:,} 元。'))
    return order_result(first, key, 'created', issues, order_id=group.pk, order_number=group.order_number,
                        overbooked=overbooked, scheduling=scheduling, **details)


def commit_batch(tenant, actor, batch_id, allow_overbook, reason, *, campus_ids=None):
    batch, staged = prepare_commit(tenant, batch_id, allow_overbook, redact(reason))
    if batch.status != 'previewed':
        return batch
    for key, raw_rows, *target in staged:
        rows = [InputRow(number, tuple(values)) for number, values in raw_rows]
        index = str(rows[0].number)
        with transaction.atomic():
            tenant = Client.objects.select_for_update().get(pk=tenant.pk)
            batch = lock_batch(tenant, batch_id)
            if batch.status != 'previewed' or index in batch.commit_results:
                continue
            try:
                with transaction.atomic():
                    result = commit_one(tenant, actor, batch, key, rows, campus_ids=campus_ids,
                                        expected_target=target[0] if target else None)
            except (DatabaseError, ValueError) as exc:
                logger.warning('Could not write order import batch %s row %s (%s)', batch.pk, index, type(exc).__name__)
                result = order_result(rows[0].number, key, 'failed', [
                    issue(rows[0].number, key, 'error', 'write_failed', '此單無法建立，請重新預覽並核對資料'),
                ])
            batch.commit_results[index] = mask_contact_key(
                result, rows, PHOTO_HEADERS if batch.summary.get('import_type') == PHOTO else HEADERS,
            )
            batch.save(update_fields=['commit_results'])

    with transaction.atomic():
        batch = lock_batch(tenant, batch_id, include_input=True)
        if batch.status != 'previewed':
            return batch
        for item in batch.order_results:
            batch.commit_results.setdefault(str(item['row_number']), {
                **item, 'status': 'skipped' if item['status'] == 'skipped' else 'failed',
            })
        counts = Counter(item['status'] for item in batch.commit_results.values())
        ungrouped = sum(item['level'] == 'error' and 'order_row_number' not in item for item in batch.row_results)
        if counts['created']:
            batch.status = 'partial' if counts['failed'] or counts['skipped'] or ungrouped else 'committed'
        else:
            batch.status = 'failed' if counts['failed'] or ungrouped else 'committed'
        batch.summary = {**batch.summary, 'created': counts['created'], 'skipped': counts['skipped'], 'failed': counts['failed']}
        batch.committed_at = timezone.now()
        batch.staged_input = None
        batch.save(update_fields=['status', 'summary', 'committed_at', 'staged_input', 'commit_results'])
    return batch
