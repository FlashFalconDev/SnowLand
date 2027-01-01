"""Resolve booking wall times for lesson operations, independently of billing."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return school_default


def course_timezone(reservation, places=None):
    group = reservation.group
    school_default = TOKYO if group.client.internal_code == 'snowland' else TAIPEI
    if places is None:
        places = course_timezone_settings(group.client_id)
    return (
        _place_timezone(places, 'resorts', reservation.resort_id, school_default)
        or _place_timezone(places, 'campuses', group.campus_id, school_default)
        or school_default
    )


def lesson_starts_at(booking, course_zone):
    return datetime.combine(booking.date, booking.start_time, course_zone).astimezone(timezone.utc)


def lesson_ends_at(booking, course_zone):
    return datetime.combine(booking.date, booking.end_time, course_zone).astimezone(timezone.utc)
