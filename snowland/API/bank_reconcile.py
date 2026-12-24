"""Read-only bank statement reconciliation preview.

The uploaded statement is parsed in memory and compared with transfer payments.
Nothing is written to the database and raw bank text is never logged; it only
appears in this response so staff can judge each suggestion.

Candidate window (per bank row dated D, tolerance N days, default 3):
- the system 入帳日 is within D±N, or
- the order was created between D-60 and D+N days, or
- the order has a lesson between D-N and D+180 days.
Imported orders are created after payment, so lesson dates keep them in range.
"""

import csv
import io
import re
import unicodedata
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError
from zlib import error as ZipError
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, Min, OuterRef, Q, Subquery, Sum
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView

from booking.capacity import group_capacity_conflicts
from booking.currency import order_settlement
from booking.models import Booking, NotificationDelivery, NotificationTemplate, OrderLoyalty, OrderRevision
from booking.models import Payment, Reservation, ReservationGroup
from booking.operations import record_order_revision
from booking.order_recovery import payment_data, pending_expiry_source
from Client.models import Client
from Client.tenant_settings import booking_capacity_recheck_enabled, manual_payment_posting_date_mode
from booking.order_import.parser import MAX_BYTES, MAX_EXPANDED_BYTES, FileError
from Control.tenant_memberships import staff_profile

from .admin_permissions import user_has_admin_permission
from .admin_views import IsTenantManager, ManualPaymentStatusChange

MAX_ROWS = 5000
HEADER_SCAN_ROWS = 30
CREATED_LOOKBACK_DAYS = 60
LESSON_LOOKAHEAD_DAYS = 180
MAX_TOLERANCE_DAYS = 31
MAX_MATCHES_PER_ROW = 10
CANDIDATE_STATUSES = ('unpaid', 'pending', 'paid', 'refunded')
HQ_ROLES = ('', 'hq_admin', 'assistant')

DATE_ALIASES = ('交易日期', '入帳日期', '帳務日期', '日期', '帳務日', '入帳日', '交易日')
AMOUNT_ALIASES = ('存入金額', '存入', '收入金額', '收入', '存款金額', '存款', '金額')
WITHDRAW_ALIASES = ('提款金額', '提出金額', '支出金額', '提款', '提出', '支出', '提領')
DIRECTION_ALIASES = ('借貸別', '借貸', '收支別', '收支', '存提別', '存提')
OUTGOING_WORDS = ('借', '支', '提', '出')
MEMO_ALIASES = ('摘要', '備註', '附言', '說明', '對方帳號', '轉出帳號', '帳號')
FEE_WORDS = ('手續費',)

TIER_LABELS = {
    'T1': '對上',
    'T2': '建議補／更正入帳日',
    'T3': '建議補／更正後五碼',
    'T4': '只是建議，需人工判斷',
}
FLAG_LABELS = {
    'multi_order': '這筆銀行入帳對到多張訂單',
    'multi_bank': '多筆銀行入帳對到同一張訂單（分期或訂金＋尾款？）',
    'amount_mismatch': '金額與應收不同（部分付款、合併付款或手續費？）',
    'paid_date_differs': '系統已付款但入帳日不同，不會覆蓋',
    'paid_account_differs': '已付款訂單的後五碼不同，請人工核對',
    'refunded': '此訂單已退款',
    'multi_tail': '銀行摘要有多組末五碼，請人工確認是哪一組',
}
MAX_ERROR_HEADERS = 50


def normalize_header(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def normalize_text(value):
    return unicodedata.normalize('NFKC', str(value)).strip() if value is not None else ''


@dataclass
class BankRow:
    row_number: int
    bank_date: date
    amount: int
    memo: str
    tails: list
    matches: list = field(default_factory=list)
    flags: set = field(default_factory=set)
    match_total: int = 0


@dataclass
class ParsedStatement:
    rows: list
    columns: dict
    headers: list
    skipped: dict


# ---------------------------------------------------------------- parsing

def read_table(filename, content):
    if len(content) > MAX_BYTES:
        raise FileError('file_too_large', '檔案不可超過 5 MB')
    lower = filename.lower()
    if lower.endswith('.xlsx'):
        return read_xlsx(content)
    if lower.endswith('.csv'):
        return read_csv(content)
    raise FileError('unsupported_file', '請上傳 .xlsx 或 .csv 檔案（舊版 .xls 請先另存成 .xlsx）')


def read_xlsx(content):
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 256 or sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES:
                raise FileError('expanded_file_too_large', 'Excel 解壓縮後過大，請另存精簡檔案再上傳')
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
        try:
            sheet = workbook.worksheets[0]
            sheet.reset_dimensions()
            rows = []
            for values in sheet.iter_rows(values_only=True):
                rows.append(list(values))
                if len(rows) > MAX_ROWS + HEADER_SCAN_ROWS + 1:
                    raise FileError('too_many_rows', f'銀行檔最多 {MAX_ROWS} 列資料，請分段匯出')
            return rows, workbook.epoch
        finally:
            workbook.close()
    except FileError:
        raise
    except (BadZipFile, InvalidFileException, ParseError, ZipError, TypeError, ValueError, KeyError,
            IndexError, OSError, OverflowError, RuntimeError):
        raise FileError('invalid_xlsx', '無法讀取 Excel，請另存成 .xlsx 後重試') from None


def read_csv(content):
    try:
        try:
            decoded = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            decoded = content.decode('cp950')
        rows = []
        for row in csv.reader(io.StringIO(decoded, newline=''), strict=True):
            rows.append(row)
            if len(rows) > MAX_ROWS + HEADER_SCAN_ROWS + 1:
                raise FileError('too_many_rows', f'銀行檔最多 {MAX_ROWS} 列資料，請分段匯出')
        return rows, None
    except (UnicodeDecodeError, csv.Error):
        raise FileError('invalid_csv', '無法讀取 CSV，請另存成 UTF-8 或 CP950 編碼的 CSV') from None


def _find_column(headers, aliases, *, exclude=(), avoid_words=()):
    for alias in aliases:
        for index, header in enumerate(headers):
            if header == alias and index not in exclude:
                return index
    for alias in aliases:
        for index, header in enumerate(headers):
            if (alias in header and index not in exclude
                    and not any(word in header for word in avoid_words)):
                return index
    return None


def _picked(headers, name):
    target = normalize_header(name)
    return headers.index(target) if target in headers else None


def _header_guess(rows):
    """Cells of the fullest row near the top, offered as column choices after a detection failure."""
    best = []
    for raw in rows[:HEADER_SCAN_ROWS]:
        names = [normalize_text(value)[:100] for value in raw if normalize_text(value)]
        if len(names) > len(best):
            best = names
    return list(dict.fromkeys(best))[:MAX_ERROR_HEADERS]


def _missing_column(rows, message, columns):
    error = FileError('missing_column', message, columns)
    error.headers = _header_guess(rows)
    return error


def detect_columns(rows, picks):
    """Return (header_index, normalized headers, column map)."""
    for header_index, raw in enumerate(rows[:HEADER_SCAN_ROWS]):
        headers = [normalize_header(value) for value in raw]
        if not any(headers):
            continue
        date_col = (_picked(headers, picks['date']) if picks.get('date')
                    else _find_column(headers, DATE_ALIASES))
        if date_col is None:
            continue
        withdraw_col = _find_column(headers, WITHDRAW_ALIASES, exclude={date_col})
        if picks.get('amount'):
            amount_col = _picked(headers, picks['amount'])
        else:
            amount_col = _find_column(headers, AMOUNT_ALIASES, exclude={date_col, withdraw_col},
                                      avoid_words=WITHDRAW_ALIASES + ('餘額',))
        if amount_col is None:
            continue
        direction_col = _find_column(headers, DIRECTION_ALIASES, exclude={date_col, amount_col, withdraw_col})
        used = {date_col, amount_col, withdraw_col, direction_col}
        if picks.get('memo'):
            memo_cols = [_picked(headers, name) for name in picks['memo']]
            if None in memo_cols:
                continue
        else:
            memo_cols = [index for index, header in enumerate(headers)
                         if index not in used and header and any(alias in header for alias in MEMO_ALIASES)]
        return header_index, headers, {
            'date': date_col, 'amount': amount_col, 'withdraw': withdraw_col, 'direction': direction_col,
            'memo': memo_cols,
        }
    named = [picks[key] for key in ('date', 'amount') if picks.get(key)] + picks.get('memo', [])
    if named:
        raise _missing_column(rows, f'找不到指定的欄位「{"、".join(named)}」（需在同一列表頭），請從下拉選單選擇',
                              named)
    raise _missing_column(rows, '找不到日期或存入金額欄位，請在「欄位指定」選擇對應欄位', ['日期', '存入金額'])


def parse_bank_date(value, epoch=None):
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        # 20261210 / 1151210 typed as numbers are YYYYMMDD / ROC YYYMMDD; Excel serials stay 5 digits.
        if not (float(value).is_integer() and 1_000_000 <= value <= 99_999_999):
            return _excel_serial(value, epoch)
        value = str(int(value))
    text = normalize_text(value)
    if not text:
        return None
    text = text.split()[0] if ' ' in text else text
    if re.fullmatch(r'\d{5}(\.\d+)?', text):
        return _excel_serial(float(text), epoch)
    match = re.fullmatch(r'(\d{2,4})[/.\-年](\d{1,2})[/.\-月](\d{1,2})日?(?:T.*)?', text)
    if match:
        year, month, day = map(int, match.groups())
    elif re.fullmatch(r'\d{8}', text):
        year, month, day = int(text[:4]), int(text[4:6]), int(text[6:])
    elif re.fullmatch(r'\d{7}', text):
        year, month, day = int(text[:3]), int(text[3:5]), int(text[5:])
    else:
        return None
    if year < 1000:
        year += 1911
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _excel_serial(number, epoch):
    if not 20000 <= number <= 80000:
        return None
    try:
        converted = from_excel(number, epoch=epoch) if epoch else from_excel(number)
    except (OverflowError, ValueError, TypeError):
        return None
    return converted.date() if isinstance(converted, datetime) else converted


def parse_amount(value):
    """Return Decimal or None. Negative means withdrawal."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    text = normalize_text(value)
    negative = text.startswith('(') and text.endswith(')')
    text = re.sub(r'(?i)nt\$|twd|\$|元|[,\s()]', '', text)
    if text in ('', '-', '+'):
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return -amount if negative else amount


def _is_date_run(run):
    """8-digit YYYYMMDD or 7-digit ROC YYYMMDD digits in a memo are dates, not account numbers."""
    if len(run) not in (7, 8):
        return False
    parsed = parse_bank_date(run)
    return bool(parsed and 1990 <= parsed.year <= 2100)


def extract_tails(texts):
    tails = []
    for text in texts:
        normalized = normalize_text(text)
        runs = re.findall(r'\d+', normalized)
        runs += [re.sub(r'[-\s]', '', run) for run in re.findall(r'\d+(?:[-\s]\d+)+', normalized)]
        for run in runs:
            if len(run) >= 5 and not _is_date_run(run) and run[-5:] not in tails:
                tails.append(run[-5:])
    return tails


def parse_statement(filename, content, picks):
    table, epoch = read_table(filename, content)
    header_index, headers, columns = detect_columns(table, picks)
    skipped = {'withdrawal': 0, 'fee': 0, 'non_positive': 0, 'invalid_date': 0, 'invalid_amount': 0, 'blank': 0}
    rows = []
    for offset, values in enumerate(table[header_index + 1:], start=header_index + 2):
        cell = lambda index: values[index] if index is not None and index < len(values) else None
        if all(value is None or not str(value).strip() for value in values):
            skipped['blank'] += 1
            continue
        if len(rows) >= MAX_ROWS:
            raise FileError('too_many_rows', f'銀行檔最多 {MAX_ROWS} 列資料，請分段匯出')
        memo_texts = [normalize_text(cell(index)) for index in columns['memo'] if normalize_text(cell(index))]
        withdraw = parse_amount(cell(columns['withdraw']))
        amount = parse_amount(cell(columns['amount']))
        direction = normalize_text(cell(columns['direction']))
        if direction and any(word in direction for word in OUTGOING_WORDS):
            skipped['withdrawal'] += 1
            continue
        if withdraw is not None and withdraw > 0 and (amount is None or amount <= 0):
            skipped['withdrawal'] += 1
            continue
        if amount is None:
            skipped['invalid_amount'] += 1
            continue
        if amount < 0:
            skipped['withdrawal'] += 1
            continue
        if amount == 0:
            skipped['non_positive'] += 1
            continue
        if any(word in text for text in memo_texts for word in FEE_WORDS):
            skipped['fee'] += 1
            continue
        if amount != amount.to_integral_value():
            skipped['invalid_amount'] += 1
            continue
        bank_date = parse_bank_date(cell(columns['date']), epoch)
        if bank_date is None:
            skipped['invalid_date'] += 1
            continue
        rows.append(BankRow(
            row_number=offset, bank_date=bank_date, amount=int(amount),
            memo=' / '.join(memo_texts)[:300], tails=extract_tails(memo_texts),
        ))
    names = [(table[header_index][i] if i < len(table[header_index]) else '') for i in range(len(headers))]
    column_names = {
        'date': normalize_text(names[columns['date']]),
        'amount': normalize_text(names[columns['amount']]),
        'withdraw': normalize_text(names[columns['withdraw']]) if columns['withdraw'] is not None else '',
        'memo': [normalize_text(names[index]) for index in columns['memo']],
    }
    return ParsedStatement(rows=rows, columns=column_names,
                           headers=[normalize_text(name) for name in names if normalize_text(name)], skipped=skipped)


# ---------------------------------------------------------------- matching

@dataclass
class Candidate:
    payment: Payment
    expected: int
    first_lesson: date | None
    created: date
    tail: str
    contact_name: str


def candidate_queryset(tenant):
    """Latest-payment candidates of this tenant, annotated with the live base amount and first lesson."""
    latest = Payment.objects.live().filter(reservation_group=OuterRef('reservation_group')).order_by('-created_at', '-pk')
    active = Reservation.objects.live().exclude(status__in=['deleted', 'cancelled'])
    base = (active.filter(group=OuterRef('reservation_group')).order_by().values('group')
            .annotate(total=Sum('payment_amount')).values('total'))
    capacity_bookings = Booking.objects.live().filter(
        reservation__group_id=OuterRef('reservation_group_id'), reservation__shared_course_class__isnull=True,
    ).exclude(reservation__status__in=['deleted', 'cancelled']).filter(
        Q(course_template__isnull=False) | Q(reservation__course_template__isnull=False),
    )
    first_lesson = (Booking.objects.live().filter(reservation__group=OuterRef('reservation_group'))
                    .exclude(reservation__status__in=['deleted', 'cancelled'])
                    .order_by().values('reservation__group').annotate(first=Min('date')).values('first'))
    courses = active.filter(group=OuterRef(OuterRef('reservation_group_id'))).values('course_template_id')
    confirmations = NotificationTemplate.objects.filter(client=tenant, event='payment_confirmed', is_active=True).filter(
        Q(campus__isnull=True) | Q(campus_id=OuterRef('reservation_group__campus_id')),
        Q(course_templates__isnull=True) | Q(course_templates__in=Subquery(courses)),
    )
    return (
        Payment.objects.live()
        .filter(reservation_group__client=tenant, reservation_group__is_test=False,
                payment_method='TT', status__in=CANDIDATE_STATUSES)
        .annotate(latest_id=Subquery(latest.values('pk')[:1]), base_amount=Subquery(base),
                  first_lesson=Subquery(first_lesson),
                  has_loyalty=Exists(OrderLoyalty.objects.filter(group_id=OuterRef('reservation_group_id'))),
                  has_active_courses=Exists(active.filter(group_id=OuterRef('reservation_group_id'))),
                  has_capacity_bookings=Exists(capacity_bookings),
                  has_collecting_class=Exists(Reservation.objects.live().filter(
                      group_id=OuterRef('reservation_group_id'), shared_course_class__status='collecting',
                  )),
                  has_payment_confirmation=Exists(confirmations))
        .select_related('reservation_group', 'reservation_group__campus')
    )


def to_candidate(payment):
    """Return a Candidate for an annotated latest TWD payment, else None."""
    if payment.latest_id != payment.pk:
        return None
    group = payment.reservation_group
    settlement = order_settlement(group, base_amount=int(payment.base_amount or 0))
    if settlement['currency'] != 'TWD':
        return None
    contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
    payload = payment.DataJSON if isinstance(payment.DataJSON, dict) else {}
    payload_contact = payload.get('contact') if isinstance(payload.get('contact'), dict) else {}
    name = contact.get('name') or payload_contact.get('name') or ''
    return Candidate(
        payment=payment, expected=settlement['amount'], first_lesson=payment.first_lesson,
        created=timezone.localtime(group.created_at).date(),
        tail=re.sub(r'\D', '', payment.bank_account or '')[-5:], contact_name=str(name or '').strip()[:60],
    )


def load_candidates(tenant, bank_rows, tolerance):
    if not bank_rows:
        return []
    low = min(row.bank_date for row in bank_rows)
    high = max(row.bank_date for row in bank_rows)
    lesson_in_window = Booking.objects.live().exclude(reservation__status__in=['deleted', 'cancelled']).filter(
        date__range=(low - timedelta(days=tolerance), high + timedelta(days=LESSON_LOOKAHEAD_DAYS)))
    tz = timezone.get_current_timezone()
    created_from = timezone.make_aware(datetime.combine(low - timedelta(days=CREATED_LOOKBACK_DAYS), datetime.min.time()), tz)
    created_to = timezone.make_aware(datetime.combine(high + timedelta(days=tolerance + 1), datetime.min.time()), tz)
    payments = candidate_queryset(tenant).filter(
        Q(bank_posted_date__range=(low - timedelta(days=tolerance), high + timedelta(days=tolerance)))
        | Q(reservation_group__created_at__gte=created_from, reservation_group__created_at__lt=created_to)
        | Q(reservation_group__in=lesson_in_window.values('reservation__group'))
    ).order_by('pk')
    return [candidate for candidate in map(to_candidate, payments) if candidate is not None]


def _in_window(candidate, bank_date, tolerance):
    posted = candidate.payment.bank_posted_date
    if posted and abs((posted - bank_date).days) <= tolerance:
        return True
    if bank_date - timedelta(days=CREATED_LOOKBACK_DAYS) <= candidate.created <= bank_date + timedelta(days=tolerance):
        return True
    lesson = candidate.first_lesson
    return bool(lesson and bank_date - timedelta(days=tolerance) <= lesson
                <= bank_date + timedelta(days=LESSON_LOOKAHEAD_DAYS))


def classify(row, candidate, tolerance):
    """Return (tier, flags) or None when the candidate is unrelated to the bank row."""
    if not _in_window(candidate, row.bank_date, tolerance):
        return None
    payment = candidate.payment
    tail_match = bool(candidate.tail) and candidate.tail in row.tails
    amount_match = candidate.expected == row.amount
    posted = payment.bank_posted_date
    flags = set()
    if payment.status == 'refunded':
        flags.add('refunded')
    if tail_match and amount_match:
        tier = 'T1' if posted in (None, row.bank_date) else 'T2'
    elif amount_match and posted and abs((posted - row.bank_date).days) <= tolerance:
        tier = 'T3'
    elif amount_match:
        tier = 'T4'
    elif tail_match:
        tier = 'T4'
        flags.add('amount_mismatch')
    else:
        return None
    if payment.status == 'paid':
        if posted and posted != row.bank_date:
            flags.add('paid_date_differs')
        if candidate.tail and row.tails and candidate.tail not in row.tails:
            flags.add('paid_account_differs')
    return tier, flags


def proposed_changes(row, candidate, flags):
    payment = candidate.payment
    if 'refunded' in flags or 'amount_mismatch' in flags:
        return []
    changes = []
    paid = payment.status == 'paid'
    if not paid:
        changes.append({'field': 'status', 'old': payment.status, 'new': 'paid'})
    posted = payment.bank_posted_date
    if posted is None or (posted != row.bank_date and not paid):
        changes.append({'field': 'bank_posted_date', 'old': posted.isoformat() if posted else None,
                        'new': row.bank_date.isoformat()})
    if not paid and len(row.tails) == 1 and candidate.tail != row.tails[0]:
        changes.append({'field': 'bank_account', 'old': payment.bank_account or None, 'new': row.tails[0]})
    return changes


TIER_ORDER = {'T1': 1, 'T2': 2, 'T3': 3, 'T4': 4}


def match_rows(rows, candidates, tolerance):
    by_amount = defaultdict(list)
    by_tail = defaultdict(list)
    for candidate in candidates:
        by_amount[candidate.expected].append(candidate)
        if candidate.tail:
            by_tail[candidate.tail].append(candidate)
    payment_rows = defaultdict(list)
    for row in rows:
        pool = {id(c): c for c in by_amount.get(row.amount, ())}
        for tail in row.tails:
            pool.update({id(c): c for c in by_tail.get(tail, ())})
        found = []
        for candidate in pool.values():
            result = classify(row, candidate, tolerance)
            if result:
                found.append((result[0], result[1], candidate))
        if not found:
            continue
        best = min(TIER_ORDER[tier] for tier, _, _ in found)
        if best >= TIER_ORDER['T3']:
            # Without tail evidence every amount match is a real alternative: keep them all, by tier.
            kept = sorted(found, key=lambda item: (TIER_ORDER[item[0]], item[2].created, item[2].payment.pk))
        else:
            kept = sorted((item for item in found if TIER_ORDER[item[0]] == best),
                          key=lambda item: (item[2].created, item[2].payment.pk))
        if len(kept) > 1:
            row.flags.add('multi_order')
        if len(row.tails) > 1:
            row.flags.add('multi_tail')
        row.matches = kept[:MAX_MATCHES_PER_ROW]
        row.match_total = len(kept)
        for _, _, candidate in row.matches:
            payment_rows[candidate.payment.pk].append(row.row_number)
    for row in rows:
        for _, flags, candidate in row.matches:
            if len(payment_rows[candidate.payment.pk]) > 1:
                flags.add('multi_bank')
    return payment_rows


BLOCK_DETAILS = {
    'loyalty': '改為已付款會結算會員紅利，請人工核對',
    'payment_confirmation': '此訂單有啟用的付款確認通知範本，請人工核對',
    'capacity_conflict': '此訂單有名額或時段衝突，請人工核對',
    'needs_course_recovery': '此訂單需先核對逾期取消的課程，請人工處理',
    'no_active_courses': '此訂單沒有有效課程，請人工核對',
    'collecting_class': '團體班仍在湊班中，成班後才能修改付款狀態',
    'posting_date_disabled': '此租戶已停用入帳日期輸入',
    'future_posting_date': '入帳日期不可晚於今天（台北時間）',
    'paid_account_differs': FLAG_LABELS['paid_account_differs'],
    'paid_account_missing': '已付款訂單的後五碼空白，請人工核對',
    'refunded': FLAG_LABELS['refunded'],
    'amount_mismatch': FLAG_LABELS['amount_mismatch'],
}


def posting_date_blockers(row, posting_mode):
    reasons = []
    if posting_mode == 'disabled':
        reasons.append('posting_date_disabled')
    if row.bank_date > timezone.localdate(timezone=ZoneInfo('Asia/Taipei')):
        reasons.append('future_posting_date')
    return reasons


def paid_transition_blockers(candidate, recheck_capacity):
    payment = candidate.payment
    group = payment.reservation_group
    reasons = []
    if payment.has_loyalty:
        reasons.append('loyalty')
    if payment.has_payment_confirmation:
        reasons.append('payment_confirmation')
    if pending_expiry_source(group, payment):
        reasons.append('needs_course_recovery')
    elif not payment.has_active_courses:
        reasons.append('no_active_courses')
    if payment.has_collecting_class:
        reasons.append('collecting_class')
    if payment_data(payment).get('capacity_conflict') or (
        not reasons and recheck_capacity and payment.has_capacity_bookings
        and group_capacity_conflicts(group, paid_only=True)
    ):
        reasons.append('capacity_conflict')
    return reasons


def match_payload(row, tier, flags, candidate, status_blockers, posting_mode):
    payment = candidate.payment
    group = payment.reservation_group
    all_flags = sorted(flags | row.flags)
    proposed = proposed_changes(row, candidate, flags)
    allowed = allowed_changes(row, candidate, flags, confirm_overwrite=True)
    blockers = status_blockers if 'status' in allowed else []
    reasons = [*blockers]
    if 'bank_posted_date' in allowed:
        reasons.extend(posting_date_blockers(row, posting_mode))
    if not allowed:
        reasons.extend(reason for reason in ('refunded', 'amount_mismatch', 'paid_account_differs') if reason in flags)
        if not reasons and payment.status == 'paid' and not candidate.tail and row.tails:
            reasons.append('paid_account_missing')
    return {
        'tier': tier, 'tier_label': TIER_LABELS[tier],
        # Only tail-backed tiers (T1/T2) without any flag can be applied without a human decision.
        'suggest_only': tier in ('T3', 'T4') or bool(all_flags),
        'order_id': group.pk, 'order_number': group.order_number or str(group.pk),
        'campus': group.campus.name if group.campus else '',
        'contact_name': candidate.contact_name,
        'payment_id': payment.pk, 'payment_status': payment.status,
        'payment_status_label': payment.get_status_display(),
        'system_account': payment.bank_account or '',
        'system_posted_date': payment.bank_posted_date.isoformat() if payment.bank_posted_date else None,
        'expected_amount': candidate.expected,
        'order_created_date': candidate.created.isoformat(),
        'first_lesson_date': candidate.first_lesson.isoformat() if candidate.first_lesson else None,
        'changes': proposed,
        'blocked_reasons': [{'code': reason, 'detail': BLOCK_DETAILS[reason]} for reason in reasons],
        'flags': all_flags, 'flag_labels': [FLAG_LABELS[flag] for flag in all_flags],
        # Same key as the server's apply check (date + amount + bank row number).
        'applied': _active_entry_for_row(payment, row),
        # Hint only: the same date + amount is already applied to this payment from another bank row (a re-upload of
        # the same file, or an overlapping file whose row numbers shifted). Never locks the row.
        'applied_other_rows': sorted({
            entry['bank_row'] for entry in reconcile_entries(payment)
            if not entry.get('reverted_at') and type(entry.get('bank_row')) is int and entry['bank_row'] != row.row_number
            and entry.get('bank_date') == row.bank_date.isoformat() and entry.get('amount') == row.amount
        }),
    }


def unposted_payload(candidate):
    payment = candidate.payment
    group = payment.reservation_group
    reason = '已付款但沒有入帳日' if payment.status == 'paid' else '系統未入帳，銀行檔沒有對應入帳'
    return {
        'order_id': group.pk, 'order_number': group.order_number or str(group.pk),
        'campus': group.campus.name if group.campus else '', 'contact_name': candidate.contact_name,
        'payment_id': payment.pk, 'payment_status': payment.status,
        'payment_status_label': payment.get_status_display(),
        'system_account': payment.bank_account or '',
        'system_posted_date': payment.bank_posted_date.isoformat() if payment.bank_posted_date else None,
        'expected_amount': candidate.expected,
        'order_created_date': candidate.created.isoformat(),
        'first_lesson_date': candidate.first_lesson.isoformat() if candidate.first_lesson else None,
        'reason': reason,
    }


def build_preview(tenant, statement, tolerance):
    rows = statement.rows
    candidates = load_candidates(tenant, rows, tolerance)
    payment_rows = match_rows(rows, candidates, tolerance)
    tier_counts = {key: 0 for key in ('T1', 'T2', 'T3', 'T4', 'unmatched')}
    conflict_rows = 0
    rendered = []
    posting_mode = manual_payment_posting_date_mode(tenant)
    recheck_capacity = booking_capacity_recheck_enabled(tenant)
    status_blockers = {}
    for row in rows:
        matches = []
        for tier, flags, candidate in row.matches:
            payment = candidate.payment
            if payment.status in ('unpaid', 'pending') and not flags & {'amount_mismatch', 'refunded'}:
                if payment.pk not in status_blockers:
                    status_blockers[payment.pk] = paid_transition_blockers(candidate, recheck_capacity)
            matches.append(match_payload(row, tier, flags, candidate, status_blockers.get(payment.pk, []), posting_mode))
        tier = matches[0]['tier'] if matches else 'unmatched'
        tier_counts[tier] += 1
        flags = sorted({flag for match in matches for flag in match['flags']})
        conflict_rows += bool(flags)
        rendered.append({
            'row_number': row.row_number, 'bank_date': row.bank_date.isoformat(), 'amount': row.amount,
            'memo': row.memo, 'tails': row.tails, 'tier': tier,
            'tier_label': TIER_LABELS.get(tier, '金額待確認'),
            'match_total': row.match_total, 'matches': matches,
            'flags': flags, 'flag_labels': [FLAG_LABELS[flag] for flag in flags],
        })
    low = min((row.bank_date for row in rows), default=None)
    high = max((row.bank_date for row in rows), default=None)
    unposted = []
    if rows:
        for candidate in candidates:
            payment = candidate.payment
            if payment.pk in payment_rows:
                continue
            if payment.status not in ('unpaid', 'pending', 'paid'):
                continue
            if payment.status == 'paid' and payment.bank_posted_date:
                continue
            if not low - timedelta(days=tolerance) <= candidate.created <= high + timedelta(days=tolerance):
                continue
            unposted.append(unposted_payload(candidate))
    unposted.sort(key=lambda item: (item['order_created_date'], item['order_id']))
    return {
        'read_only': True,
        'tolerance_days': tolerance,
        'columns': statement.columns, 'headers': statement.headers,
        'date_range': {'start': low.isoformat() if low else None, 'end': high.isoformat() if high else None},
        'summary': {
            'bank_rows': len(rows), 'tiers': tier_counts, 'conflict_rows': conflict_rows,
            'skipped': statement.skipped, 'skipped_total': sum(v for k, v in statement.skipped.items() if k != 'blank'),
            'unposted': len(unposted), 'candidates': len(candidates),
        },
        'rows': rendered,
        'unposted': unposted,
    }


# ---------------------------------------------------------------- apply / revert

APPLY_FIELDS = ('status', 'bank_account', 'bank_posted_date')
MAX_APPLY_ROWS = 200
RECENT_LIMIT = 50
MAX_RECENT_LIMIT = 200
SETTLEMENT_KEYS = ('settlement', 'settlement_confirmations')
LEGACY_REVERT_REASON = '舊版套用缺少副作用紀錄，請人工核對付款確認通知、會員紅利及名額衝突'


class ApplyRejected(Exception):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def reconcile_entries(payment):
    payload = payment.DataJSON if isinstance(payment.DataJSON, dict) else {}
    entries = payload.get('bank_reconcile')
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def payment_values(payment):
    return {
        'status': payment.status,
        'bank_account': payment.bank_account or '',
        'bank_posted_date': payment.bank_posted_date.isoformat() if payment.bank_posted_date else None,
    }


def _value_text(field, value):
    if field == 'status':
        return dict(Payment.STATUS_CHOICES).get(value, value or '（空白）')
    return value or '（空白）'


def _differences(current, expected):
    return [f'{label}：{_value_text(field, expected[field])} → 現在 {_value_text(field, current[field])}'
            for field, label in (('status', '付款狀態'), ('bank_account', '後五碼'), ('bank_posted_date', '入帳日'))
            if current[field] != expected[field]]


def _iso_date(value):
    if not isinstance(value, str):
        raise ValueError
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError
    return parsed


def parse_apply_item(item):
    """Validate one requested row; raise ApplyRejected('invalid_row') on bad shape."""
    invalid = ApplyRejected('invalid_row', '資料格式錯誤，請重新預覽後再套用')
    if not isinstance(item, dict):
        raise invalid
    payment_id, bank, expected, changes = (item.get('payment_id'), item.get('bank'), item.get('expected'),
                                           item.get('changes'))
    if type(payment_id) is not int or not isinstance(bank, dict) or not isinstance(expected, dict):
        raise invalid
    if not isinstance(changes, list) or not 1 <= len(changes) <= len(APPLY_FIELDS):
        raise invalid
    try:
        bank_date = _iso_date(bank.get('date'))
        expected_date = expected.get('bank_posted_date')
        if expected_date is not None:
            _iso_date(expected_date)
    except ValueError:
        raise invalid from None
    amount, tails, row_number = bank.get('amount'), bank.get('tails'), bank.get('row_number')
    flags = bank.get('flags', [])
    if (type(amount) is not int or amount <= 0 or type(row_number) is not int
            or not isinstance(tails, list) or len(tails) > 20
            or not all(isinstance(tail, str) and re.fullmatch(r'\d{5}', tail) for tail in tails)
            or not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags)):
        raise invalid
    if expected.get('status') not in dict(Payment.STATUS_CHOICES) or not isinstance(expected.get('bank_account'), str):
        raise invalid
    requested = {}
    for change in changes:
        if (not isinstance(change, dict) or change.get('field') not in APPLY_FIELDS
                or change['field'] in requested or not isinstance(change.get('new'), str)):
            raise invalid
        requested[change['field']] = change['new']
    for key in ('confirm_suggestion', 'confirm_overwrite'):
        if not isinstance(item.get(key, False), bool):
            raise invalid
    return {
        'payment_id': payment_id,
        'row': BankRow(row_number=row_number, bank_date=bank_date, amount=amount, memo='', tails=list(dict.fromkeys(tails))),
        'claimed_flags': {flag for flag in flags if flag in FLAG_LABELS},
        'expected': {'status': expected['status'], 'bank_account': expected['bank_account'],
                     'bank_posted_date': expected_date},
        'requested': requested,
        'confirm_suggestion': item.get('confirm_suggestion', False),
        'confirm_overwrite': item.get('confirm_overwrite', False),
    }


def allowed_changes(row, candidate, flags, confirm_overwrite):
    """What the preview proposes, plus explicitly confirmed overwrites of an already-paid payment."""
    changes = {change['field']: change['new'] for change in proposed_changes(row, candidate, flags)}
    payment = candidate.payment
    if confirm_overwrite and payment.status == 'paid' and not flags & {'refunded', 'amount_mismatch'}:
        if payment.bank_posted_date and payment.bank_posted_date != row.bank_date:
            changes['bank_posted_date'] = row.bank_date.isoformat()
    return changes


def _locked_payment(tenant, payment_id):
    """Lock the order then its payment (same order as the console order editor). None when not reconcilable."""
    payment = (Payment.objects.live().filter(pk=payment_id, reservation_group__client=tenant, payment_method='TT')
               .values_list('reservation_group_id', flat=True).first())
    if payment is None:
        return None, None
    group = ReservationGroup.objects.live().select_for_update().filter(pk=payment, client=tenant).first()
    if group is None:
        return None, None
    return group, Payment.objects.live().select_for_update().get(pk=payment_id)


def _run_status_path(group, request, payment_status, data):
    """後台手動改付款狀態的同一條程式路徑（OrderAdminViewSet.update 的付款分支）。"""
    change = ManualPaymentStatusChange(group, user=request.user, tenant=request.tenant,
                                       payment_status=payment_status, data=data)
    try:
        error = change.validate(payment_only=True)
    except ValidationError as exc:
        detail = exc.detail[0] if isinstance(exc.detail, list) and exc.detail else exc.detail
        raise ApplyRejected('status_path_rejected', str(detail)) from None
    if error is not None:
        raise ApplyRejected('status_path_rejected', str(error.data.get('msg') or '付款狀態無法變更'))
    change.save(payment_only=True)
    return change


def _bank_key(row):
    return row.bank_date, row.amount, row.row_number


def _active_entry_for_row(payment, row):
    """True when this payment already carries a non-reverted apply of the same bank row."""
    return any(not entry.get('reverted_at') and entry.get('bank_row') == row.row_number
               and entry.get('bank_date') == row.bank_date.isoformat() and entry.get('amount') == row.amount
               for entry in reconcile_entries(payment))


def server_flags(row, payment_id):
    """Flags the server recomputed for (bank row, payment) with the preview's best-tier rules.

    ``row.matches``/``row.flags`` are filled by ``match_rows`` over every bank row in the request before any
    write. Returns None when the payment is not among the row's best-tier candidates.
    """
    for _, flags, candidate in row.matches:
        if candidate.payment.pk == payment_id:
            return flags | row.flags
    return None


def apply_one(request, parsed, tolerance):
    tenant = request.tenant
    group, payment = _locked_payment(tenant, parsed['payment_id'])
    if payment is None:
        raise ApplyRejected('not_found', '找不到這筆匯款付款紀錄（可能已刪除或不屬於本租戶）')
    if group.is_test:
        raise ApplyRejected('test_order', '測試訂單不能變更正式付款紀錄')
    latest = group.payments.live().order_by('-created_at', '-pk').values_list('pk', flat=True).first()
    if latest != payment.pk:
        raise ApplyRejected('not_latest', '這張訂單已有較新的付款紀錄，請重新預覽')
    before = payment_values(payment)
    # Where this apply starts from; a clean revert uses it to hand the order back to the apply underneath.
    base_state = {'payment_updated_at': payment.updated_at.isoformat(),
                  'revision_version': _latest_revision_version(group)}
    differences = _differences(before, parsed['expected'])
    if differences:
        raise ApplyRejected('changed_since_preview', '預覽後付款資料已被修改：' + '；'.join(differences))
    annotated = candidate_queryset(tenant).filter(pk=payment.pk).first()
    candidate = to_candidate(annotated) if annotated is not None else None
    if candidate is None:
        raise ApplyRejected('not_candidate', '此付款不在銀行對帳範圍（非台幣、已過期或狀態不符），不能套用')
    row = parsed['row']
    if _active_entry_for_row(payment, row):
        raise ApplyRejected('bank_row_already_applied', '這筆銀行入帳已套用到此訂單')
    result = classify(row, candidate, tolerance)
    if result is None:
        raise ApplyRejected('no_longer_matches', '此訂單已不符合這筆銀行入帳（金額或日期已變），請重新預覽')
    tier, flags = result
    recomputed = server_flags(row, payment.pk)
    if recomputed is None:
        raise ApplyRejected('not_best_match', '此訂單不是這筆銀行入帳的最佳配對（可能有更符合的訂單），請重新預覽')
    others = [candidate.payment for _, _, candidate in row.matches if candidate.payment.pk != payment.pk]
    if any(_active_entry_for_row(other, row) for other in others):
        raise ApplyRejected('bank_row_already_applied', '這筆銀行入帳已套用到另一張訂單；一筆入帳只能銷一張訂單，請先還原那一筆')
    # Server-side flags only ever add to what the client claims; the client cannot remove any.
    all_flags = (flags | recomputed | parsed['claimed_flags']
                 | ({'multi_tail'} if len(row.tails) > 1 else set()))
    if (tier in ('T3', 'T4') or all_flags) and not parsed['confirm_suggestion']:
        raise ApplyRejected('needs_confirmation', '此列只是建議（T3／T4 或有旗標），必須逐筆勾選並確認')
    allowed = allowed_changes(row, candidate, flags, parsed['confirm_overwrite'])
    if payment.status == 'paid' and parsed['requested'].keys() - {'bank_posted_date'}:
        raise ApplyRejected('paid_date_only', '已付款訂單只能變更入帳日，後五碼請人工核對')
    if not allowed:
        raise ApplyRejected('nothing_to_apply', '此列沒有可套用的變更（已退款、金額不符或資料已一致）')
    if parsed['requested'] != allowed:
        raise ApplyRejected('changes_differ', '要套用的內容和系統重新計算的不同，請重新預覽')

    status_changed = 'status' in allowed
    reasons = paid_transition_blockers(candidate, booking_capacity_recheck_enabled(tenant)) if status_changed else []
    if 'bank_posted_date' in allowed:
        reasons.extend(posting_date_blockers(row, manual_payment_posting_date_mode(tenant)))
    if reasons:
        raise ApplyRejected('unsafe_to_revert', '；'.join(BLOCK_DETAILS[reason] for reason in reasons))
    original_payload = payment_data(payment)
    if 'bank_account' in allowed:
        payment.bank_account = allowed['bank_account']
        payment.save(update_fields=['bank_account', 'updated_at'])
    if 'status' in allowed or 'bank_posted_date' in allowed:
        data = {'bank_posted_date': allowed['bank_posted_date']} if 'bank_posted_date' in allowed else {}
        _run_status_path(group, request, 'paid', data)
    payment = Payment.objects.get(pk=payment.pk)
    after = payment_values(payment)
    applied_at = timezone.now()
    entry = {
        'id': uuid.uuid4().hex[:16],
        'applied_at': applied_at.isoformat(),
        'payment_updated_at': applied_at.isoformat(),
        'applied_by_id': request.user.pk,
        'applied_by': request.user.get_username(),
        'bank_row': row.row_number, 'bank_date': row.bank_date.isoformat(), 'amount': row.amount,
        'tier': tier, 'flags': sorted(all_flags),
        'before': before, 'after': after, 'base': base_state,
        'reverted_at': None, 'reverted_by_id': None, 'reverted_by': None,
    }
    payload = payment_data(payment)
    revision = record_order_revision(group, user=request.user, change_type='modify',
                                     reason=f'銀行對帳套用（銀行檔第 {row.row_number} 列，{tier}）')
    entry['revision_version'] = revision.version
    if status_changed:
        entry['status_revert'] = {
            'revision_version': revision.version,
            'before': settlement_values(original_payload),
            'after': settlement_values(payload),
        }
    Payment.objects.filter(pk=payment.pk).update(
        DataJSON={**payload, 'bank_reconcile': [*reconcile_entries(payment), entry]},
        updated_at=applied_at,
    )
    return {
        'status': 'applied', 'entry_id': entry['id'], 'tier': tier, 'before': before, 'after': after,
        'order_id': group.pk, 'order_number': group.order_number or str(group.pk),
        'restore_expired_courses': False,
    }


def apply_rows(request, items, tolerance):
    results = []
    with transaction.atomic():
        # Same lock order as the console order editor: tenant, then order, then payment.
        Client.objects.select_for_update().get(pk=request.tenant.pk)
        jobs = []
        seen_payments, seen_rows = set(), set()
        for item in items:
            base = {'payment_id': item.get('payment_id') if isinstance(item, dict) else None,
                    'bank_row': (item.get('bank') or {}).get('row_number') if isinstance(item, dict)
                    and isinstance(item.get('bank'), dict) else None}
            try:
                parsed = parse_apply_item(item)
                if parsed['payment_id'] in seen_payments:
                    raise ApplyRejected('duplicate', '同一筆付款在這次套用中出現多次，只處理第一筆')
                if _bank_key(parsed['row']) in seen_rows:
                    raise ApplyRejected('duplicate_bank_row',
                                        '同一筆銀行入帳在這次套用中對到多張訂單，只處理第一筆（一筆入帳只能銷一張訂單）')
                seen_payments.add(parsed['payment_id'])
                seen_rows.add(_bank_key(parsed['row']))
                jobs.append((base, parsed))
            except ApplyRejected as exc:
                jobs.append((base, exc))
        # Recompute candidates and flags (multi_order / multi_bank / multi_tail) for the requested bank rows with
        # the preview's rules, before any write, instead of trusting the flags the client sent.
        rows = [job['row'] for _, job in jobs if isinstance(job, dict)]
        match_rows(rows, load_candidates(request.tenant, rows, tolerance), tolerance)
        for base, job in jobs:
            try:
                if isinstance(job, ApplyRejected):
                    raise job
                with transaction.atomic():
                    results.append({**base, **apply_one(request, job, tolerance)})
            except ApplyRejected as exc:
                results.append({**base, 'status': 'rejected', 'code': exc.code, 'detail': exc.detail})
    return results


def _latest_revision_version(group):
    return OrderRevision.all_objects.filter(group=group).order_by('-version').values_list('version', flat=True).first()


def _restamp_underneath(entries, reverted, updated_at, revision_version):
    """Move the apply directly underneath ``reverted`` onto the state this revert just produced.

    Only the entry whose resulting payment timestamp *and* order version are exactly where ``reverted`` started
    matches, so any other write between the two applies leaves the older one blocked.
    """
    base_state = reverted.get('base')
    result = []
    for item in entries:
        if (base_state and not item.get('reverted_at')
                and item.get('payment_updated_at') == base_state['payment_updated_at']
                and item.get('revision_version') == base_state['revision_version']):
            item = {**item, 'payment_updated_at': updated_at, 'revision_version': revision_version, 'restamped': True}
            if 'status_revert' in item:
                item['status_revert'] = {**item['status_revert'], 'revision_version': revision_version}
        result.append(item)
    return result


def settlement_values(payload):
    return {key: payload[key] for key in SETTLEMENT_KEYS if key in payload}


def status_revert_blocker(payment, entry):
    # A restamped entry had a later apply undone on top of it; an order edit since then blocks even a date-only one.
    if entry.get('restamped') and payment.latest_revision_version != entry['revision_version']:
        return '套用後訂單已有後續異動，請人工核對'
    if entry['before']['status'] == entry['after']['status']:
        return ''
    guard = entry.get('status_revert')
    if guard is None:
        return LEGACY_REVERT_REASON
    if payment.has_loyalty:
        return '此訂單已有會員紅利紀錄，請人工核對'
    if payment.last_payment_confirmation and payment.last_payment_confirmation.isoformat() >= entry['applied_at']:
        return '套用後已有付款確認通知，請人工核對'
    if payment.latest_revision_version != guard['revision_version']:
        return '套用後訂單已有後續異動，請人工核對'
    if settlement_values(payment_data(payment)) != guard['after']:
        return '套用後的結算資料已有異動，請人工核對'
    return ''


def with_revert_guards(payments):
    group_ref = OuterRef('reservation_group_id')
    revisions = OrderRevision.all_objects.filter(group_id=group_ref).order_by('-version')
    confirmations = NotificationDelivery.objects.filter(group_id=group_ref, template__event='payment_confirmed').exclude(
        status='cancelled',
    ).order_by('-created_at')
    return payments.annotate(
        has_loyalty=Exists(OrderLoyalty.objects.filter(group_id=group_ref)),
        latest_revision_version=Subquery(revisions.values('version')[:1]),
        last_payment_confirmation=Subquery(confirmations.values('created_at')[:1]),
    )


def revert_entry(request, payment_id, entry_id):
    """Restore one applied entry. Returns (status_code, body)."""
    group, payment = _locked_payment(request.tenant, payment_id)
    if payment is None:
        return 404, {'detail': '找不到這筆付款紀錄', 'code': 'not_found'}
    entries = reconcile_entries(payment)
    entry = next((item for item in entries if item.get('id') == entry_id), None)
    if entry is None:
        return 404, {'detail': '找不到這筆套用紀錄', 'code': 'entry_not_found'}
    if entry.get('reverted_at'):
        return 409, {'detail': '這筆套用已經還原過', 'code': 'already_reverted'}
    latest = group.payments.live().order_by('-created_at', '-pk').values_list('pk', flat=True).first()
    if latest != payment.pk:
        return 409, {'detail': '這張訂單已有較新的付款紀錄，不能還原', 'code': 'not_latest'}
    current = payment_values(payment)
    differences = _differences(current, entry['after'])
    if differences:
        return 409, {'detail': '套用後此付款已被修改，不能還原：' + '；'.join(differences), 'code': 'changed_after_apply'}
    if entry.get('payment_updated_at', payment.updated_at.isoformat()) != payment.updated_at.isoformat():
        return 409, {'detail': '套用後此付款已被修改，不能還原', 'code': 'changed_after_apply'}
    payment = with_revert_guards(Payment.objects.filter(pk=payment.pk)).get()
    blocked = status_revert_blocker(payment, entry)
    if blocked:
        return 409, {'detail': blocked, 'code': 'unsafe_to_revert'}
    before = entry['before']
    # Order edits made after this apply do not block a date-only revert, but must keep blocking older applies.
    untouched = entry.get('revision_version') == _latest_revision_version(group)
    try:
        with transaction.atomic():
            payload = payment_data(payment).copy()
            if before['status'] != current['status']:
                _run_status_path(group, request, before['status'], {})
                payment.status = before['status']
                for key in SETTLEMENT_KEYS:
                    payload.pop(key, None)
                payload.update(entry['status_revert']['before'])
            fields = ['DataJSON', 'updated_at']
            if before['bank_account'] != current['bank_account']:
                payment.bank_account = before['bank_account'] or None
                fields.append('bank_account')
            if before['bank_posted_date'] != current['bank_posted_date']:
                payment.bank_posted_date = date.fromisoformat(before['bank_posted_date']) if before['bank_posted_date'] else None
                fields.append('bank_posted_date')
            stamp = {'reverted_at': timezone.now().isoformat(), 'reverted_by_id': request.user.pk,
                     'reverted_by': request.user.get_username()}
            payment.DataJSON = {**payload, 'bank_reconcile': [
                {**item, **stamp} if item.get('id') == entry_id else item for item in reconcile_entries(payment)
            ]}
            payment.save(update_fields=fields)
            revision = record_order_revision(group, user=request.user, change_type='modify',
                                             reason=f'銀行對帳還原（銀行檔第 {entry.get("bank_row")} 列）')
            if untouched:
                updated_at = timezone.now()
                entries = _restamp_underneath(reconcile_entries(payment), entry, updated_at.isoformat(),
                                              revision.version)
                Payment.objects.filter(pk=payment.pk).update(
                    DataJSON={**payment.DataJSON, 'bank_reconcile': entries}, updated_at=updated_at,
                )
    except ApplyRejected as exc:
        return 409, {'detail': f'付款狀態無法還原：{exc.detail}', 'code': exc.code}
    return 200, {'status': 'reverted', 'entry_id': entry_id, 'restored': payment_values(payment), 'notes': []}


def recent_entries(tenant, limit):
    latest = Payment.objects.live().filter(reservation_group=OuterRef('reservation_group')).order_by('-created_at', '-pk')
    payments = (with_revert_guards(Payment.objects.live())
                .filter(reservation_group__client=tenant, DataJSON__has_key='bank_reconcile')
                .annotate(latest_id=Subquery(latest.values('pk')[:1]))
                .select_related('reservation_group', 'reservation_group__campus')
                .order_by('-updated_at', '-pk')[:MAX_RECENT_LIMIT])
    rows = []
    for payment in payments:
        group = payment.reservation_group
        current = payment_values(payment)
        for entry in reconcile_entries(payment):
            if not isinstance(entry.get('before'), dict) or not isinstance(entry.get('after'), dict):
                continue
            blocked = ''
            if entry.get('reverted_at'):
                blocked = '已還原'
            elif payment.latest_id != payment.pk:
                blocked = '已有較新的付款紀錄'
            elif (_differences(current, entry['after'])
                  or entry.get('payment_updated_at', payment.updated_at.isoformat()) != payment.updated_at.isoformat()):
                blocked = '套用後已被修改'
            else:
                blocked = status_revert_blocker(payment, entry)
            rows.append({
                'entry_id': entry.get('id'), 'payment_id': payment.pk,
                'order_id': group.pk, 'order_number': group.order_number or str(group.pk),
                'campus': group.campus.name if group.campus else '',
                'applied_at': entry.get('applied_at'), 'applied_by': entry.get('applied_by') or '',
                'bank_row': entry.get('bank_row'), 'bank_date': entry.get('bank_date'), 'amount': entry.get('amount'),
                'tier': entry.get('tier'), 'before': entry['before'], 'after': entry['after'], 'current': current,
                'reverted_at': entry.get('reverted_at'), 'reverted_by': entry.get('reverted_by') or '',
                'can_revert': not blocked, 'blocked_reason': blocked,
            })
    rows.sort(key=lambda item: item['applied_at'] or '', reverse=True)
    return rows[:limit]


# ---------------------------------------------------------------- view

def can_reconcile(request):
    user, tenant = request.user, request.tenant
    if not user_has_admin_permission(user, 'order_payments', tenant):
        return False
    if user.is_superuser:
        return True
    profile = staff_profile(user, tenant)
    return bool(profile and profile.is_manager and profile.role in HQ_ROLES
                and getattr(request, 'can_view_all_campuses', False))


def _picks(data):
    picks = {}
    for key, name in (('date', 'date_column'), ('amount', 'amount_column')):
        value = data.get(name, '')
        if isinstance(value, str) and value.strip():
            picks[key] = value.strip()[:100]
    memo = [value.strip()[:100] for value in data.getlist('memo_columns') if isinstance(value, str) and value.strip()]
    if memo:
        picks['memo'] = memo[:10]
    return picks


class BankReconcileView(APIView):
    """Shared gate: order_payments + HQ staff who manage every campus; CSRF on writes."""

    permission_classes = [IsTenantManager]
    permission_key = 'order_payments'

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not can_reconcile(request):
            raise PermissionDenied('只有具「對帳與差額」權限、可管理全校區的總部人員可以使用銀行對帳')
        if request.method not in SAFE_METHODS:
            SessionAuthentication().enforce_csrf(request)


def _no_store(body, status=200):
    return Response(body, status=status, headers={'Cache-Control': 'private, no-store'})


class BankReconcilePreview(BankReconcileView):
    """POST /api/admin/<client>/payments/bank-reconcile/preview/ (read-only)."""

    parser_classes = [MultiPartParser]

    def post(self, request, client_code):
        files = request.FILES.getlist('file')
        if len(files) != 1:
            return Response({'detail': '請選擇一份 .xlsx 或 .csv 銀行檔', 'code': 'missing_file'}, status=400)
        uploaded = files[0]
        if uploaded.size > MAX_BYTES:
            return Response({'detail': '檔案不可超過 5 MB', 'code': 'file_too_large'}, status=413)
        raw_tolerance = str(request.data.get('tolerance_days', '3') or '3').strip()
        if not (raw_tolerance.isascii() and raw_tolerance.isdecimal() and int(raw_tolerance) <= MAX_TOLERANCE_DAYS):
            return Response({'detail': f'日期容許天數須為 0 至 {MAX_TOLERANCE_DAYS} 的整數', 'code': 'invalid_tolerance'},
                            status=400)
        filename = PurePosixPath(uploaded.name.replace('\\', '/')).name
        try:
            statement = parse_statement(filename, uploaded.read(MAX_BYTES + 1), _picks(request.data))
        except FileError as exc:
            return Response({'detail': str(exc), 'code': exc.code, 'columns': exc.columns,
                             'headers': getattr(exc, 'headers', [])}, status=400,
                            headers={'Cache-Control': 'private, no-store'})
        data = build_preview(request.tenant, statement, int(raw_tolerance))
        return Response({'code': 200, 'data': data}, headers={'Cache-Control': 'private, no-store'})


class BankReconcileApply(BankReconcileView):
    """POST /api/admin/<client>/payments/bank-reconcile/apply/

    Body: {"tolerance_days": 3, "rows": [{"payment_id", "bank": {"row_number", "date", "amount", "tails", "flags"},
           "expected": {"status", "bank_account", "bank_posted_date"}, "changes": [{"field", "new"}],
           "confirm_suggestion": bool, "confirm_overwrite": bool}]}
    One transaction; each row is re-checked and rejected on its own (savepoint). Never retried automatically.
    """

    parser_classes = [JSONParser]

    def post(self, request, client_code):
        items = request.data.get('rows') if isinstance(request.data, dict) else None
        if not isinstance(items, list) or not items:
            return _no_store({'detail': '請先勾選要套用的列', 'code': 'no_rows'}, 400)
        if len(items) > MAX_APPLY_ROWS:
            return _no_store({'detail': f'一次最多套用 {MAX_APPLY_ROWS} 列', 'code': 'too_many_rows'}, 400)
        tolerance = request.data.get('tolerance_days', 3)
        if type(tolerance) is not int or not 0 <= tolerance <= MAX_TOLERANCE_DAYS:
            return _no_store({'detail': f'日期容許天數須為 0 至 {MAX_TOLERANCE_DAYS} 的整數', 'code': 'invalid_tolerance'}, 400)
        results = apply_rows(request, items, tolerance)
        applied = sum(result['status'] == 'applied' for result in results)
        return _no_store({'code': 200, 'data': {
            'applied': applied, 'rejected': len(results) - applied, 'results': results,
        }})


class BankReconcileRevert(BankReconcileView):
    """POST /api/admin/<client>/payments/bank-reconcile/revert/ {"payment_id", "entry_id"}"""

    parser_classes = [JSONParser]

    def post(self, request, client_code):
        payment_id = request.data.get('payment_id') if isinstance(request.data, dict) else None
        entry_id = request.data.get('entry_id') if isinstance(request.data, dict) else None
        if type(payment_id) is not int or not isinstance(entry_id, str) or not entry_id:
            return _no_store({'detail': '還原資料格式錯誤', 'code': 'invalid_request'}, 400)
        with transaction.atomic():
            Client.objects.select_for_update().get(pk=request.tenant.pk)
            status, body = revert_entry(request, payment_id, entry_id)
        if status == 200:
            return _no_store({'code': 200, 'data': body})
        return _no_store(body, status)


class BankReconcileRecent(BankReconcileView):
    """GET /api/admin/<client>/payments/bank-reconcile/applied/?limit=50 (this tenant's recent applies)."""

    def get(self, request, client_code):
        raw = str(request.query_params.get('limit', RECENT_LIMIT)).strip()
        limit = int(raw) if raw.isascii() and raw.isdecimal() else RECENT_LIMIT
        limit = max(1, min(limit, MAX_RECENT_LIMIT))
        return _no_store({'code': 200, 'data': {'entries': recent_entries(request.tenant, limit)}})
