"""A supplemented designation fee that is applied to the current fees, and how it goes back on record.

Lesson fee_snapshot keys; at most one is set on a lesson.
DEFERRED: the original fee is on record, but course/coach fees (and so payroll) are unchanged.
APPLIED: course/coach fees carry the split; members keep seeing the amounts from before it.

Payroll reads a positive coach fee as a designation, so every path that clears or replaces the
designated coach moves an applied split back on record. Course plus designation fee never changes.
"""
from django.db import transaction
from django.db.models import F

from booking.models import Booking, Reservation

DEFERRED_COACH_FEE = 'deferred_coach_fee'
APPLIED_COACH_FEE = 'supplement_shift'


def restored_snapshot(snapshot):
    """(lesson snapshot with an applied split back on record, amount that moved)."""
    shift = (snapshot or {}).get(APPLIED_COACH_FEE)
    if not shift:
        return snapshot, 0
    restored = {**snapshot, 'course': snapshot['course'] + shift, 'coach': snapshot['coach'] - shift,
                DEFERRED_COACH_FEE: shift}
    del restored[APPLIED_COACH_FEE]
    return restored, shift


@transaction.atomic
def release_supplemented_designation(reservation):
    """Call when the designated coach is cleared or replaced outside an order amendment.

    Fees recorded before the supplement stay. The passed instance gets the new fees, so a later
    save() does not write the old split back.
    """
    total = 0
    for booking in Booking.objects.live().select_for_update().filter(reservation_id=reservation.pk):
        snapshot, shift = restored_snapshot(booking.fee_snapshot)
        if shift:
            Booking.objects.filter(pk=booking.pk).update(fee_snapshot=snapshot)
            total += shift
    if total:
        Reservation.objects.filter(pk=reservation.pk).update(
            course_fee=F('course_fee') + total, coach_fee=F('coach_fee') - total)
        reservation.refresh_from_db(fields=['course_fee', 'coach_fee'])
