"""Hide a supplemented original designation fee (#242) from staff without order_payments.

The supplement moves money between the course and designation fee; the order total does not change.
Responses are masked after signing, so the signed quote digest still covers the real amounts.
"""
from .admin_permissions import user_has_admin_permission

SPLIT_KEYS = ('course', 'coach', 'original_coach_fee_shift')
# Quote item inputs of the itemised breakdown that expose the course/designation split.
ITEM_SPLIT_KEYS = ('previous_fees', 'kept_coach_shift', 'previous_known_coach_fee', 'known_coach_fee',
                   'course_fee', 'coach_fee', 'coach_fee_change', 'original_coach_fee')
MERGED_ROW = ('course_coach', '課程費＋指定費（含攝影）')


def can_view_fee_backfill(user, tenant):
    return bool(user and user_has_admin_permission(user, 'order_payments', tenant))


def backfill_scope(group):
    """(first revision version, reservation ids, booking ids) of the group's backfills, or None."""
    version, reservation_ids, booking_ids = None, set(), set()
    for row in group.amendments.filter(
        before_snapshot__has_key='original_coach_fee_backfills',
    ).select_related('revision'):
        version = row.revision.version if version is None else min(version, row.revision.version)
        for entry in row.before_snapshot['original_coach_fee_backfills']:
            reservation_ids.add(entry.get('reservation_id'))
            booking_ids.update(lesson.get('booking_id') for lesson in entry.get('lessons', []))
    return None if version is None else (version, reservation_ids, booking_ids)


def is_backfilled(scope, reservation_id, booking_ids=()):
    # Booking ids follow a backfilled lesson into a merged or split reservation.
    return bool(scope) and (reservation_id in scope[1] or not scope[2].isdisjoint(booking_ids))


def hide_lesson_split(fee_snapshot):
    if not isinstance(fee_snapshot, dict):
        return fee_snapshot
    return {key: value for key, value in fee_snapshot.items() if key not in SPLIT_KEYS}


def mask_quote(quote, group):
    scope = backfill_scope(group)
    masked = bool(scope)
    for item in quote['items']:
        # A backfilled lesson merged into another group no longer shows up as an item, so once the order has any
        # backfill on record every item (and the breakdown) is masked.
        if 'original_coach_fee' not in item and not scope:
            continue
        masked = True
        for key in ITEM_SPLIT_KEYS:
            item.pop(key, None)
        item.update(course_fee=None, coach_fee=None, coach_fee_change=None)
        item['courses'] = [
            {**course, 'fee_snapshot': hide_lesson_split(course['fee_snapshot'])} if 'fee_snapshot' in course else course
            for course in item['courses']
        ]
    if masked and quote.get('breakdown'):
        merge_breakdown_split(quote['breakdown'])
    return quote


def merge_breakdown_split(breakdown):
    """Fold the course, designation and photography rows into one so their split is not readable."""
    split = [row for row in breakdown['rows'] if row['key'] in ('course', 'coach', 'photo')]
    if not split:
        return breakdown
    merged = {'key': MERGED_ROW[0], 'label': MERGED_ROW[1]}
    for field in ('previous', 'new', 'difference'):
        merged[field] = sum(row[field] or 0 for row in split)
    rows = [row for row in breakdown['rows'] if row not in split]
    rows.insert(0, merged)
    breakdown['rows'] = rows
    breakdown['coach_fee_unrecorded'] = False
    return breakdown


def mask_snapshot(snapshot, version, scope):
    if not scope or version < scope[0] or 'reservations' not in snapshot:
        return snapshot
    reservations = []
    for item in snapshot['reservations']:
        if is_backfilled(scope, item.get('id'), [lesson.get('id') for lesson in item.get('bookings', [])]):
            item = {**item, 'course_fee': None, 'coach_fee': None, 'bookings': [
                {**lesson, 'fee_snapshot': hide_lesson_split(lesson.get('fee_snapshot'))}
                for lesson in item.get('bookings', [])]}
        reservations.append(item)
    return {**snapshot, 'reservations': reservations}
