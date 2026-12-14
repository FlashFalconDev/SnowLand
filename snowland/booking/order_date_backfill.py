"""批次補「原始訂購日期」：讀 xlsx／csv，預覽後在單一 transaction 套用。

只寫 ReservationGroup.original_ordered_at；created_at、訂單編號都不動。
"""
import csv
import datetime as dt
import hashlib
import io
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile
from zlib import error as ZipError

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .models import ReservationGroup
from .order_dates import BUSINESS_TZ, parse_original_ordered_at

ORDER_HEADER, DATE_HEADER = '訂單編號', '原始訂購日期'
SHEET_NAME = '補原始訂購日期'
TEMPLATE_FILENAME = 'original-order-date-template.xlsx'
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000
MAX_SCAN_ROWS = 20000  # 含空白列；避免只有空白列的惡意檔案讓迴圈跑很久
MAX_CELL = 100
MAX_EXPANDED_BYTES = 32 * 1024 * 1024
MAX_ZIP_ENTRIES = 256


class BackfillFileError(ValueError):
    pass


def template_workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    sheet.append([ORDER_HEADER, DATE_HEADER])
    sheet.append(['SL-20260101-000001', '2025-12-20'])
    sheet.append(['SL-20260101-000002', '2025/12/21 14:30'])
    sheet.column_dimensions['A'].width = 26
    sheet.column_dimensions['B'].width = 24
    guide = book.create_sheet('填寫說明')
    for line in (
        '第 1 列為表頭，請保留「訂單編號」「原始訂購日期」兩個欄名。範例列請刪掉後再上傳。',
        '訂單編號：後台訂單的編號（例如 SL-20260101-000001），只會對應到本校的訂單。',
        '原始訂購日期：客人實際下單的日期，格式 YYYY-MM-DD 或 YYYY/MM/DD，可加時間（例如 2025-12-20 14:30）；沒填時間視為當天 00:00（台北時間）。',
        '上傳後先預覽，確認沒問題再套用。只要有一列錯誤就不會套用任何一列。',
    ):
        guide.append([line])
    guide.column_dimensions['A'].width = 100
    stream = io.BytesIO()
    book.save(stream)
    stream.seek(0)
    return stream


def _cell(value, label, number):
    """日期欄保留 datetime／date；其他一律轉字串，並限制長度。"""
    if value is None:
        return ''
    if isinstance(value, (dt.datetime, dt.date)) and label == DATE_HEADER:
        return value
    text = str(value).strip()
    if len(text) > MAX_CELL:
        raise BackfillFileError(f'第 {number} 列「{label}」內容過長（最多 {MAX_CELL} 字）')
    return text


def _iter_xlsx(content):
    with ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES or sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES:
            raise BackfillFileError('Excel 解壓縮後過大，請另存精簡檔案再上傳')
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        sheet = book[SHEET_NAME] if SHEET_NAME in book.sheetnames else book.worksheets[0]
        sheet.reset_dimensions()
        yield from sheet.iter_rows(values_only=True)
    finally:
        book.close()


def _iter_csv(content):
    try:
        decoded = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        decoded = content.decode('cp950')
    yield from csv.reader(io.StringIO(decoded, newline=''))


def read_rows(filename, content):
    """回傳 [(列號, 訂單編號, 原始日期值)]。串流逐列讀，超過上限就中止，不會先把整張表載入記憶體。"""
    if len(content) > MAX_BYTES:
        raise BackfillFileError('檔案不可超過 5 MB')
    name = (filename or '').lower()
    if name.endswith('.xlsx'):
        source, bad_file = _iter_xlsx(content), '無法讀取 Excel，請用範本另存成 .xlsx 後重試'
    elif name.endswith('.csv'):
        source, bad_file = _iter_csv(content), '無法讀取 CSV，請另存成 UTF-8 或 CP950 編碼'
    else:
        raise BackfillFileError('請上傳 .xlsx 或 .csv 檔案')
    try:
        return _collect_rows(source)
    except BackfillFileError:
        raise
    except (BadZipFile, InvalidFileException, ParseError, ZipError, KeyError, IndexError, OSError, TypeError,
            ValueError, OverflowError, RuntimeError, csv.Error):
        raise BackfillFileError(bad_file) from None


def _collect_rows(source):
    header = None
    rows = []
    for scanned, row in enumerate(source, start=1):
        if scanned > MAX_SCAN_ROWS:
            raise BackfillFileError(f'檔案列數過多（最多讀取 {MAX_SCAN_ROWS} 列），請刪除多餘的空白列後重試')
        if header is None:
            header = [str(cell).strip() if cell is not None else '' for cell in row]
            missing = [label for label in (ORDER_HEADER, DATE_HEADER) if label not in header]
            if missing:
                raise BackfillFileError('表頭缺少欄位：' + '、'.join(f'「{label}」' for label in missing)
                                        + '。請使用範本的欄位名稱。')
            order_col, date_col = header.index(ORDER_HEADER), header.index(DATE_HEADER)
            continue
        row = list(row) + [None] * (max(order_col, date_col) + 1 - len(row))
        order, value = _cell(row[order_col], ORDER_HEADER, scanned), _cell(row[date_col], DATE_HEADER, scanned)
        if order == '' and value == '':
            continue
        if len(rows) >= MAX_ROWS:
            raise BackfillFileError(f'一次最多 {MAX_ROWS} 列，請分批上傳')
        rows.append((scanned, order, value))
    if header is None:
        raise BackfillFileError('檔案是空的')
    if not rows:
        raise BackfillFileError('檔案沒有資料列')
    return rows


def _display(value):
    if not value:
        return ''
    local = value.astimezone(BUSINESS_TZ)
    return local.strftime('%Y-%m-%d %H:%M:%S' if local.second else '%Y-%m-%d %H:%M')


def _analyze(tenant, filename, content, *, lock=False):
    """讀檔一次並逐列驗證。內部欄位以底線開頭（_group、_value），不會回給前端。"""
    rows = read_rows(filename, content)
    groups = ReservationGroup.objects.live().filter(
        client=tenant, order_number__in={order for _, order, _ in rows if order and len(order) <= 40},
    )
    if lock:
        # 固定 pk 順序加鎖，避免兩個並行套用以不同順序互等造成 MySQL 死鎖。
        groups = groups.select_for_update().order_by('pk')
    orders = {group.order_number: group for group in groups}
    seen = {}
    results = []
    for number, order, value in rows:
        item = {'row_number': number, 'order_number': order, 'input_date': str(value) if value != '' else '',
                'status': 'ok', 'message_zh': '', 'new_value': '', 'old_value': '', 'overwrite': False}
        parsed = None
        if not order:
            item.update(status='error', code='missing_order', message_zh='缺少訂單編號')
        elif order in seen:
            item.update(status='error', code='duplicate',
                        message_zh=f'訂單編號與第 {seen[order]} 列重複，請每張訂單只留一列')
        elif order not in orders:
            item.update(status='error', code='not_found', message_zh='找不到這張訂單（編號不存在、不是本校的訂單，或訂單已刪除）')
        if order:
            seen.setdefault(order, number)
        if value == '':
            if item['status'] == 'ok':
                item.update(status='error', code='missing_date', message_zh='缺少原始訂購日期')
        else:
            try:
                parsed = parse_original_ordered_at(value)
            except ValueError as exc:
                if item['status'] == 'ok':
                    item.update(status='error', code='bad_date', message_zh=str(exc))
            else:
                if item['status'] == 'ok' and parsed > dt.datetime.now(BUSINESS_TZ):
                    item.update(status='error', code='future_date', message_zh='原始訂購日期不可晚於今天')
        if item['status'] == 'ok':
            group = orders[order]
            current = group.original_ordered_at.replace(microsecond=0) if group.original_ordered_at else None
            item['new_value'] = _display(parsed)
            item['old_value'] = _display(current)
            item['group_id'] = group.pk
            item['_group'], item['_value'] = group, parsed
            if current and current != parsed:
                item.update(status='overwrite', code='overwrite',
                            message_zh=f'這張訂單已有原始訂購日期 {item["old_value"]}，套用後會被覆蓋為 {item["new_value"]}')
                item['overwrite'] = True
            elif current == parsed:
                item.update(status='unchanged', code='unchanged', message_zh='與目前的原始訂購日期相同，不需變更')
        results.append(item)
    summary = {
        'total': len(results),
        'mappable': sum(r['status'] in ('ok', 'overwrite', 'unchanged') for r in results),
        'will_change': sum(r['status'] in ('ok', 'overwrite') for r in results),
        'overwrite': sum(r['status'] == 'overwrite' for r in results),
        'not_found': sum(r.get('code') == 'not_found' for r in results),
        'bad_date': sum(r.get('code') in ('bad_date', 'missing_date', 'future_date') for r in results),
        'errors': sum(r['status'] == 'error' for r in results),
        'file_sha256': hashlib.sha256(content).hexdigest(),
    }
    return {'summary': summary, 'rows': results}


def _public(result):
    return {**result, 'rows': [{k: v for k, v in row.items() if not k.startswith('_')} for row in result['rows']]}


def build_preview(tenant, filename, content):
    return _public(_analyze(tenant, filename, content))


class BackfillRefused(ValueError):
    pass


def apply_backfill(tenant, actor, filename, content, *, confirm_overwrite=False):
    """單一 transaction：有任何錯誤列就整批不套用。"""
    with transaction.atomic():
        # 讀檔一次；查訂單時直接加鎖，鎖住之後才驗證，避免預覽到套用之間被改動。
        analysis = _analyze(tenant, filename, content, lock=True)
        summary = analysis['summary']
        if summary['errors']:
            raise BackfillRefused(f'有 {summary["errors"]} 列錯誤，整批都沒有套用。請修正檔案後重新預覽。')
        if summary['overwrite'] and not confirm_overwrite:
            raise BackfillRefused(f'有 {summary["overwrite"]} 張訂單會覆蓋既有的原始訂購日期，請勾選確認覆蓋後再套用。')
        changes = [row for row in analysis['rows'] if row['status'] in ('ok', 'overwrite')]
        content_type = ContentType.objects.get_for_model(ReservationGroup)
        entries = []
        for row in changes:
            row['_group'].original_ordered_at = row['_value']  # 直接用解析後的值，不從顯示字串反解析（會掉秒數）
            entries.append(LogEntry(
                user_id=actor.pk, content_type=content_type, object_id=str(row['group_id']),
                object_repr=f'訂單 {row["order_number"]}', action_flag=CHANGE,
                change_message=f'批次補原始訂購日期：{row["old_value"] or "（空）"} → {row["new_value"]}',
            ))
        ReservationGroup.objects.bulk_update([row['_group'] for row in changes], ['original_ordered_at'], batch_size=500)
        LogEntry.objects.bulk_create(entries)
    return {**_public(analysis), 'applied': len(changes)}
