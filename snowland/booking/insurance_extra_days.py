"""Extra insured days an insurance officer adds between an order's first and last class day."""
from collections import defaultdict
from datetime import timedelta

from django.utils import timezone

from .insurance_cutoff import insurance_cutoff_date, with_insurance_history
from .insurance_eligibility import insurance_submission_locked
from .models import Booking, InsuranceExtraDay, MemberDetail


OUTSIDE_NOTE = '超出目前上課期間，請核對'
OVERLAP_NOTE = '與目前上課日重疊，請核對'
NO_CLASS_NOTE = '已無有效課日，請核對'
CUTOFF_MESSAGE = '加保日期距今天須多於收件要求的提前天數（台北時間）'
LOCKED_MESSAGE = '此訂單已有送件、投保或保費紀錄，加保日不可新增或取消，請與保險及財務核對'


class ExtraDayError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def order_class_dates(order_ids):
    """Whole-order class days from live sessions of course groups that are not cancelled."""
    dates = defaultdict(set)
    for order_id, day in Booking.objects.live().filter(reservation__group_id__in=order_ids).exclude(
        reservation__status__in=['cancelled', 'deleted'],
    ).values_list('reservation__group_id', 'date'):
        dates[order_id].add(day)
    return dates


def extra_days_by_order(order_ids, class_dates=None):
    """Active extra days per order. Course changes never hide a recorded day; they add a note to it."""
    if class_dates is None:
        class_dates = order_class_dates(order_ids)
    result = defaultdict(list)
    for order_id, day in InsuranceExtraDay.objects.filter(
        group_id__in=order_ids, removed_at__isnull=True,
    ).order_by('date', 'pk').values_list('group_id', 'date'):
        days = class_dates.get(order_id)
        if not days:
            note = NO_CLASS_NOTE
        elif day in days:
            note = OVERLAP_NOTE
        else:
            note = '' if min(days) < day < max(days) else OUTSIDE_NOTE
        result[order_id].append({'date': day.isoformat(), 'note': note})
    return result


def record_extra_days(extras, own_dates, order_dates):
    """A cancelled course group shows no extra days unless the whole order has no class day left."""
    return extras if own_dates or not order_dates else []


def addable_days(days, cutoff):
    """Gap days strictly inside the class period that are still after the intake cutoff."""
    if not days:
        return []
    first, last = min(days), max(days)
    return [first + timedelta(days=offset) for offset in range(1, (last - first).days)
            if first + timedelta(days=offset) not in days and first + timedelta(days=offset) > cutoff]


def locked_order_ids(order_ids):
    """Orders with any learner row that was submitted, insured or charged, including withdrawn rows."""
    members = with_insurance_history(MemberDetail.all_objects.filter(
        reservation__group_id__in=order_ids,
    )).select_related('reservation__group')
    return {member.reservation.group_id for member in members if insurance_submission_locked(member)}


def set_extra_day(group, day, selected, actor):
    """Add or remove one day. The caller holds the tenant and order locks. Repeats change nothing."""
    current = InsuranceExtraDay.objects.filter(group=group, date=day, removed_at__isnull=True)
    if current.exists() == selected:
        return False
    if locked_order_ids([group.pk]):
        raise ExtraDayError(LOCKED_MESSAGE, 409)
    if not selected:
        current.update(removed_at=timezone.now(), removed_by=actor)
        return True
    days = order_class_dates([group.pk]).get(group.pk, set())
    if not days or not min(days) < day < max(days):
        raise ExtraDayError('加保日必須介於此訂單第一個與最後一個上課日之間')
    if day in days:
        raise ExtraDayError('這天已是上課日，不需另外加保')
    if day <= insurance_cutoff_date(group.client):
        raise ExtraDayError(CUTOFF_MESSAGE)
    InsuranceExtraDay.objects.create(group=group, date=day, created_by=actor)
    return True
