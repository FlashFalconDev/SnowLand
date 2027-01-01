"""Verify that an imported add-on already paid for one specific assistance service."""

from booking.models import OrderRevision
from booking.one_time_charges import recorded_equipment


COVERAGE = 'original_equipment_coverage'
AUDIT = 'original_equipment_coverages'
ALREADY_ACCOUNTED = (
    '這組已有裝備收費、折抵補平或收退款紀錄。請核對訂單歷程，'
    '再到「差額回報與核對」處理舊帳；此標記不會取消原收款、退款或折扣。'
)


def covered_lessons(bookings):
    return [(pk, entry) for pk, entry in recorded_equipment(bookings) if entry.get('included_addon')]


def covered_lesson(bookings, addon_fee):
    """Lesson whose assistance the add-on already paid for. A new slot, resort or merged add-on total is still that purchase."""
    return next((pk for pk, entry in covered_lessons(bookings) if entry['included_addon'] <= (addon_fee or 0)), None)


def coverage_available(reservation, imported):
    return bool(imported and reservation.addon_fee and reservation.addon_fee > 0)


def coverage_block_reason(group, reservation, bookings):
    if reservation.equipment_rental_fee or any(
            (booking.fee_snapshot or {}).get('equipment') for booking in bookings):
        return ALREADY_ACCOUNTED
    if covered_lessons(bookings):
        return '此原加購已有裝備協助核對紀錄。'
    if recorded_equipment(bookings):
        return ALREADY_ACCOUNTED
    booking_ids = {booking.pk for booking in bookings}
    snapshots = OrderRevision.all_objects.filter(group=group).values_list('snapshot', flat=True)
    for snapshot in snapshots:
        for original in snapshot.get('reservations', ()):
            if not original.get('equipment_fee'):
                continue
            if original.get('id') == reservation.pk or booking_ids.intersection(
                    row['id'] for row in original.get('bookings', ())):
                return ALREADY_ACCOUNTED
    return ''


def neutral_coverage_amendment(amendment):
    """Only waive the split guard for a financial and scheduling no-op with verified evidence."""
    before, after = amendment.before_snapshot, amendment.revision.snapshot
    return bool(
        amendment.status == 'no_difference' and amendment.difference_amount == 0 and amendment.balance_amount == 0
        and not amendment.is_resort_negotiated and before.get(AUDIT)
        and before.get('reservations') == after.get('reservations')
        and not before.get('preserved_balances')
    )
