"""Read the original groups of orders that were regrouped before lesson charge records."""

from collections import defaultdict
import json

from django.db.models import Q

from .lesson_member_origins import current_origins
from .models import Booking, OrderRevision, Reservation
from .one_time_charges import charge_entry, equipment_fields, previous_fee, seed_allocations


SPLIT_PREFIX = '依目前堂次拆組／代班 '
MERGE_PREFIX = '併入同組：'
UNVERIFIED_EQUIPMENT = '舊單的原裝備收費或協助時段無法核對，請到訂單歷程核對各筆收費。'


def _split_move(reason):
    if not reason.startswith(SPLIT_PREFIX):
        return None
    try:
        move = json.loads(reason[len(SPLIT_PREFIX):])
        ids = move['retained_booking_ids'] + move['moved_booking_ids']
        if ids and type(move['source_reservation_id']) is int and all(type(pk) is int for pk in ids):
            return move['source_reservation_id'], ids
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _origin_ids(order_ids):
    roots, historical_fees = {}, {}
    revisions = OrderRevision.objects.filter(group_id__in=order_ids).order_by('group_id', 'version')
    for revision in revisions:
        if move := _split_move(revision.reason):
            source, ids = move
            for pk in ids:
                roots.setdefault(pk, source)
        for reservation in revision.snapshot.get('reservations', ()):
            source = reservation['id']
            bookings = reservation.get('bookings', ())
            if not revision.reason.startswith(MERGE_PREFIX) and all(
                    roots.get(booking['id'], source) == source for booking in bookings):
                historical_fees.setdefault(source, reservation.get('equipment_fee'))
            for booking in bookings:
                roots.setdefault(booking['id'], source)
    evidence = defaultdict(set)
    for booking_id, original in current_origins().filter(revision__group_id__in=order_ids).values_list(
            'booking_id', 'original_reservation_id'):
        evidence[booking_id].add(original)
    for pk, origins in evidence.items():
        if len(origins) == 1:
            roots[pk] = next(iter(origins))
    return roots, historical_fees


def recover_order_charges(order_ids):
    """Read prior financial evidence in batches. Untouched orders return an empty mapping."""
    from Coach.payroll import split_payroll_scopes

    order_ids = set(order_ids)
    if not order_ids:
        return {}, set()
    pending_orders = set(Booking.objects.live().filter(reservation__group_id__in=order_ids,
        one_time_charge_allocations__isnull=True).values_list('reservation__group_id', flat=True))
    if not pending_orders:
        return {}, set()
    history = OrderRevision.objects.filter(group_id__in=pending_orders).filter(
        Q(reason__startswith=SPLIT_PREFIX) | Q(reason__startswith=MERGE_PREFIX)
        | Q(snapshot__has_any_keys=['split_payroll', 'split_payroll_detached']),
    ).values_list('group_id', 'reason', 'snapshot')
    historical = {pk for pk, reason, snapshot in history if reason.startswith(MERGE_PREFIX)
                  or _split_move(reason) or snapshot.get('split_payroll') or snapshot.get('split_payroll_detached')}
    if not historical:
        return {}, set()
    roots, historical_fees = _origin_ids(historical)
    scopes, owners = split_payroll_scopes(historical)
    all_originals = Reservation.all_objects.filter(pk__in=set(roots.values())).in_bulk()
    current = defaultdict(list)
    for row in Booking.objects.live().filter(reservation__group_id__in=historical).select_related(
        'reservation', 'reservation__course_type__category', 'reservation__course_template',
        'course_template__course_type__category',
    ).order_by('date', 'start_time', 'pk'):
        current[row.reservation_id].append(row)

    records, unresolved = {}, set()
    for rows in current.values():
        pending = [row for row in rows if row.one_time_charge_allocations is None]
        if not pending:
            continue
        reservation = rows[0].reservation
        by_source = defaultdict(list)
        for row in rows:
            by_source[roots.get(row.pk, reservation.pk)].append(row)
        sources = scopes.get(reservation.pk, {})
        if len(by_source) == 1:
            source = next(iter(by_source))
            keys = {kind: sources.get(kind) or f'{reservation.group_id}:{kind}:{source if kind not in sources else reservation.pk}'
                    for kind in ('specified', 'assistance')}
            seeded = seed_allocations(reservation, rows, legacy_scopes=keys)
            for row in pending:
                row.one_time_charge_allocations = [
                    {**entry, 'origin': source, 'priority': int(
                        owners.get((entry['kind'], entry['key']), reservation.pk) != reservation.pk,
                    )} for entry in seeded[row.pk]
                ]
                records[row.pk] = row
            continue
        equipment = _recover_equipment(reservation, by_source, all_originals, historical_fees)
        if equipment is None:
            unresolved.add(reservation.pk)
            continue
        for source, lessons in by_source.items():
            for rank, row in enumerate(lessons):
                if row.one_time_charge_allocations is not None:
                    continue
                row.one_time_charge_allocations = list(equipment.get(row.pk, ()))
                if amount := previous_fee(row, 'coach'):
                    row.one_time_charge_allocations.append({
                        **charge_entry(reservation, 'specified', rank,
                                       key=f'{reservation.group_id}:specified:{source}'),
                        'origin': source, 'amount': amount,
                    })
                records[row.pk] = row
    return records, unresolved

def _recover_equipment(reservation, by_source, originals, historical_fees):
    if not (reservation.equipment_rental_fee or reservation.equipment_assistance_time_slot_id):
        return {}
    verified = {}
    for source in by_source:
        original = originals.get(source)
        if original is None:
            continue
        if original.is_deleted:
            verified[source] = (original.equipment_rental_fee, equipment_fields(original))
        elif (amount := historical_fees.get(source)) is not None:
            verified[source] = (amount, equipment_fields(original))
    missing = set(by_source) - set(verified)
    residual = reservation.equipment_rental_fee - sum(amount for amount, _ in verified.values())
    if missing == {reservation.pk} and residual > 0:
        verified[reservation.pk] = (residual, equipment_fields(reservation))
        missing.clear()
        residual = 0
    if missing or residual:
        return None
    records = {}
    for source, (amount, service) in verified.items():
        if amount or service['equipment_assistance_time_slot_id']:
            lesson = by_source[source][0]
            records[lesson.pk] = [{
                **charge_entry(reservation, 'assistance', 0, key=f'{reservation.group_id}:assistance:{source}'),
                'origin': source, 'amount': amount, 'service': service,
            }]
    return records


def save_recovered_order_charges(order_id):
    records, unresolved = recover_order_charges([order_id])
    if records:
        Booking.all_objects.bulk_update(records.values(), ('one_time_charge_allocations',))
    return unresolved
