from datetime import date, datetime, timedelta

from django.db.models import Count, Exists, IntegerField, OuterRef, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from booking.models import Booking, Payment, Reservation
from booking.order_dates import BUSINESS_TZ, effective_date_range, effective_period
from booking.order_testing import exclude_test_orders
from .dashboard_reports import csv_report, xlsx_report

PAYMENT_STATUS_LABELS = dict(Payment.STATUS_CHOICES)
INACTIVE_RESERVATION = ('cancelled', 'deleted')


def order_date_range(params, *, required=False):
    basis = params.get('date_basis', 'created')
    if basis not in ('created', 'lesson'):
        raise ValidationError({'msg': '日期依據須為下單日期或上課日期'})
    values = [params.get(key, '') for key in ('start', 'end')]
    if not required and not any(values):
        return basis, None
    if not all(values):
        raise ValidationError({'msg': '請同時填寫開始與結束日期'})
    try:
        start, end = map(date.fromisoformat, values)
        if [start.isoformat(), end.isoformat()] != values:
            raise ValueError
    except ValueError as exc:
        raise ValidationError({'msg': '請填寫有效的開始與結束日期（YYYY-MM-DD）'}) from exc
    if not 0 <= (end - start).days <= 365:
        raise ValidationError({'msg': '請選擇最多 366 天的有效日期區間'})

    return basis, (start, end)


def filter_orders_by_date(queryset, basis, date_range, *, unassigned_coach=False, visible_lesson_range=None):
    if date_range and basis == 'created':
        queryset = effective_date_range(queryset, *date_range)
    lesson_range = date_range if basis == 'lesson' else None
    if lesson_range or unassigned_coach:
        matching = Booking.objects.live().filter(
            reservation__group_id=OuterRef('pk'),
        ).exclude(reservation__status__in=['cancelled', 'deleted'])
        if lesson_range:
            matching = matching.filter(date__range=lesson_range)
        if visible_lesson_range:
            matching = matching.filter(date__range=visible_lesson_range)
        if unassigned_coach:
            matching = matching.filter(reservation__preferred_coach__isnull=True)
        queryset = queryset.filter(Exists(matching))
    return queryset


def _contact_name(contact):
    name = contact.get('name') if isinstance(contact, dict) else None
    return name.strip() if isinstance(name, str) else ''


def _booking_contact_name(group, payment):
    payload = payment.DataJSON if payment and isinstance(payment.DataJSON, dict) else {}
    return (
        _contact_name(group.booking_contact)
        or _contact_name(payload.get('contact'))
        or (group.user.get_full_name() if group.user else '')
    )


def _lesson_hours(lesson):
    if lesson.start_time is None or lesson.end_time is None:
        return ''
    duration = datetime.combine(lesson.date, lesson.end_time) - datetime.combine(lesson.date, lesson.start_time)
    hours = duration.total_seconds() / 3600
    return f'{hours:.2f}'.rstrip('0').rstrip('.') if hours > 0 else ''


def export_orders(queryset, params):
    include_test = params.get('include_test') == '1'
    if not include_test:
        queryset = exclude_test_orders(queryset)
    direction = params.get('sort', 'asc')
    if direction not in ('asc', 'desc'):
        raise ValidationError({'msg': '排序方式不正確'})
    basis, date_range = order_date_range(params, required=True)
    start, end = date_range
    queryset = filter_orders_by_date(queryset, basis, date_range)

    rows = []
    for group in queryset.iterator(chunk_size=100):
        created = group.effective_ordered_at.astimezone(BUSINESS_TZ).isoformat(timespec='minutes')
        prefix = (group.order_number or str(group.pk), created, group.campus.name if group.campus else '')
        payment = group.latest_live_payment()
        posted_date = payment.bank_posted_date.isoformat() if payment and payment.bank_posted_date else ''
        contact_name = _booking_contact_name(group, payment)
        amount = sum(r.payment_amount or 0 for r in group.reservations.live().all() if r.status not in INACTIVE_RESERVATION)
        pay_status = PAYMENT_STATUS_LABELS.get(payment.status, payment.status) if payment else '無付款紀錄'
        test_column = ('是' if group.is_test else '否',) if include_test else ()
        sessions = [
            (reservation, lesson)
            for reservation in group.reservations.live().all()
            if reservation.status not in ('cancelled', 'deleted')
            for lesson in reservation.bookings.live().all()
            if basis == 'created' or start <= lesson.date <= end
        ]
        if not sessions and basis == 'created':
            rows.append((*prefix, '', '', '', '', '', posted_date, *test_column, contact_name, '', '', amount, pay_status))
        for reservation, lesson in sessions:
            resort = reservation.resort.display_name if reservation.resort else ''
            coach = reservation.preferred_coach
            coach_name = (
                coach.name if coach and coach.client_id == group.client_id
                and reservation.status != 'pending_coach_confirmation' else ''
            )
            rows.append((
                *prefix, lesson.date.isoformat(),
                lesson.start_time.isoformat(timespec='minutes') if lesson.start_time else '',
                lesson.end_time.isoformat(timespec='minutes') if lesson.end_time else '',
                resort, lesson.course_name, posted_date, *test_column,
                contact_name, coach_name, _lesson_hours(lesson), amount, pay_status,
            ))
        if len(rows) > 20000:
            raise ValidationError({'msg': '匯出超過 20,000 列，請縮小日期區間'})

    sort_columns = (1, 3, 4, 0) if basis == 'created' else (3, 4, 1, 0)
    rows.sort(key=lambda row: tuple(row[column] for column in sort_columns), reverse=direction == 'desc')
    header = ('訂單編號', '下單時間', '校區', '上課日期', '開始時間', '結束時間', '雪場', '課程', '入帳日期')
    if include_test:
        header += ('測試訂單',)
    header += ('訂課人', '上課教練', '上課時數', '訂單金額', '付款狀態')
    file_format = params.get('export', 'csv')
    if file_format not in ('csv', 'xlsx'):
        raise ValidationError({'msg': '檔案格式須為 csv 或 xlsx'})
    filename = f'SnowLand-orders-{start}-{end}.{file_format}'
    if file_format == 'xlsx':
        return xlsx_report([header, *rows], filename, sheet_title='訂單匯出')
    return csv_report([header, *rows], filename)


def monthly_report_range(params):
    values = [params.get(key, '') for key in ('start', 'end')]
    if not all(values):
        raise ValidationError({'msg': '請同時填寫開始與結束日期'})
    try:
        start, end = map(date.fromisoformat, values)
        if [start.isoformat(), end.isoformat()] != values:
            raise ValueError
    except ValueError as exc:
        raise ValidationError({'msg': '請填寫有效的開始與結束日期（YYYY-MM-DD）'}) from exc
    granularity = params.get('granularity', 'month')
    if granularity not in ('month', 'day'):
        raise ValidationError({'msg': '統計單位須為按月或按日'})
    days = (end - start).days
    if days < 0:
        raise ValidationError({'msg': '結束日期不可早於開始日期'})
    if granularity == 'day' and days > 365:
        raise ValidationError({'msg': '按日統計最多 366 天，請縮小區間或改按月'})
    if granularity == 'month' and days > 365 * 5:
        raise ValidationError({'msg': '按月統計最多 5 年，請縮小區間'})
    return start, end, granularity


def _periods(start, end, granularity):
    if granularity == 'day':
        return [start + timedelta(days=i) for i in range((end - start).days + 1)]
    out, current = [], start.replace(day=1)
    while current <= end:
        out.append(current)
        current = (current.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def monthly_report(queryset, params):
    """依有效訂購日期（original_ordered_at 優先，否則 created_at，台北時區）彙總，只在資料庫端分組。

    只計仍有有效課程的訂單；金額與人數取有效預約（排除取消／刪除）加總。沒有訂單的期間補 0。
    """
    if params.get('include_test') != '1':
        queryset = exclude_test_orders(queryset)
    start, end, granularity = monthly_report_range(params)
    active = Reservation.objects.live().filter(group_id=OuterRef('pk')).exclude(status__in=INACTIVE_RESERVATION)

    def total(field):
        return Coalesce(Subquery(
            active.order_by().values('group_id').annotate(total=Sum(field)).values('total'),
            output_field=IntegerField(),
        ), 0)

    rows = (
        effective_date_range(queryset.order_by(), start, end)
        .filter(Exists(active))
        .annotate(period=effective_period(granularity), order_amount=total('payment_amount'),
                  order_people=total('number_of_people'))
        .values('period')
        .annotate(orders=Count('pk'), participants=Sum('order_people'), amount=Sum('order_amount'))
    )
    found = {(row['period'].date() if hasattr(row['period'], 'date') else row['period']): row for row in rows}
    data = []
    for period in _periods(start, end, granularity):
        row = found.get(period, {})
        data.append({
            'period': period.isoformat(), 'label': f'{period:%Y-%m}' if granularity == 'month' else period.isoformat(),
            'orders': row.get('orders', 0), 'participants': row.get('participants') or 0, 'amount': row.get('amount') or 0,
        })
    totals = {key: sum(row[key] for row in data) for key in ('orders', 'participants', 'amount')}
    return {'start': start.isoformat(), 'end': end.isoformat(), 'granularity': granularity, 'rows': data, 'totals': totals}


def monthly_report_xlsx(report):
    unit = '月份' if report['granularity'] == 'month' else '日期'
    rows = [[unit, '訂單數', '訂課人數', '訂單金額']]
    rows.extend([row['label'], row['orders'], row['participants'], row['amount']] for row in report['rows'])
    rows.append(['合計', *(report['totals'][key] for key in ('orders', 'participants', 'amount'))])
    kind = 'monthly' if report['granularity'] == 'month' else 'daily'
    return xlsx_report(rows, f'SnowLand-order-{kind}-{report["start"]}-{report["end"]}.xlsx', sheet_title='訂課月報')
