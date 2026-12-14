"""批次補「原始訂購日期」：讀 xlsx／csv，預覽後在單一 transaction 套用。

只寫 ReservationGroup.original_ordered_at；created_at、訂單編號都不動。
"""
import csv
import datetime as dt
import hashlib
import io
from zipfile import BadZipFile

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .models import ReservationGroup
from .order_dates import BUSINESS_TZ, parse_original_ordered_at

ORDER_HEADER, DATE_HEADER = '訂單編號', '原始訂購日期'
SHEET_NAME = '補原始訂購日期'
TEMPLATE_FILENAME = 'snowland-original-order-date-template.xlsx'
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000
MAX_CELL = 100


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


def _cell_text(value):
    if value is None:
        return ''
    if isinstance(value, (dt.datetime, dt.date)):
        return value
    return str(value).strip()


def read_rows(filename, content):
    """回傳 [(列號, 訂單編號, 原始日期值)]。"""
    if len(content) > MAX_BYTES:
        raise BackfillFileError('檔案不可超過 5 MB')
    name = (filename or '').lower()
    if name.endswith('.xlsx'):
        try:
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            try:
                sheet = book[SHEET_NAME] if SHEET_NAME in book.sheetnames else book.worksheets[0]
                sheet.reset_dimensions()
                raw = [list(row) for row in sheet.iter_rows(values_only=True)]
            finally:
                book.close()
        except (BadZipFile, InvalidFileException, KeyError, IndexError, OSError, TypeError, ValueError):
            raise BackfillFileError('無法讀取 Excel，請用範本另存成 .xlsx 後重試') from None
    elif name.endswith('.csv'):
        try:
            try:
                decoded = content.decode('utf-8-sig')
            except UnicodeDecodeError:
                decoded = content.decode('cp950')
            raw = list(csv.reader(io.StringIO(decoded, newline='')))
        except (UnicodeDecodeError, csv.Error):
            raise BackfillFileError('無法讀取 CSV，請另存成 UTF-8 或 CP950 編碼') from None
    else:
        raise BackfillFileError('請上傳 .xlsx 或 .csv 檔案')
    if not raw:
        raise BackfillFileError('檔案是空的')
    header = [str(cell).strip() if cell is not None else '' for cell in raw[0]]
    missing = [label for label in (ORDER_HEADER, DATE_HEADER) if label not in header]
    if missing:
        raise BackfillFileError('表頭缺少欄位：' + '、'.join(f'「{label}」' for label in missing)
                                + '。請使用範本的欄位名稱。')
    order_col, date_col = header.index(ORDER_HEADER), header.index(DATE_HEADER)
    rows = []
    for number, row in enumerate(raw[1:], start=2):
        row = list(row) + [None] * (max(order_col, date_col) + 1 - len(row))
        order, value = _cell_text(row[order_col]), _cell_text(row[date_col])
        if order == '' and value == '':
            continue
        if len(rows) >= MAX_ROWS:
            raise BackfillFileError(f'一次最多 {MAX_ROWS} 列，請分批上傳')
        rows.append((number, order, value))
    if not rows:
        raise BackfillFileError('檔案沒有資料列')
    return rows


def _display(value):
    return value.astimezone(BUSINESS_TZ).strftime('%Y-%m-%d %H:%M') if value else ''


def build_preview(tenant, filename, content):
    rows = read_rows(filename, content)
    orders = {
        group.order_number: group for group in ReservationGroup.objects.live().filter(
            client=tenant, order_number__in={order for _, order, _ in rows if order and len(order) <= 40},
        )
    }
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
            item['new_value'] = _display(parsed)
            item['old_value'] = _display(group.original_ordered_at)
            item['group_id'] = group.pk
            if group.original_ordered_at and group.original_ordered_at != parsed:
                item.update(status='overwrite', code='overwrite',
                            message_zh=f'這張訂單已有原始訂購日期 {item["old_value"]}，套用後會被覆蓋為 {item["new_value"]}')
                item['overwrite'] = True
            elif group.original_ordered_at == parsed:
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
    return {'summary': summary, 'rows': results, '_parsed_rows': rows}


class BackfillRefused(ValueError):
    pass


def apply_backfill(tenant, actor, filename, content, *, confirm_overwrite=False):
    """單一 transaction：有任何錯誤列就整批不套用。"""
    with transaction.atomic():
        # 鎖住要改的訂單後再重新驗證，避免預覽到套用之間被改動。
        numbers = [order for _, order, _ in read_rows(filename, content) if order and len(order) <= 40]
        list(ReservationGroup.objects.select_for_update().filter(client=tenant, order_number__in=numbers).values_list('pk', flat=True))
        preview = build_preview(tenant, filename, content)
        summary = preview['summary']
        if summary['errors']:
            raise BackfillRefused(f'有 {summary["errors"]} 列錯誤，整批都沒有套用。請修正檔案後重新預覽。')
        if summary['overwrite'] and not confirm_overwrite:
            raise BackfillRefused(f'有 {summary["overwrite"]} 張訂單會覆蓋既有的原始訂購日期，請勾選確認覆蓋後再套用。')
        changed = 0
        entries = []
        content_type = ContentType.objects.get_for_model(ReservationGroup)
        for row in preview['rows']:
            if row['status'] not in ('ok', 'overwrite'):
                continue
            value = parse_original_ordered_at(row['new_value'])
            ReservationGroup.objects.filter(pk=row['group_id'], client=tenant).update(original_ordered_at=value)
            changed += 1
            entries.append(LogEntry(
                user_id=actor.pk, content_type=content_type, object_id=str(row['group_id']),
                object_repr=f'訂單 {row["order_number"]}', action_flag=CHANGE,
                change_message=f'批次補原始訂購日期：{row["old_value"] or "（空）"} → {row["new_value"]}',
            ))
        LogEntry.objects.bulk_create(entries)
    return {**preview, 'applied': changed}
