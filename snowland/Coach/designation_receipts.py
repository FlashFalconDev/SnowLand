from django.utils.dateparse import parse_datetime

from booking.currency import order_settlement


def _fee_in_snapshot(snapshot, reservation_id):
    for item in snapshot.get('reservations', []):
        if item.get('id') == reservation_id and type(item.get('coach_fee')) is int:
            return item['coach_fee']
    return None


def collected_designation_ids(group):
    """Return the groups of lessons whose designation has a verified cash basis."""
    from booking.amendment_workflow import available_refund

    payment = group.latest_live_payment()
    if not payment or payment.status != 'paid':
        return set()
    reservations = list(group.reservations.live().exclude(status__in=('cancelled', 'deleted')))
    total = sum(row.payment_amount for row in reservations)
    if total <= 0:
        return set()
    settlement = order_settlement(group, base_amount=total)
    received = available_refund(group, payment, settlement['currency'], require_receipt=True)
    if received <= 0:
        return set()
    amendments = list(group.amendments.filter(revision__is_deleted=False).select_related('revision').order_by(
        '-revision__version',
    ))
    receipt = payment.DataJSON.get('settlement', {}) if isinstance(payment.DataJSON, dict) else {}
    confirmed = receipt.get('confirmed_at') if isinstance(receipt, dict) else None
    try:
        confirmed_at = parse_datetime(confirmed) if isinstance(confirmed, str) else None
    except ValueError:
        confirmed_at = None

    collected = set()
    for reservation in reservations:
        if reservation.coach_fee <= 0 or reservation.payment_amount < reservation.coach_fee:
            continue
        for amendment in amendments:
            old_fee = _fee_in_snapshot(amendment.before_snapshot, reservation.pk)
            new_fee = _fee_in_snapshot(amendment.revision.snapshot, reservation.pk)
            if old_fee is None or new_fee is None or new_fee <= old_fee:
                continue
            # A positive fee on a later order snapshot does not prove that the fee was paid.
            # A top-up that was superseded or netted below this fee has no separate allocation.
            after_unpaid_edit = (
                amendment.status == 'included_in_order' and confirmed_at is not None
                and confirmed_at.tzinfo is not None and confirmed_at >= amendment.created_at
            )
            topup_paid = (
                amendment.status == 'settled' and amendment.settled_at is not None
                and amendment.balance_amount >= new_fee - old_fee
                and amendment.events.filter(action__in=('confirm_topup', 'record_topup'), status='settled').exists()
            )
            if (after_unpaid_edit or topup_paid) and received >= settlement['amount']:
                collected.add(reservation.pk)
            break
        else:
            # Unrelated open differences, such as equipment, do not undo the original receipt.
            original_total = amendments[-1].previous_total if amendments else total
            required = order_settlement(group, base_amount=min(original_total, total))['amount']
            if required > 0 and received >= required:
                collected.add(reservation.pk)
    return collected
