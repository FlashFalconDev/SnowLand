"""Season-wide coach fairness, shared by every automatic scheduling path.

Order applied after the hard filters (Lily 12/10, approved by 小陌):
1. Season hours divided by ``Coach.hour_ratio``. Coaches within the tenant's band
   (default 2 h) of the lowest candidate count as tied. A coach above the band
   loses to any coach inside it, which is also the only case in which an order's
   continuity coach is replaced.
2. Snowboard share target (soft, only between tied coaches).
3. The existing tie-breakers: weekly load, 接課順序, 分派權重, pk.

Season minutes use the coach workload report's counting rules
(``API.coach_workload.counted_lessons_q``) for the whole tenant, past and future,
within the season that contains the lesson date. Lessons in the current run are
excluded, except customer-designated ones, which always count for their coach.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db.models import Q

from API.coach_workload import (
    _SLOT_FIELDS, add_workload_slot, counted_lessons_q, latest_payment_status, slot_discipline, slot_seconds,
)
from Client.tenant_settings import scheduler_fairness_settings

from .models import Booking
from .order_testing import exclude_test_orders

COUNTED_STATUSES = ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation', 'completed', 'form_filled')
ZERO = Decimal(0)
TIED = (ZERO, ZERO)


def season_bounds(day, settings):
    """Return (first, last) of the season containing ``day``, or None outside every season."""
    start, end = settings.season_start, settings.season_end
    month_day = (day.month, day.day)
    if start <= end:
        if start <= month_day <= end:
            return date(day.year, *start), date(day.year, *end)
        return None
    # The season crosses New Year, e.g. 11-01 → 04-30.
    if month_day >= start:
        return date(day.year, *start), date(day.year + 1, *end)
    if month_day <= end:
        return date(day.year - 1, *start), date(day.year, *end)
    return None


def display_season(today, settings):
    """The season containing ``today``, else the next one (for pre-season reports)."""
    bounds = season_bounds(today, settings)
    if bounds:
        return bounds
    for year in (today.year, today.year + 1):
        first = date(year, *settings.season_start)
        if first > today:
            return season_bounds(first, settings)
    return None


def _ratio(coach):
    ratio = getattr(coach, 'hour_ratio', None)
    return ratio if ratio is not None and ratio > 0 else Decimal(1)


class SeasonFairness:
    """Season minutes per coach plus the lessons being scheduled in this run."""

    def __init__(self, settings=None, seasons=()):
        self.settings = settings
        self.band = Decimal(settings.band_minutes) if settings else ZERO
        self.seasons = dict(seasons)  # season start -> season end
        self.minutes = defaultdict(int)  # (coach_id, season start) -> minutes
        self.discipline_minutes = defaultdict(int)  # (coach_id, season start, discipline) -> minutes
        self.run_lessons = {}  # booking id -> (minutes, discipline)

    def season_for(self, bookings):
        if not self.settings or not bookings:
            return None
        bounds = season_bounds(min(booking.date for booking in bookings), self.settings)
        return bounds[0] if bounds and bounds[0] in self.seasons else None

    def adjusted_minutes(self, coach, season):
        return Decimal(self.minutes[coach.pk, season]) / _ratio(coach)

    def rank(self, coaches, bookings):
        """{coach_id: (band excess, discipline penalty)}; (0, 0) means tied with the best candidate."""
        season = self.season_for(bookings)
        if season is None or not coaches:
            return {coach.pk: TIED for coach in coaches}
        adjusted = {coach.pk: self.adjusted_minutes(coach, season) for coach in coaches}
        lowest = min(adjusted.values())
        added = defaultdict(int)
        for booking in bookings:
            minutes, discipline = self.run_lessons.get(booking.pk, (0, 'unknown'))
            if discipline != 'unknown':
                added[discipline] += minutes
        ranks = {}
        for coach in coaches:
            excess = adjusted[coach.pk] - lowest
            ranks[coach.pk] = (
                ZERO if excess <= self.band else excess,
                self._discipline_penalty(coach, season, added),
            )
        return ranks

    def _discipline_penalty(self, coach, season, added):
        target = getattr(coach, 'snowboard_share_pct', None)
        if target is None or not added:
            return ZERO
        target = Decimal(target) / 100
        current = {name: self.discipline_minutes[coach.pk, season, name] for name in ('snowboard', 'ski')}
        total = sum(current.values()) + sum(added.values())
        penalty = ZERO
        for name, goal in (('snowboard', target), ('ski', 1 - target)):
            if added.get(name):
                share = Decimal(current[name] + added[name]) / total
                penalty += max(ZERO, share - goal)
        return penalty


def load_season_fairness(tenant_id, coach_ids, bookings_by_reservation, *, designated_ids=(), seasons=None):
    """One aggregate query for the season minutes of ``coach_ids`` and the run's own lessons.

    ``bookings_by_reservation`` maps every reservation in this run to its bookings.
    Their current rows are excluded from the totals, except reservations listed in
    ``designated_ids`` (客人指定), which always count for their coach. ``seasons``
    ({start: end}) overrides the seasons of the run's lesson dates, for reports.
    """
    if tenant_id is None:
        return SeasonFairness()
    settings = scheduler_fairness_settings(tenant_id)
    if seasons is None:
        days = {booking.date for bookings in bookings_by_reservation.values() for booking in bookings}
        seasons = dict(filter(None, (season_bounds(day, settings) for day in days)))
    fairness = SeasonFairness(settings, seasons)
    run_ids = set(bookings_by_reservation)
    if not seasons:
        return fairness
    in_season = Q(date__in=[])
    for first, last in seasons.items():
        in_season |= Q(date__range=(first, last))
    designated = set(designated_ids) & run_ids
    counted = (
        in_season & counted_lessons_q(COUNTED_STATUSES)
        & Q(reservation__preferred_coach_id__in=set(coach_ids), reservation__preferred_coach__client_id=tenant_id)
        & ~Q(reservation_id__in=run_ids)
    )
    rows = exclude_test_orders(Booking.objects.live(), 'reservation__group').alias(
        payment_status=latest_payment_status(),
    ).filter(
        counted | Q(reservation_id__in=run_ids),
        reservation__group__client_id=tenant_id,
    ).order_by('pk').values_list(*_SLOT_FIELDS, 'reservation_id')
    fields = _SLOT_FIELDS + ('reservation_id',)
    slots = defaultdict(dict)
    for values in rows.iterator():
        row = dict(zip(fields, values))
        seconds = slot_seconds(row)
        if seconds <= 0:
            continue
        if row['reservation_id'] in run_ids:
            fairness.run_lessons[row['pk']] = (seconds // 60, slot_discipline(row))
            if row['reservation_id'] not in designated or not row['reservation__preferred_coach_id']:
                continue
        add_workload_slot(slots[row['reservation__preferred_coach_id']], row)
    for coach_id, coach_slots in slots.items():
        for slot in coach_slots.values():
            bounds = season_bounds(slot['row']['date'], settings)
            if not bounds or bounds[0] not in seasons:
                continue
            minutes = slot['seconds'] // 60
            fairness.minutes[coach_id, bounds[0]] += minutes
            if slot['discipline'] != 'unknown':
                fairness.discipline_minutes[coach_id, bounds[0], slot['discipline']] += minutes
    return fairness
