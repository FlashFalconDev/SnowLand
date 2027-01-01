"""Resolve booking wall times for lesson operations, independently of billing."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from Client.models import ModuleSetting

from .schedule_publication import TAIPEI


TOKYO = ZoneInfo('Asia/Tokyo')
# These SnowLand booking names identify Japanese ski areas. A bare
# "canmore" is ambiguous with Alberta and needs a confirmed venue setting.
SNOWLAND_JAPAN_RESORTS = frozenset({
    'asahikawasantapresentpark', 'asari', 'canmoreskivillage', 'furano', 'kamui',
    'kiroro', 'mtracey', 'nisekoannupuri', 'onze', 'pippu', 'rusutsu', 'sahoro',
    'sapporokokusai', 'teine', 'tomamu', 'hoshinoresorttomamu', 'kamuiskilinks',
    '二世谷安努普利', '佐幌', '夕張', '富良野', '手稻', '星野度假村', '札幌國際', '留壽都', '神居', '喜樂樂',
})


def course_timezone_settings(client_id):
    """Read optional per-resort and per-campus IANA zones keyed by ID."""
    config = ModuleSetting.objects.filter(
        client_id=client_id, module__module_sid='booking', module__is_active=True, is_active=True,
    ).values_list('settings', flat=True).first()
    places = config.get('course_timezones') if isinstance(config, dict) else None
    return places if isinstance(places, dict) else {}


def _place_timezone(places, scope, place_id):
    by_id = places.get(scope)
    name = by_id.get(str(place_id)) if place_id and isinstance(by_id, dict) else None
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return None


def course_timezone(reservation, places=None):
    group = reservation.group
    if places is None:
        places = course_timezone_settings(group.client_id)
    configured = (
        _place_timezone(places, 'resorts', reservation.resort_id)
        or _place_timezone(places, 'campuses', group.campus_id)
    )
    if configured is not None:
        return configured
    if group.client.internal_code == 'snowland' and reservation.resort_id:
        name = ''.join(ch for ch in reservation.resort.name.casefold() if ch.isalnum())
        if name in SNOWLAND_JAPAN_RESORTS:
            return TOKYO
    return TAIPEI


def lesson_starts_at(booking, course_zone):
    return datetime.combine(booking.date, booking.start_time, course_zone).astimezone(timezone.utc)


def lesson_ends_at(booking, course_zone):
    return datetime.combine(booking.date, booking.end_time, course_zone).astimezone(timezone.utc)
