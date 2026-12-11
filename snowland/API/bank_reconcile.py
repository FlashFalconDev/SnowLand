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
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError
from zlib import error as ZipError

from django.db.models import Min, OuterRef, Q, Subquery, Sum
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from booking.currency import order_settlement
from booking.models import Booking, Payment, Reservation
from booking.order_import.parser import MAX_BYTES, MAX_EXPANDED_BYTES, FileError
from Control.tenant_memberships import staff_profile

from .admin_permissions import user_has_admin_permission
from .admin_views import IsTenantManager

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
    'paid_account_differs': '系統已付款但後五碼不同，不會覆蓋',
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


def load_candidates(tenant, bank_rows, tolerance):
    if not bank_rows:
        return []
    low = min(row.bank_date for row in bank_rows)
    high = max(row.bank_date for row in bank_rows)
    latest = Payment.objects.live().filter(reservation_group=OuterRef('reservation_group')).order_by('-created_at', '-pk')
    base = (Reservation.objects.live().filter(group=OuterRef('reservation_group'))
            .exclude(status__in=['deleted', 'cancelled']).order_by().values('group')
            .annotate(total=Sum('payment_amount')).values('total'))
    lessons = Booking.objects.live().filter(reservation__group=OuterRef('reservation_group')).exclude(
        reservation__status__in=['deleted', 'cancelled'])
    first_lesson = lessons.order_by().values('reservation__group').annotate(first=Min('date')).values('first')
    lesson_in_window = lessons.filter(date__range=(low - timedelta(days=tolerance),
                                                   high + timedelta(days=LESSON_LOOKAHEAD_DAYS)))
    tz = timezone.get_current_timezone()
    created_from = timezone.make_aware(datetime.combine(low - timedelta(days=CREATED_LOOKBACK_DAYS), datetime.min.time()), tz)
    created_to = timezone.make_aware(datetime.combine(high + timedelta(days=tolerance + 1), datetime.min.time()), tz)
    payments = (
        Payment.objects.live()
        .filter(reservation_group__client=tenant, reservation_group__is_test=False,
                payment_method='TT', status__in=CANDIDATE_STATUSES)
        .annotate(latest_id=Subquery(latest.values('pk')[:1]), base_amount=Subquery(base),
                  first_lesson=Subquery(first_lesson))
        .filter(
            Q(bank_posted_date__range=(low - timedelta(days=tolerance), high + timedelta(days=tolerance)))
            | Q(reservation_group__created_at__gte=created_from, reservation_group__created_at__lt=created_to)
            | Q(reservation_group__in=lesson_in_window.values('reservation__group'))
        )
        .select_related('reservation_group', 'reservation_group__campus')
        .order_by('pk')
    )
    candidates = []
    for payment in payments:
        if payment.latest_id != payment.pk:
            continue
        group = payment.reservation_group
        settlement = order_settlement(group, base_amount=int(payment.base_amount or 0))
        if settlement['currency'] != 'TWD':
            continue
        contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
        payload = payment.DataJSON if isinstance(payment.DataJSON, dict) else {}
        payload_contact = payload.get('contact') if isinstance(payload.get('contact'), dict) else {}
        name = contact.get('name') or payload_contact.get('name') or ''
        candidates.append(Candidate(
            payment=payment, expected=settlement['amount'], first_lesson=payment.first_lesson,
            created=timezone.localtime(group.created_at).date(),
            tail=re.sub(r'\D', '', payment.bank_account or '')[-5:], contact_name=str(name or '').strip()[:60],
        ))
    return candidates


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


def proposed_changes(row, candidate, tier, flags):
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
    if len(row.tails) == 1 and candidate.tail != row.tails[0] and (not paid or not candidate.tail):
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


def match_payload(row, tier, flags, candidate):
    payment = candidate.payment
    group = payment.reservation_group
    all_flags = sorted(flags | row.flags)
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
        'changes': proposed_changes(row, candidate, tier, flags),
        'flags': all_flags, 'flag_labels': [FLAG_LABELS[flag] for flag in all_flags],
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
    for row in rows:
        matches = [match_payload(row, tier, flags, candidate) for tier, flags, candidate in row.matches]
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


class BankReconcilePreview(APIView):
    """POST /api/admin/<client>/payments/bank-reconcile/preview/ (read-only)."""

    permission_classes = [IsTenantManager]
    permission_key = 'order_payments'
    parser_classes = [MultiPartParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not can_reconcile(request):
            raise PermissionDenied('只有具「對帳與差額」權限、可管理全校區的總部人員可以使用銀行對帳')
        SessionAuthentication().enforce_csrf(request)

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
