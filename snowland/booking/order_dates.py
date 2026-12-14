"""有效訂購日期：客人實際下單的時間。

ReservationGroup.created_at 是系統建單時間（匯入舊單時會變成匯入當天）。
補了 original_ordered_at 的訂單用它，沒補的沿用 created_at。
所有「依訂購日期篩選／分組／顯示」都經過這裡，不要各自再寫一份。
"""
import datetime as dt
import re
from unicodedata import normalize
from zoneinfo import ZoneInfo

from django.db.models import DateTimeField, ExpressionWrapper, F
from django.db.models.functions import Coalesce, TruncDate, TruncMonth

BUSINESS_TZ = ZoneInfo('Asia/Taipei')

# DB 層：有原始訂購日期用它，否則用 created_at。
EFFECTIVE_ORDERED_AT = Coalesce('original_ordered_at', 'created_at', output_field=DateTimeField())


# 從預約（Reservation）端取所屬訂單的有效訂購日期。
EFFECTIVE_ORDERED_AT_VIA_GROUP = Coalesce('group__original_ordered_at', 'group__created_at', output_field=DateTimeField())


def with_effective_ordered_at(queryset):
    return queryset.annotate(effective_ordered_at_value=EFFECTIVE_ORDERED_AT)


def effective_date_range(queryset, start, end):
    """依有效訂購日期（台北日曆日）篩選，start／end 含當天。"""
    first = dt.datetime.combine(start, dt.time.min, tzinfo=BUSINESS_TZ)
    after = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min, tzinfo=BUSINESS_TZ)
    return with_effective_ordered_at(queryset).filter(
        effective_ordered_at_value__gte=first, effective_ordered_at_value__lt=after,
    )


BUSINESS_UTC_OFFSET = dt.timedelta(hours=8)  # Asia/Taipei 固定 UTC+8、沒有日光節約時間


def effective_period(granularity):
    """分組用的 DB 運算式（台北時區的月或日）。

    不用具名時區（Trunc(tzinfo=Asia/Taipei)）：MySQL 沒載入 time_zone 表時，
    CONVERT_TZ 具名時區會回傳 NULL，整份報表歸零。改成先加固定 +8 小時，再用 UTC 截斷，
    SQLite／MySQL／PostgreSQL 行為一致。
    """
    trunc = TruncMonth if granularity == 'month' else TruncDate
    shifted = ExpressionWrapper(F('effective_ordered_at_value') + BUSINESS_UTC_OFFSET, output_field=DateTimeField())
    return trunc(shifted, tzinfo=dt.timezone.utc)


_DATE = re.compile(r'([0-9]{4})([-/])([0-9]{1,2})\2([0-9]{1,2})(?:[ T]+([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?)?')


def parse_original_ordered_at(value):
    """解析 Excel／CSV 的原始訂購日期，回傳台北時區 aware datetime；格式不對丟 ValueError。

    接受 YYYY-MM-DD、YYYY/MM/DD，可選帶 HH:MM（或 HH:MM:SS）；只有日期時視為當天 00:00。
    """
    bad = ValueError('日期格式錯誤，請填 YYYY-MM-DD 或 YYYY/MM/DD（可加時間，例如 2026-03-05 14:30）')
    if isinstance(value, dt.datetime):
        parsed = value.replace(tzinfo=BUSINESS_TZ) if value.tzinfo is None else value.astimezone(BUSINESS_TZ)
        return parsed.replace(microsecond=0)
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min, tzinfo=BUSINESS_TZ)
    if not isinstance(value, str):
        raise bad
    match = _DATE.fullmatch(normalize('NFKC', value).strip())
    if not match:
        raise bad
    year, _, month, day, hour, minute, second = match.groups()
    try:
        return dt.datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0),
                           tzinfo=BUSINESS_TZ)
    except ValueError:
        raise bad from None
