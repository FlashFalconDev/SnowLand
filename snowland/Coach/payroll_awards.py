"""One-time reservation awards and the date shown on a newly awarded line."""

from datetime import timedelta

from django.db.models import Max, Min

from booking.models import Booking

from .models import PayrollLine


AWARD_TYPES = ('specified', 'assistance')
PUBLISHED_STATUSES = ('review', 'confirmed', 'paid')
DUPLICATE_AWARD = '這筆指定費或裝備協助已由其他薪資單送出，請重新計算草稿。'


def published_reservation_awards(tenant_id, reservation_ids):
    if not reservation_ids:
        return set()
    return set(PayrollLine.all_objects.filter(
        booking__reservation_id__in=reservation_ids, line_type__in=AWARD_TYPES, total_amount__gt=0,
        is_deleted=False, statement__is_deleted=False, statement__coach__client_id=tenant_id,
        statement__status__in=PUBLISHED_STATUSES,
    ).exclude(metadata__has_key='charge_key').values_list('booking__reservation_id', 'line_type'))


def validate_reservation_awards(statement):
    awards = list(statement.lines.filter(line_type__in=AWARD_TYPES, booking__isnull=False, total_amount__gt=0)
                  .exclude(metadata__has_key='charge_key').values_list('booking__reservation_id', 'line_type'))
    if len(set(awards)) != len(awards) or published_reservation_awards(
            statement.coach.client_id, {reservation_id for reservation_id, _ in awards}).intersection(awards):
        raise ValueError(DUPLICATE_AWARD)


def cross_month_reservations(reservation_ids):
    if not reservation_ids:
        return set()
    spans = (Booking.objects.live().filter(reservation_id__in=reservation_ids).order_by().values('reservation_id')
             .annotate(first=Min('date'), last=Max('date')).values_list('reservation_id', 'first', 'last'))
    return {reservation_id for reservation_id, first, last in spans if (first.year, first.month) != (last.year, last.month)}


def award_line_details(booking, kind, *, dated, service_lesson_date=None, assistance_slot=None):
    description = '指定教練費' if kind == 'specified' else '裝備協助'
    if not dated:
        return description, {}

    service_date = service_lesson_date or booking.date
    if kind == 'assistance' and assistance_slot and assistance_slot.day_type == 'previous_day':
        service_date -= timedelta(days=1)
    return f'{description}（{service_date.isoformat()}）', {
        'lesson_date': booking.date.isoformat(), 'service_date': service_date.isoformat(),
    }
