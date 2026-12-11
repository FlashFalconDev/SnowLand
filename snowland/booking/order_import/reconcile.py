"""Read-only check of an outside order list against orders already in the system.

Nothing here writes to the database. Matching order: old order number first
(``Payment.DataJSON['source_order_number']`` or the legacy ``ReservationGroup.order_number``),
then contact name plus lesson dates. Several same-name candidates are always left for a person to decide.
"""

import csv
import datetime as dt
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from unicodedata import normalize
from zipfile import BadZipFile, ZipFile
from xml.etree.ElementTree import ParseError
from zlib import error as ZipError

from django.db.models import Exists, OuterRef
from django.db.models.fields.json import KT
from openpyxl import load_workbook
from openpyxl.utils.datetime import from_excel
from openpyxl.utils.exceptions import InvalidFileException

from booking.models import Booking, Payment, ReservationGroup

from .parser import MAX_BYTES, MAX_CELL, MAX_EXPANDED_BYTES, SHEET_NAME, FileError, blank

MAX_ROWS = 5000
MAX_TEXT = 2 * 1024 * 1024
MAX_COLUMNS = 200
HEADER_SCAN_ROWS = 10
CHUNK = 500
MAX_CANDIDATES = 10
MAX_SYSTEM_ONLY = 1000

KEY_ALIASES = ('匯入訂單編號', '原訂單編號', '舊單號', '訂單編號', '單號')
NAME_ALIASES = ('聯絡人姓名', '訂購人姓名', '訂購人名', '訂購人', '訂課人', '姓名')
DATE_ALIASES = ('上課日期', '課程日期', '日期')
ROLES = {'key': KEY_ALIASES, 'name': NAME_ALIASES, 'date': DATE_ALIASES}

CONFIRMED, KEY_MISMATCH, LIKELY, REVIEW, NAME_ONLY, MISSING, ARCHIVED_ONLY, INVALID = (
    'confirmed', 'key_mismatch', 'likely_created', 'needs_review', 'name_only', 'missing', 'archived_only', 'invalid',
)
GRADE_LABELS = {
    CONFIRMED: '確定',
    KEY_MISMATCH: '單號對到、內容不同',
    LIKELY: '可能已建立（姓名＋日期）',
    REVIEW: '需人工確認',
    NAME_ONLY: '只有姓名',
    MISSING: '未建立',
    ARCHIVED_ONLY: '只在封存單',
    INVALID: '無法判讀',
}
MATCHED_GRADES = (CONFIRMED, KEY_MISMATCH, LIKELY, REVIEW)
STATUS_LABELS = {
    'active': '有效', 'partly_cancelled': '部分取消', 'cancelled': '已建立（已取消）', 'archived': '已封存', 'no_lessons': '沒有課程',
}
CANCELLED_STATUSES = ('cancelled', 'deleted')
FULL_DATE = re.compile(r'(?<!\d)(\d{4})\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})\s*日?')
SHORT_DATE = re.compile(r'(?<!\d)(\d{1,2})\s*[/月]\s*(\d{1,2})\s*日?(?!\d)')
CLOCK = re.compile(r'(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)')
WEEKDAY = re.compile(r'[(（][^)）]{0,6}[)）]|星期.|週.|周.')
NAME_NOISE = re.compile(r'[\s.．・·･•]+')
CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
# Numbers the system gives itself (ReservationGroup.save); anything else in order_number came from import_snowland_orders.
SYSTEM_NUMBER = re.compile(r'SL-\d{8}-\d{6,}')
SYSTEM_NUMBER_SQL = r'^SL-[0-9]{8}-[0-9]{6,}$'


class DateProblem(ValueError):
    pass


@dataclass
class Entry:
    key: str = ''
    rows: list = field(default_factory=list)
    names: list = field(default_factory=list)
    name_keys: set = field(default_factory=set)
    dates: set = field(default_factory=set)
    repeated_dates: set = field(default_factory=set)
    problems: list = field(default_factory=list)


@dataclass(eq=False)
class Order:
    id: int
    created_at: object
    order_number: str
    campus: str
    archived: bool
    is_test: bool
    display_name: str = ''
    name_keys: set = field(default_factory=set)
    active_dates: set = field(default_factory=set)
    cancelled_dates: set = field(default_factory=set)
    source_numbers: list = field(default_factory=list)

    def add_name(self, value):
        if isinstance(value, str) and name_key(value):
            self.name_keys.add(name_key(value))
            self.display_name = self.display_name or value.strip()

    @property
    def old_numbers(self):
        legacy = order_key(self.order_number) if is_legacy_number(self.order_number) else ''
        return self.source_numbers + ([legacy] if legacy and legacy not in self.source_numbers else [])

    @property
    def all_dates(self):
        return self.active_dates | self.cancelled_dates

    @property
    def match_dates(self):
        # An order whose lessons are all cancelled still counts as created (and is flagged).
        return self.active_dates or self.cancelled_dates

    @property
    def status(self):
        if self.archived:
            return 'archived'
        if self.active_dates and self.cancelled_dates - self.active_dates:
            return 'partly_cancelled'
        if self.active_dates:
            return 'active'
        return 'cancelled' if self.cancelled_dates else 'no_lessons'


def order_key(value):
    """Old order number, kept case-sensitive like ``already_imported``."""
    if value is None or isinstance(value, bool):
        return ''
    if type(value) in (int, float):
        if type(value) is float and not value.is_integer():
            return normalize('NFKC', str(value)).strip()
        return str(int(value))
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    return normalize('NFKC', str(value)).strip()


def is_legacy_number(value):
    return bool(value) and not SYSTEM_NUMBER.fullmatch(value)


def name_key(value):
    if not isinstance(value, str):
        value = '' if value is None else str(value)
    return NAME_NOISE.sub('', normalize('NFKC', value)).casefold()


def header_key(value):
    return re.sub(r'\s+', '', normalize('NFKC', value)) if isinstance(value, str) else ''


def display_number(group_id, created_at):
    # Same format as the order list (OrderAdminSerializer.get_display_order_number).
    return f'{created_at:%Y%m%d}-{group_id:04d}' if created_at else f'00000000-{group_id:04d}'


def parse_dates(value, *, year=None, epoch=None):
    if blank(value):
        return set()
    if isinstance(value, dt.datetime):
        return {value.date()}
    if isinstance(value, dt.date):
        return {value}
    if type(value) in (int, float):
        if not 20000 <= value <= 80000:
            raise DateProblem('日期無法辨識')
        return {from_excel(value, epoch=epoch).date() if epoch else from_excel(value).date()}
    text = normalize('NFKC', str(value)).strip()
    try:
        if re.fullmatch(r'\d{8}', text):
            return {dt.date(int(text[:4]), int(text[4:6]), int(text[6:]))}
        if re.fullmatch(r'\d{5}(?:\.0+)?', text):
            return parse_dates(float(text), year=year, epoch=epoch)
        found = set()
        rest = text
        for match in FULL_DATE.finditer(text):
            found.add(dt.date(int(match[1]), int(match[2]), int(match[3])))
        rest = CLOCK.sub(' ', FULL_DATE.sub(' ', rest))
        for match in SHORT_DATE.finditer(rest):
            if year is None:
                raise DateProblem('year_required')
            found.add(dt.date(year, int(match[1]), int(match[2])))
        rest = WEEKDAY.sub(' ', SHORT_DATE.sub(' ', rest))
    except (ValueError, OverflowError) as exc:
        if isinstance(exc, DateProblem):
            raise
        raise DateProblem('日期無法辨識') from None
    if not found or re.search(r'\d', rest):
        raise DateProblem('日期無法辨識')
    return found


# ---------------------------------------------------------------- input


def unsafe(value):
    return isinstance(value, str) and (len(value) > MAX_CELL or value.lstrip().startswith('=') or CONTROL.search(value))


def read_xlsx(content):
    try:
        with ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > 256 or sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES:
                raise FileError('expanded_file_too_large', 'Excel 解壓縮後過大，請另存精簡檔案再上傳')
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            sheet = workbook[SHEET_NAME] if SHEET_NAME in workbook.sheetnames else workbook.worksheets[0]
            sheet.reset_dimensions()
            rows = []
            for number, row in enumerate(sheet.iter_rows(), start=1):
                row = row[:MAX_COLUMNS]
                bad = {index for index, cell in enumerate(row) if cell.data_type in ('f', 'e')}
                keep(rows, number, [None if index in bad else cell.value for index, cell in enumerate(row)], bad)
            return rows, workbook.epoch
        finally:
            workbook.close()
    except FileError:
        raise
    except (BadZipFile, InvalidFileException, ParseError, ZipError, TypeError, ValueError, KeyError, IndexError,
            OSError, OverflowError, RuntimeError):
        raise FileError('invalid_xlsx', '無法讀取 Excel，請另存成 .xlsx 後重試') from None


def decode(content):
    try:
        return content.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            return content.decode('cp950')
        except UnicodeDecodeError:
            raise FileError('invalid_csv', '無法讀取 CSV，請另存成 UTF-8 或 CP950 編碼的 CSV') from None


def keep(rows, number, values, bad=frozenset()):
    """Collect non-blank rows with their sheet row number; refuse oversized input instead of truncating it."""
    if bad or any(not blank(value) for value in values):
        if len(rows) >= MAX_ROWS + HEADER_SCAN_ROWS:
            raise FileError('too_many_rows', f'一次最多檢查 {MAX_ROWS} 列，請分批檢查')
        rows.append((number, values, set(bad)))


def read_csv(text):
    rows = []
    try:
        for number, row in enumerate(csv.reader(io.StringIO(text, newline=''), strict=True), start=1):
            keep(rows, number, row[:MAX_COLUMNS])
        return rows
    except csv.Error:
        raise FileError('invalid_csv', '無法讀取 CSV，請檢查引號與分隔符號') from None


def read_text(text):
    if len(text) > MAX_TEXT:
        raise FileError('text_too_large', '貼上的內容過長，請分批檢查或改上傳檔案')
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    if any('\t' in line for line in lines):
        rows = []
        for number, line in enumerate(lines, start=1):
            keep(rows, number, line.split('\t')[:MAX_COLUMNS])
        return rows
    return read_csv('\n'.join(lines))


def read_input(*, filename=None, content=None, text=None):
    """Return ``(rows, epoch)``; each non-blank row is ``(row_number, values, unreadable_column_indexes)``."""
    if content is not None:
        if len(content) > MAX_BYTES:
            raise FileError('file_too_large', '檔案不可超過 5 MB')
        lower = (filename or '').lower()
        if lower.endswith('.xlsx'):
            return read_xlsx(content)
        if lower.endswith('.csv'):
            return read_csv(decode(content)), None
        raise FileError('unsupported_file', '請上傳 .xlsx 或 .csv 檔案')
    if not isinstance(text, str) or not text.strip():
        raise FileError('empty', '請上傳檔案或貼上訂單資料')
    return read_text(text), None


def column_labels(rows, header_index):
    width = max((len(values) for _, values, _ in rows[:HEADER_SCAN_ROWS + 20]), default=0)
    header = rows[header_index][1] if header_index is not None else []
    labels = []
    for index in range(width):
        value = header[index] if index < len(header) else None
        label = header_key(value) if isinstance(value, str) else ''
        labels.append(f'第 {index + 1} 欄' + (f'「{label[:30]}」' if label else ''))
    return labels


def detect_header(rows):
    for index, (_, values, _) in enumerate(rows[:HEADER_SCAN_ROWS]):
        keys = [header_key(value) for value in values]
        if any(key in aliases for key in keys for aliases in ROLES.values()):
            return index, keys
    return None, []


def pick_columns(rows, chosen):
    header_index, keys = detect_header(rows)
    labels = column_labels(rows, header_index)
    if chosen is not None:
        columns = {role: chosen.get(role) for role in ROLES}
        for role, index in columns.items():
            if index is not None and not (type(index) is int and 0 <= index < max(len(labels), 1)):
                raise FileError('invalid_columns', '選擇的欄位不存在，請重新選擇', labels)
    elif header_index is not None:
        columns = {}
        for role, aliases in ROLES.items():
            columns[role] = next((keys.index(alias) for alias in aliases if alias in keys), None)
    elif len(labels) == 1:
        # A pasted single column is a plain list of old order numbers.
        columns = {'key': 0, 'name': None, 'date': None}
    else:
        raise FileError('columns_required', '找不到表頭。請在第一列加上「訂單編號」「訂購人」「上課日期」等欄名，或在下方選擇欄位。', labels)
    if columns['key'] is None and columns['name'] is None:
        raise FileError('columns_required', '至少需要「訂單編號」或「訂購人」其中一欄。請改表頭或在下方選擇欄位。', labels)
    return header_index, columns, labels


def build_entries(rows, columns, header_index, *, year=None, epoch=None):
    start = 0 if header_index is None else header_index + 1
    header = rows[header_index][1] if header_index is not None else []
    template = bool(header) and header_key(header[0]) == '是否範例'
    entries = {}
    invalid = []
    needs_year = False
    seen = 0
    for number, values, bad in rows[start:]:
        if template and number == rows[header_index][0] + 1:
            continue  # The import template's second row is an instruction row.
        if template and values and isinstance(values[0], str) and values[0].strip() == '範例':
            continue
        cell = {role: (values[index] if index is not None and index < len(values) else None) for role, index in columns.items()}
        problems = [role for role, index in columns.items() if index is not None and (index in bad or unsafe(cell[role]))]
        if not problems and all(blank(value) for value in cell.values()):
            continue
        seen += 1
        if seen > MAX_ROWS:
            raise FileError('too_many_rows', f'一次最多檢查 {MAX_ROWS} 列，請分批檢查')
        key = '' if 'key' in problems else order_key(cell['key'])
        name = '' if 'name' in problems or blank(cell['name']) else normalize('NFKC', str(cell['name'])).strip()
        messages = [f'第 {number} 列有公式或無法讀取的儲存格，請貼上數值。'] if problems else []
        dates = set()
        if 'date' not in problems:
            try:
                dates = parse_dates(cell['date'], year=year, epoch=epoch)
            except DateProblem as exc:
                if str(exc) == 'year_required':
                    needs_year = True
                else:
                    messages.append(f'第 {number} 列日期無法辨識。')
        if not key and not name_key(name):
            if not messages:
                messages.append(f'第 {number} 列沒有訂單編號也沒有訂購人。')
            invalid.append(Entry(rows=[number], dates=dates, problems=messages))
            continue
        group = ('key', key) if key else ('name', name_key(name))
        entry = entries.setdefault(group, Entry(key=key))
        if not key:
            # Without an old number, the same name twice on one day may be two separate orders.
            entry.repeated_dates |= dates & entry.dates
        entry.rows.append(number)
        if name and name not in entry.names:
            entry.names.append(name)
        if name_key(name):
            entry.name_keys.add(name_key(name))
        entry.dates |= dates
        entry.problems.extend(messages)
    if needs_year:
        raise FileError('year_required', '日期只有月／日，請在「年份」填上課年份後重新檢查。')
    return list(entries.values()) + invalid


# ---------------------------------------------------------------- lookup


def chunks(values):
    values = sorted(values)
    for index in range(0, len(values), CHUNK):
        yield values[index:index + CHUNK]


def find_key_matches(tenant, entries):
    """Map normalised old number -> group ids (payments and legacy order_number), archived groups included.

    Reads every stored old number of the tenant once and compares in Python after NFKC + strip, so a full-width
    number saved by the importer still matches a half-width one in the file. Case stays significant (exact
    compare in Python also avoids case-insensitive MySQL collations).
    """
    keys = {entry.key for entry in entries if entry.key}
    matches = defaultdict(set)
    if not keys:
        return matches
    payments = Payment.all_objects.filter(
        reservation_group__client=tenant, DataJSON__has_key='source_order_number',
    ).annotate(source=KT('DataJSON__source_order_number')).values_list(
        'reservation_group_id', 'source', 'is_deleted', 'reservation_group__is_deleted',
    )
    for group_id, source, payment_deleted, group_deleted in payments:
        if order_key(source) in keys and (not payment_deleted or group_deleted):
            matches[order_key(source)].add(group_id)
    legacy = ReservationGroup.all_objects.filter(client=tenant).exclude(order_number='').values_list('id', 'order_number')
    for group_id, number in legacy:
        if order_key(number) in keys:
            matches[order_key(number)].add(group_id)
    return matches


def find_name_matches(tenant, name_keys):
    """Map normalised name -> group ids, using group name, booking contact and payment contact (one query each)."""
    matches = defaultdict(set)
    if not name_keys:
        return matches
    groups = ReservationGroup.all_objects.filter(client=tenant).annotate(
        contact_name=KT('booking_contact__name'),
    ).values_list('id', 'name', 'contact_name')
    payments = Payment.all_objects.filter(reservation_group__client=tenant).annotate(
        contact_name=KT('DataJSON__contact__name'),
    ).exclude(contact_name__isnull=True).values_list('reservation_group_id', 'contact_name')
    for group_id, *names in list(groups) + list(payments):
        for key in {name_key(value) for value in names if isinstance(value, str)} & name_keys:
            matches[key].add(group_id)
    return matches


def system_only_ids(tenant, date_range):
    """Live orders carrying an old number (importer payment or legacy order_number), within the file's dates."""
    payments = Payment.all_objects.filter(
        reservation_group__client=tenant, reservation_group__is_deleted=False, is_deleted=False,
        DataJSON__has_key='source_order_number',
    )
    legacy = ReservationGroup.all_objects.filter(client=tenant, is_deleted=False).exclude(order_number='').exclude(
        order_number__regex=SYSTEM_NUMBER_SQL,
    )
    if date_range:
        payments = payments.filter(Exists(Booking.all_objects.filter(
            reservation__group_id=OuterRef('reservation_group_id'), is_deleted=False, reservation__is_deleted=False,
            date__range=date_range,
        )))
        legacy = legacy.filter(Exists(Booking.all_objects.filter(
            reservation__group_id=OuterRef('pk'), is_deleted=False, reservation__is_deleted=False, date__range=date_range,
        )))
    limit = MAX_SYSTEM_ONLY + 1
    ids = set(payments.order_by('reservation_group_id').values_list('reservation_group_id', flat=True).distinct()[:limit])
    ids |= set(legacy.order_by('pk').values_list('pk', flat=True)[:limit])
    return sorted(ids)


def load_orders(ids):
    orders = {}
    for part in chunks(ids):
        groups = ReservationGroup.all_objects.filter(pk__in=part).annotate(
            contact_name=KT('booking_contact__name'),
        ).values_list('id', 'created_at', 'order_number', 'campus__name', 'is_deleted', 'is_test', 'name', 'contact_name')
        for group_id, created_at, number, campus, archived, is_test, name, contact_name in groups:
            order = Order(group_id, created_at, number or '', campus or '', archived, is_test)
            for value in (contact_name, name):
                order.add_name(value)
            orders[group_id] = order
        lessons = Booking.all_objects.filter(reservation__group_id__in=part).values_list(
            'reservation__group_id', 'date', 'is_deleted', 'reservation__is_deleted', 'reservation__status',
        )
        for group_id, day, deleted, reservation_deleted, status in lessons:
            order = orders.get(group_id)
            # Archived orders keep their lesson dates so "只在封存單" can still be matched by date.
            if order is None or day is None or ((deleted or reservation_deleted) and not order.archived):
                continue
            (order.cancelled_dates if status in CANCELLED_STATUSES else order.active_dates).add(day)
        payments = Payment.all_objects.filter(reservation_group_id__in=part).annotate(
            source=KT('DataJSON__source_order_number'), contact_name=KT('DataJSON__contact__name'),
        ).order_by('pk').values_list('reservation_group_id', 'source', 'is_deleted', 'contact_name')
        for group_id, source, deleted, contact_name in payments:
            order = orders.get(group_id)
            if order is None or (deleted and not order.archived):
                continue
            if order_key(source) and order_key(source) not in order.source_numbers:
                order.source_numbers.append(order_key(source))
            order.add_name(contact_name)
    return orders


# ---------------------------------------------------------------- classify


def iso(days):
    return [day.isoformat() for day in sorted(days)]


def describe(order):
    return {
        'id': order.id,
        'display_number': display_number(order.id, order.created_at),
        'order_number': order.order_number,
        'campus': order.campus,
        'contact_name': order.display_name,
        'source_numbers': order.source_numbers,
        'dates': iso(order.active_dates),
        'cancelled_dates': iso(order.cancelled_dates - order.active_dates),
        'status': order.status,
        'status_label': STATUS_LABELS[order.status] + ('（測試單）' if order.is_test else ''),
        'archived': order.archived,
    }


def classify(entry, key_matches, name_matches, orders):
    """Return ``(grade, candidate orders, notes, flags, matched_by_name)`` for one file order."""
    if entry.problems:
        return INVALID, [], list(entry.problems), [], False
    grade, candidates, notes, flags = classify_by_key(entry, key_matches, orders)
    if grade is not None:
        return grade, candidates, notes, flags, False
    grade, candidates, notes, flags = classify_by_name(entry, name_matches, orders, candidates, notes)
    return grade, candidates, notes, flags, True


def classify_by_key(entry, key_matches, orders):
    """Old-number match; grade ``None`` means fall through to the name match (with archived hits and notes)."""
    notes = []
    by_key = sorted((orders[pk] for pk in key_matches.get(entry.key, ()) if pk in orders), key=lambda order: order.id)
    live_key = [order for order in by_key if not order.archived]
    archived_key = [order for order in by_key if order.archived]
    if len(live_key) > 1:
        return REVIEW, live_key[:MAX_CANDIDATES], ['這個舊單號對到多張單，請逐張核對。'], []
    if live_key:
        order = live_key[0]
        differences = []
        if entry.name_keys and not entry.name_keys & order.name_keys:
            differences.append(f'姓名不同：系統是「{order.display_name or "（空白）"}」。')
        missing = entry.dates - order.all_dates
        if missing:
            differences.append('系統這張單沒有這些日期的課：' + '、'.join(iso(missing)) + '。')
        flags = ['cancelled'] if order.status == 'cancelled' else []
        cancelled = entry.dates & (order.cancelled_dates - order.active_dates)
        if cancelled and not flags:
            notes.append('這些日期的課已取消：' + '、'.join(iso(cancelled)) + '。')
        return (KEY_MISMATCH if differences else CONFIRMED), [order], differences + notes, flags
    if entry.key:
        notes.append('舊單號只對到已封存的單。' if archived_key else '舊單號在系統裡找不到。')
    return None, archived_key, notes, []


def classify_by_name(entry, name_matches, orders, archived_key, notes):
    if entry.repeated_dates:
        notes.append('檔案中同一位訂購人在 ' + '、'.join(iso(entry.repeated_dates))
                     + ' 出現不只一次，可能是不同的訂單，請人工確認。')
    named = sorted({orders[pk] for key in entry.name_keys for pk in name_matches.get(key, ()) if pk in orders},
                   key=lambda order: order.id)
    live_named = [order for order in named if not order.archived]
    if not live_named:
        archived_hit = archived_key or [
            order for order in named if order.archived and (not entry.dates or entry.dates <= order.all_dates)
        ]
        if archived_hit:
            return ARCHIVED_ONLY, archived_hit[:MAX_CANDIDATES], notes + ['只對到已封存的單，請當作未建立核對。'], []
        return MISSING, [], notes, []
    if not entry.dates:
        if len(live_named) == 1:
            return NAME_ONLY, live_named, notes + ['檔案沒有上課日期，只對到姓名，請核對日期。'], []
        return REVIEW, live_named[:MAX_CANDIDATES], notes + [f'有 {len(live_named)} 張同名單，檔案沒有上課日期，請人工確認。'], []
    full = [order for order in live_named if entry.dates <= order.match_dates]
    partial = [order for order in live_named if order not in full and entry.dates & order.match_dates]
    if len(full) == 1 and not partial:
        order = full[0]
        flags = ['cancelled'] if order.status == 'cancelled' else []
        if entry.key and order.old_numbers and entry.key not in order.old_numbers:
            # The order already belongs to another old number: likely a different order under the same name.
            return REVIEW, full, notes + [
                '同名的系統單已有別的舊單號（' + '、'.join(order.old_numbers) + '），可能是同名客人的另一張單，請人工確認。'
            ], flags
        if entry.repeated_dates:
            return REVIEW, full, notes, flags
        return LIKELY, full, notes, flags
    if len(full) > 1:
        return REVIEW, full[:MAX_CANDIDATES], notes + [f'有 {len(full)} 張同名單都有這些日期的課，請人工確認是哪一張。'], []
    if full or partial:
        candidates = full + partial
        covered = set().union(*(order.match_dates for order in candidates)) & entry.dates
        if entry.dates - covered:
            notes.append('只有部分日期對到，系統沒有：' + '、'.join(iso(entry.dates - covered)) + '。')
        if len(candidates) > 1:
            notes.append('日期分散在多張同名單，請人工確認。')
        return REVIEW, candidates[:MAX_CANDIDATES], notes, []
    return NAME_ONLY, live_named[:MAX_CANDIDATES], notes + ['有同名的單，但上課日期都對不上。'], []


def flag_shared_orders(results, claims, orders):
    """One system order cannot prove two file orders exist: name-based matches to a shared order need a person."""
    for order_id, claimants in sorted(claims.items()):
        if len(claimants) < 2:
            continue
        rows = '、'.join(str(number) for number in sorted(results[index]['row_number'] for index, _ in claimants))
        note = (f'系統單 {display_number(order_id, orders[order_id].created_at)} 同時被檔案第 {rows} 列對到，'
                '可能其中有還沒建立的單，請人工確認。')
        for index, by_name in claimants:
            if by_name:
                item = results[index]
                item['grade'] = REVIEW
                item['grade_label'] = GRADE_LABELS[REVIEW]
                if note not in item['note']:
                    item['note'] = ' '.join(part for part in (item['note'], note) if part)


def reconcile(tenant, *, filename=None, content=None, text=None, columns=None, year=None):
    """Read-only. Compare one uploaded file or pasted text against the tenant's orders."""
    rows, epoch = read_input(filename=filename, content=content, text=text)
    header_index, used, labels = pick_columns(rows, columns)
    entries = build_entries(rows, used, header_index, year=year, epoch=epoch)
    if not entries:
        raise FileError('empty', '沒有可檢查的資料列。', labels)
    key_matches = find_key_matches(tenant, entries)
    name_matches = find_name_matches(tenant, set().union(*(entry.name_keys for entry in entries)))
    all_dates = set().union(*(entry.dates for entry in entries))
    date_range = (min(all_dates), max(all_dates)) if all_dates else None
    tracked = system_only_ids(tenant, date_range)
    orders = load_orders(set(tracked) | set().union(*key_matches.values(), *name_matches.values()))

    results = []
    referenced = set()
    claims = defaultdict(list)  # order id -> (result index, matched by name) for every file order pointing at it
    for entry in entries:
        grade, candidates, notes, flags, by_name = classify(entry, key_matches, name_matches, orders)
        if grade in MATCHED_GRADES:
            referenced.update(order.id for order in candidates)
            for order in candidates:
                claims[order.id].append((len(results), by_name))
        results.append({
            'grade': grade,
            'grade_label': GRADE_LABELS[grade],
            'row_number': min(entry.rows),
            'row_numbers': sorted(entry.rows),
            'source_number': entry.key,
            'name': '、'.join(entry.names),
            'dates': iso(entry.dates),
            'flags': flags,
            'note': ' '.join(notes),
            'orders': [describe(order) for order in candidates],
        })
    flag_shared_orders(results, claims, orders)
    results.sort(key=lambda item: item['row_number'])
    system_only = [describe(orders[pk]) for pk in tracked[:MAX_SYSTEM_ONLY] if pk in orders and pk not in referenced]
    grades = {grade: 0 for grade in GRADE_LABELS}
    for item in results:
        grades[item['grade']] += 1
    return {
        'summary': {
            'rows': sum(len(item['row_numbers']) for item in results), 'orders': len(results),
            'grades': grades, 'system_only': len(system_only),
        },
        'grade_labels': GRADE_LABELS,
        'results': results,
        'system_only': system_only,
        'system_only_truncated': len(tracked) > MAX_SYSTEM_ONLY,
        'date_range': iso(date_range) if date_range else None,
        'columns': labels,
        'used_columns': used,
        'header_row': None if header_index is None else rows[header_index][0],
    }
