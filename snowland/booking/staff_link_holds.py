from collections import Counter

from django.db.models import Value
from django.db.models.functions import Coalesce, Least
from django.utils import timezone

from Resorts.models import Resorts

from .capacity import Slot, active_staff_link_coach_holds, cart_booking_slots, checkout_booking_conflicts, snapshot_slot_coaches
from .designated_coach_transfer import lock_and_plan_transfers, transfer_holds_key
from .models import StaffLinkCapacityHold, StaffLinkCoachHold
from .scheduler import is_conflict


def private_hold_slots(tenant, snapshot):
    slots = [request for request in cart_booking_slots(tenant, snapshot)
             if not request[0].template.shared_class_enabled]
    if any(slot.end_time <= slot.start_time for slot, _, _ in slots):
        raise ValueError('課程結束時間必須晚於開始時間')
    return slots


def hold_slots_match(holds, slots, old_snapshot, new_snapshot):
    held_coaches = snapshot_slot_coaches(old_snapshot)
    new_coaches = snapshot_slot_coaches(new_snapshot)
    return Counter(
        (Slot(hold.course_template, hold.date, hold.start_time, hold.end_time), hold.resort.name)
        for hold in holds
    ) == Counter((slot, resort) for slot, resort, _ in slots) and held_coaches == new_coaches


def hold_conflicts(tenant, slots, *, exclude_staff_link_id=None, transfers=()):
    return checkout_booking_conflicts(
        tenant, slots, exclude_staff_link_id=exclude_staff_link_id, check_capacity=True, validate_sessions=True,
        include_support=True, coach_assignments={transfer.reservation.pk: transfer.coach_id for transfer in transfers},
    )


def plan_holds(tenant, slots, *, exclude_staff_link_id=None):
    transfers = lock_and_plan_transfers(tenant, slots, exclude_staff_link_id=exclude_staff_link_id, for_hold=True) or []
    return hold_conflicts(tenant, slots, exclude_staff_link_id=exclude_staff_link_id, transfers=transfers), transfers


def transfer_hold_requirement(link):
    """Return the pledged plan, and whether every pledged slot is still active."""
    if not link:
        return None, True
    pledged = transfer_holds_key(StaffLinkCoachHold.objects.filter(
        capacity_hold__staff_link=link, capacity_hold__released_at__isnull=True,
    ))
    if not pledged:
        return None, True
    active = transfer_holds_key(active_staff_link_coach_holds(client_id=link.client_id).filter(
        capacity_hold__staff_link=link,
    ))
    return pledged, pledged == active


def create_holds(link, slots, user, *, transfers=()):
    resorts = dict(Resorts.objects.filter(client_id=link.client_id, campuses=link.campus_id,
                                        name__in={slot[1] for slot in slots}).values_list('name', 'pk'))
    transfer_until = min((transfer.expires_at for transfer in transfers), default=None)
    expires_at = min(link.expires_at, transfer_until) if transfer_until else link.expires_at
    holds = [
        StaffLinkCapacityHold(
            client_id=link.client_id, staff_link=link, course_template=slot.template,
            resort_id=resorts[name], date=slot.date, start_time=slot.start_time, end_time=slot.end_time,
            expires_at=expires_at, coach_transfer_until=transfer_until, created_by=user,
        )
        for slot, name, *_ in slots
    ]
    if transfers:
        anchors = {}
        for transfer in transfers:
            source = transfer.reservation.preferred_coach_id
            intervals = [(booking.date, booking.start_time, booking.end_time) for booking in transfer.bookings]
            index = next(index for index, (slot, _, coach_id) in enumerate(slots)
                         if coach_id == source and is_conflict(slot.date, slot.start_time, slot.end_time, intervals))
            if index not in anchors:
                anchor = holds[index]
                anchor.save(force_insert=True)
                anchors[index] = anchor
            StaffLinkCoachHold.objects.bulk_create([
                StaffLinkCoachHold(
                    capacity_hold=anchors[index], source_reservation_id=row_id, source_booking_id=booking_id,
                    source_coach_id=from_coach, coach_id=to_coach, source_resort_id=resort_id,
                    source_template_id=template_id, date=day, start_time=start, end_time=end,
                )
                for row_id, booking_id, from_coach, to_coach, resort_id, template_id, day, start, end
                in transfer.hold_keys()
            ])
        holds = [hold for index, hold in enumerate(holds) if index not in anchors]
    StaffLinkCapacityHold.objects.bulk_create(holds)


def update_hold_expiration(link, holds, expires_at):
    # Keep this a single-table UPDATE on MySQL and keep the transfer cutoff.
    hold_ids = list(holds.values_list('pk', flat=True))
    expiry = Value(expires_at)
    link.capacity_holds.filter(pk__in=hold_ids).update(
        expires_at=Least(expiry, Coalesce('coach_transfer_until', expiry)),
    )


def release_holds(link, *, converted=False):
    now = timezone.now()
    holds = link.capacity_holds.filter(client_id=link.client_id, released_at__isnull=True)
    if converted:
        holds = holds.filter(expires_at__gt=now)
        return holds.update(released_at=now, converted_at=now)
    return holds.update(released_at=now)
