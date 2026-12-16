"""Which campus supplies the coaches for a lesson.

Normally the order's campus. A cross-campus move that kept the order on its original campus
leaves the lesson at another campus's resort; the audited move says which campus teaches it.
"""
from Resorts.models import Resorts

from .models import Booking, OrderAmendment

CROSS_CAMPUS_KEY = 'cross_campus'


def lesson_campus_id(group, resort_id, reservation_id=None):
    """Teaching campus of one lesson. Pass `reservation_id`: groups of one order may share a resort."""
    campus_id = group.campus_id
    # Proposed destinations are plain objects without a saved order: their campus is explicit.
    if not campus_id or not resort_id or not getattr(group, 'pk', None):
        return campus_id
    cache = group.__dict__.setdefault('_lesson_campus_cache', {})
    key = (campus_id, resort_id, reservation_id)
    if key not in cache:
        cache[key] = _recorded_campus(group.pk, resort_id, campus_id, reservation_id)
    return cache[key]


def _recorded_campus(group_id, resort_id, campus_id, reservation_id=None):
    snapshots = list(OrderAmendment.all_objects.filter(
        group_id=group_id, before_snapshot__has_key=CROSS_CAMPUS_KEY,
    ).order_by('-pk').values_list('before_snapshot', flat=True))
    if not snapshots or Resorts.objects.filter(pk=resort_id, campuses__pk=campus_id).exists():
        return campus_id
    for snapshot in snapshots:
        for record in snapshot[CROSS_CAMPUS_KEY]:
            if record['target_resort_id'] == resort_id and (
                    reservation_id is None or record.get('reservation_id') in (None, reservation_id)):
                return record['target_campus_id']
    return campus_id


def cross_campus_lessons(client_id):
    """Completed lessons of orders that went through a cross-campus move, for payroll eligibility."""
    return Booking.objects.live().filter(
        reservation__group__client_id=client_id, reservation__status='completed',
        reservation__group_id__in=OrderAmendment.all_objects.filter(
            group__client_id=client_id, before_snapshot__has_key=CROSS_CAMPUS_KEY,
        ).values('group_id'),
    )
