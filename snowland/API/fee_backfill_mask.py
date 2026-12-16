"""Hide a supplemented original designation fee (#242) from staff without order_payments.

The supplement moves money between the course and designation fee; the order total does not change.
Responses are masked after signing, so the signed quote digest still covers the real amounts.
"""
from .admin_permissions import user_has_admin_permission

SPLIT_KEYS = ('course', 'coach', 'original_coach_fee_shift')


def can_view_fee_backfill(user, tenant):
    return bool(user and user_has_admin_permission(user, 'order_payments', tenant))


def backfill_scope(group):
    """(first revision version, reservation ids) of the group's backfills, or None."""
    version, reservation_ids = None, set()
    for row in group.amendments.filter(
        before_snapshot__has_key='original_coach_fee_backfills',
    ).select_related('revision'):
        version = row.revision.version if version is None else min(version, row.revision.version)
        reservation_ids.update(entry.get('reservation_id') for entry in row.before_snapshot['original_coach_fee_backfills'])
    return None if version is None else (version, reservation_ids)


def hide_lesson_split(fee_snapshot):
    if not isinstance(fee_snapshot, dict):
        return fee_snapshot
    return {key: value for key, value in fee_snapshot.items() if key not in SPLIT_KEYS}


def mask_quote(quote, group):
    scope = backfill_scope(group)
    for item in quote['items']:
        if 'original_coach_fee' not in item and not (scope and item['reservation_id'] in scope[1]):
            continue
        item.pop('original_coach_fee', None)
        item.update(course_fee=None, coach_fee=None, coach_fee_change=None)
        item['courses'] = [
            {**course, 'fee_snapshot': hide_lesson_split(course['fee_snapshot'])} if 'fee_snapshot' in course else course
            for course in item['courses']
        ]
    return quote


def mask_snapshot(snapshot, version, scope):
    if not scope or version < scope[0] or 'reservations' not in snapshot:
        return snapshot
    reservations = []
    for item in snapshot['reservations']:
        if item.get('id') in scope[1]:
            item = {**item, 'course_fee': None, 'coach_fee': None, 'bookings': [
                {**lesson, 'fee_snapshot': hide_lesson_split(lesson.get('fee_snapshot'))}
                for lesson in item.get('bookings', [])]}
        reservations.append(item)
    return {**snapshot, 'reservations': reservations}
