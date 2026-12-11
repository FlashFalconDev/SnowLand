"""The fee_snapshot keys of a supplemented original designation fee.

At most one is set on a lesson.
DEFERRED: the original fee is on record, but course/coach fees (and so payroll) are unchanged.
APPLIED: course/coach fees carry the split; members keep seeing the amounts from before it.

booking.coach_assignment moves an applied split back on record when the coach or designation changes.
"""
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
