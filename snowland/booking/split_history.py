"""Protect the original one-time purchases after an order has been split."""

import json

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType

from .models import OrderRevision, Reservation


SPLIT_AUDIT_PREFIX = '依目前堂次拆組／代班 '
SPLIT_AMENDMENT_MESSAGE = '這張單拆過組，暫時不能在這裡換指定教練或買退裝備協助，請聯絡系統人員處理。其他修改可以照做。'
PAID_ASSISTANCE = 'purchaseAssistanceTime'


def was_manually_split(group):
    # Earlier splits already wrote the matching structured revision and admin log.
    # Keep looking at the original revision after groups are merged or deleted.
    reasons = OrderRevision.all_objects.filter(
        group=group, change_type='modify', reason__startswith=SPLIT_AUDIT_PREFIX,
    ).values_list('reason', flat=True)
    for reason in reasons:
        try:
            audit = json.loads(reason[len(SPLIT_AUDIT_PREFIX):])
        except ValueError:
            continue
        if (not isinstance(audit, dict) or type(audit.get('new_reservation_id')) is not int
                or not audit.get('moved_booking_ids')):
            continue
        new_reservation_id = audit['new_reservation_id']
        if not Reservation.all_objects.filter(group=group, pk=new_reservation_id).exists():
            continue
        if LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(Reservation),
            action_flag=CHANGE, object_id=str(new_reservation_id), change_message__startswith=reason,
        ).exists():
            return True
    return False


def has_paid_assistance(reservation):
    return bool(reservation.equipment == PAID_ASSISTANCE or reservation.equipment_rental_fee
                or reservation.equipment_assistance_time_slot_id)


def changes_split_purchase(change, reservation):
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

