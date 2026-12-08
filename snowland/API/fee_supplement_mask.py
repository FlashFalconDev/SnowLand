"""Hide amounts that came from a supplemented original designation fee from non-finance staff.

The course/designation split is what the supplement recorded. Their sum and the order totals are
unchanged by it, so those stay visible.
"""
from booking.models import OrderAmendment

SPLIT_KEYS = ('course', 'coach', 'deferred_coach_fee', 'supplement_shift')


def supplemented_scope(revisions):
    """(first version, reservation ids, booking ids) touched by a supplement, or None."""
    version, reservations, bookings = None, set(), set()
    for revision in revisions:
        details = revision.snapshot.get('adjustment_details') or {}
        if details.get('kind') != OrderAmendment.ORIGINAL_COACH_FEE:
            continue
        version = revision.version if version is None else min(version, revision.version)
        for entry in details.get('entries', []):
            reservations.add(entry.get('reservation_id'))
            bookings.update(entry.get('booking_ids', []))
    return None if version is None else (version, reservations, bookings)


def is_supplemented(scope, reservation_id, booking_ids=()):
    # Booking ids follow a supplemented lesson into a split reservation.
    return bool(scope) and (reservation_id in scope[1] or not scope[2].isdisjoint(booking_ids))


def hide_lesson_split(fee_snapshot):
    if fee_snapshot is None:
        return None
    return {key: value for key, value in fee_snapshot.items() if key not in SPLIT_KEYS}


def mask_snapshot(snapshot, version, scope):
    if not scope or version < scope[0] or 'reservations' not in snapshot:
        return snapshot
    reservations = []
    for item in snapshot['reservations']:
        lessons = item.get('bookings', [])
        if is_supplemented(scope, item.get('id'), [lesson.get('id') for lesson in lessons]):
            item = {**item, 'course_fee': None, 'coach_fee': None, 'bookings': [
                {**lesson, 'fee_snapshot': hide_lesson_split(lesson.get('fee_snapshot'))} for lesson in lessons]}
        reservations.append(item)
    return {**snapshot, 'reservations': reservations}


def supplemented_reservation_ids(group):
    scope = supplemented_scope(group.revisions.all())
    if not scope:
        return set()
    return {
        reservation.pk for reservation in group.reservations.live().prefetch_related('bookings')
        if is_supplemented(scope, reservation.pk, [booking.pk for booking in reservation.bookings.all()])
    }


def _combine_split_rows(breakdown, keys):
    # A photography note without amounts is not part of the split.
    keys = {row['key'] for row in breakdown['rows']
            if row['key'] in keys and not (row['key'] == 'photo' and row['previous'] is None)}
    rows = [row for row in breakdown['rows'] if row['key'] in keys]
    if not rows:
        return
    combined = {'key': 'course', 'label': '課程費（含指定費）', **{
        column: sum(row[column] or 0 for row in rows) for column in ('previous', 'new', 'difference')}}
    rest = [row for row in breakdown['rows'] if row['key'] not in keys]
    breakdown['rows'] = [combined, *rest]


def mask_quote(quote, reservation_ids):
    """Redact a response after signing: the signed digest still covers the real amounts."""
    hidden = [item for item in quote['items'] if item['reservation_id'] in reservation_ids]
    if not hidden:
        return quote
    for item in hidden:
        item['previous_fees'] = {**item['previous_fees'], 'course': None, 'coach': None}
        item.update(course_fee=None, coach_fee=None, coach_fee_change=None,
                    previous_known_coach_fee=None, known_coach_fee=None)
        item['courses'] = [
            {**course, 'fee_snapshot': hide_lesson_split(course['fee_snapshot'])} if 'fee_snapshot' in course else course
            for course in item['courses']
        ]
    keys = {'course', 'coach'} | ({'photo'} if any(item['photography'] for item in hidden) else set())
    _combine_split_rows(quote['breakdown'], keys)
    return quote
