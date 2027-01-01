"""Protect the original one-time purchases after an order has been split."""

import json

from .models import OrderRevision


SPLIT_AUDIT_PREFIX = '依目前堂次拆組／代班 '
SPLIT_AMENDMENT_MESSAGE = (
    '這張單拆過組，暫時不能在這裡換指定教練、調整指定費或買退裝備協助。'
    '已有裝備協助時段的拆組單也暫時不能更換雪場。請聯絡系統人員處理，其他修改可以照做。'
)
PAID_ASSISTANCE = 'purchaseAssistanceTime'


def _manual_splits(group):
    # The saved version still records the split after groups merge or its author leaves.
    revisions = OrderRevision.all_objects.filter(
        group=group, change_type='modify', reason__startswith=SPLIT_AUDIT_PREFIX,
    ).values_list('reason', 'snapshot')
    for reason, snapshot in revisions:
        try:
            audit = json.loads(reason[len(SPLIT_AUDIT_PREFIX):])
        except ValueError:
            continue
        if not isinstance(audit, dict):
            continue
        source_id, target_id = audit.get('source_reservation_id'), audit.get('new_reservation_id')
        retained, moved = audit.get('retained_booking_ids'), audit.get('moved_booking_ids')
        if (type(source_id) is not int or type(target_id) is not int or source_id == target_id
                or not all(isinstance(ids, list) and ids and all(type(pk) is int for pk in ids)
                           for ids in (retained, moved))):
            continue
        bookings = {row['id']: {booking['id'] for booking in row['bookings']}
                    for row in snapshot.get('reservations', []) if row['id'] in (source_id, target_id)}
        if bookings.get(source_id) == set(retained) and bookings.get(target_id) == set(moved):
            yield source_id, target_id


def was_manually_split(group):
    return next(_manual_splits(group), None) is not None


def split_family(group, reservation_id):
    """Groups separated from the same original group, not others bought in the same order."""
    family, pairs = {reservation_id}, list(_manual_splits(group))
    while True:
        linked = {pk for source, target in pairs if source in family or target in family for pk in (source, target)} - family
        if not linked:
            return family
        family |= linked


def has_paid_assistance(reservation):
    return bool(reservation.equipment == PAID_ASSISTANCE or reservation.equipment_rental_fee
                or reservation.equipment_assistance_time_slot_id)


def changes_split_purchase(change, reservation):
    if change.get('charge_original_zero_coach_fee') or any(
        (course.get('coach_fee_override') or {}).get('mode') in ('charge', 'waive')
        for course in change.get('courses', ())
    ):
        return True
    specified = change.get('is_preferred_coach', reservation.is_preferred_coach)
    old_coach = reservation.preferred_coach_id if reservation.is_preferred_coach else None
    if (specified != reservation.is_preferred_coach
            or (specified and change.get('preferred_coach_id', old_coach) != old_coach)
            or (reservation.is_preferred_coach and change.get('replacement_coach_id'))):
        return True
    equipment = change.get('equipment', reservation.equipment)
    moving = change.get('resort_id', reservation.resort_id) != reservation.resort_id
    slot = change.get('equipment_assistance_time_slot_id', None if moving else reservation.equipment_assistance_time_slot_id)
    return slot != reservation.equipment_assistance_time_slot_id or (
        equipment != reservation.equipment and (equipment == PAID_ASSISTANCE or has_paid_assistance(reservation))
    )

