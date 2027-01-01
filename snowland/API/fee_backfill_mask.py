"""Hide a supplemented original designation fee (#242) from staff without order_payments.

The supplement moves money between the course and designation fee; the order total does not change.
Responses are masked after signing, so the signed quote digest still covers the real amounts.
"""
from typing import NamedTuple

from .admin_permissions import user_has_admin_permission

SPLIT_KEYS = ('course', 'coach', 'original_coach_fee_shift')
BACKFILL_REASON = '補登原指定費'


class BackfillScope(NamedTuple):
    revision_ids: set[int]
    reservation_ids: set[int]
    booking_ids: set[int]
# Quote item inputs of the itemised breakdown that expose the course/designation split.
ITEM_SPLIT_KEYS = ('previous_fees', 'kept_coach_shift', 'previous_known_coach_fee', 'known_coach_fee',
                   'course_fee', 'coach_fee', 'coach_fee_change', 'original_coach_fee')
MERGED_ROW = ('course_coach', '課程費＋指定費（含攝影）')


def can_view_fee_backfill(user, tenant):
    return bool(user and user_has_admin_permission(user, 'order_payments', tenant))


def backfill_scope(group):
    """Find the revisions that recorded a backfill and the reservations and lessons it affected."""
    revision_ids, reservation_ids, booking_ids = set(), set(), set()
    for revision_id, snapshot in group.amendments.filter(
        before_snapshot__has_key='original_coach_fee_backfills',
    ).values_list('revision_id', 'before_snapshot'):
        revision_ids.add(revision_id)
        for entry in snapshot['original_coach_fee_backfills']:
            reservation_ids.add(entry.get('reservation_id'))
            booking_ids.update(lesson.get('booking_id') for lesson in entry.get('lessons', []))
    for revision_id, allocation in group.revisions.live().filter(
        snapshot__has_key='split_allocation',
    ).values_list('pk', 'snapshot__split_allocation'):
        if fees := allocation.get('coach_fees'):
            revision_ids.add(revision_id)
            booking_ids.update(int(key) for key in fees)
    return BackfillScope(revision_ids, reservation_ids - {None}, booking_ids - {None}) if revision_ids else None


def is_backfilled(scope, reservation_id, booking_ids=()):
    # Booking ids follow a backfilled lesson into a merged or split reservation.
    return bool(scope) and (reservation_id in scope.reservation_ids or not scope.booking_ids.isdisjoint(booking_ids))


def revision_reason(revision, scope):
    if scope and revision.pk in scope.revision_ids:
        return BACKFILL_REASON
    return revision.reason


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


def mask_snapshot(snapshot, scope):
    if not scope or 'reservations' not in snapshot:
        return snapshot
    reservations = []
    for item in snapshot['reservations']:
        if is_backfilled(scope, item.get('id'), [lesson.get('id') for lesson in item.get('bookings', [])]):
            item = {**item, 'course_fee': None, 'coach_fee': None, 'bookings': [
                {**lesson, 'fee_snapshot': hide_lesson_split(lesson.get('fee_snapshot'))}
                for lesson in item.get('bookings', [])]}
        reservations.append(item)
    visible = {**snapshot, 'reservations': reservations}
    if allocation := snapshot.get('split_allocation'):
        visible['split_allocation'] = {key: value for key, value in allocation.items() if key != 'coach_fees'}
    return visible
