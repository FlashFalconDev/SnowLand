"""Resolve booking wall times for lesson operations, independently of billing."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Q
from django.utils import timezone as django_timezone

from Client.models import ModuleSetting

from .schedule_publication import TAIPEI


TOKYO = ZoneInfo('Asia/Tokyo')


def course_timezone_settings(client_id):
    """Read optional per-resort and per-campus IANA zones keyed by ID."""
    config = ModuleSetting.objects.filter(
        client_id=client_id, module__module_sid='booking', module__is_active=True, is_active=True,
    ).values_list('settings', flat=True).first()
    places = config.get('course_timezones') if isinstance(config, dict) else None
    return places if isinstance(places, dict) else {}


def _place_timezone(places, scope, place_id, school_default):
    by_id = places.get(scope)
    key = str(place_id)
    if place_id is None or not isinstance(by_id, dict) or key not in by_id:
        return None
    name = by_id[key]
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (OSError, ValueError, ZoneInfoNotFoundError):
            pass
    return school_default


def _school_timezone(client):
    return TOKYO if client.internal_code == 'snowland' else TAIPEI


def _course_timezone(school_default, resort_id, campus_id, places):
    return (
        _place_timezone(places, 'resorts', resort_id, school_default)
        or _place_timezone(places, 'campuses', campus_id, school_default)
        or school_default
    )


def course_timezone(reservation, places=None):
    group = reservation.group
    if places is None:
        places = course_timezone_settings(group.client_id)
    return _course_timezone(_school_timezone(group.client), reservation.resort_id, group.campus_id, places)


def ended_sessions(queryset, client, *, booking_prefix=''):
    """Filter scoped lessons and assessments by the same instants as course completion."""
    instant = django_timezone.now().astimezone(timezone.utc)
    default = _school_timezone(client)
    places = course_timezone_settings(client.pk)
    date_field = f'{booking_prefix}date'
    time_field = f'{booking_prefix}end_time'
    if not places:
        local = instant.astimezone(default)
        return queryset.filter(
            Q(**{f'{date_field}__lt': local.date()})
            | Q(**{date_field: local.date(), f'{time_field}__lte': local.time()}),
        )

    # Only the three dates around the UTC date can straddle now. Compare real
    # instants within this window, including repeated or skipped DST hours.
    first = instant.date() - timedelta(days=1)
    last = instant.date() + timedelta(days=1)
    booking_id = f'{booking_prefix}pk'
    nearby = queryset.filter(**{f'{date_field}__range': (first, last)}).order_by().values_list(
        booking_id, date_field, time_field,
        f'{booking_prefix}reservation__resort_id', f'{booking_prefix}reservation__group__campus_id',
    ).distinct()
    ended_ids = [
        pk for pk, day, end_time, resort_id, campus_id in nearby
        if _lesson_instant(day, end_time, _course_timezone(default, resort_id, campus_id, places)) <= instant
    ]
    return queryset.filter(Q(**{f'{date_field}__lt': first}) | Q(**{f'{booking_id}__in': ended_ids}))


def _lesson_instant(day, wall_time, course_zone):
    return datetime.combine(day, wall_time, course_zone).astimezone(timezone.utc)


def lesson_starts_at(booking, course_zone):
    return _lesson_instant(booking.date, booking.start_time, course_zone)


def lesson_ends_at(booking, course_zone):
    return _lesson_instant(booking.date, booking.end_time, course_zone)
