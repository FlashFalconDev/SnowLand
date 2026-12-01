from datetime import date

from django.db.models import Exists, OuterRef
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from booking.models import Booking
from booking.order_testing import exclude_test_orders
from .dashboard_reports import csv_report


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
        queryset = queryset.filter(created_at__date__range=date_range)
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
        created = timezone.localtime(group.created_at).isoformat(timespec='minutes')
        prefix = (group.order_number or str(group.pk), created, group.campus.name if group.campus else '')
        payment = group.latest_live_payment()
        posted_date = payment.bank_posted_date.isoformat() if payment and payment.bank_posted_date else ''
        test_column = ('是' if group.is_test else '否',) if include_test else ()
        sessions = [
            (resort, lesson)
            for reservation in group.reservations.live().all()
            if reservation.status not in ('cancelled', 'deleted')
            for resort in [reservation.resort.display_name if reservation.resort else '']
            for lesson in reservation.bookings.live().all()
            if basis == 'created' or start <= lesson.date <= end
        ]
        if not sessions and basis == 'created':
            rows.append((*prefix, '', '', '', '', '', posted_date, *test_column))
        for resort, lesson in sessions:
            rows.append((*prefix, lesson.date.isoformat(), lesson.start_time.isoformat(timespec='minutes'),
                         lesson.end_time.isoformat(timespec='minutes'), resort, lesson.course_name, posted_date, *test_column))
        if len(rows) > 20000:
            raise ValidationError({'msg': '匯出超過 20,000 列，請縮小日期區間'})

    sort_columns = (1, 3, 4, 0) if basis == 'created' else (3, 4, 1, 0)
    rows.sort(key=lambda row: tuple(row[column] for column in sort_columns), reverse=direction == 'desc')
    header = ('訂單編號', '下單時間', '校區', '上課日期', '開始時間', '結束時間', '雪場', '課程', '入帳日期')
    if include_test:
        header += ('測試訂單',)
    return csv_report([header, *rows], f'SnowLand-orders-{start}-{end}.csv')
