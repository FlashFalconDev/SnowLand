from collections import Counter

from django.utils import timezone

from Resorts.models import Resorts

from .capacity import Slot, cart_booking_slots, checkout_booking_conflicts, snapshot_slot_coaches
from .models import StaffLinkCapacityHold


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


def hold_conflicts(tenant, slots, *, exclude_staff_link_id=None):
    from Client.tenant_settings import staff_link_coach_yield_enabled

    # Same eligibility as the link menu and checkout. Holding does not move anything.
    return checkout_booking_conflicts(
        tenant, slots, exclude_staff_link_id=exclude_staff_link_id, check_capacity=True, validate_sessions=True,
        include_support=True, coach_yield=True if staff_link_coach_yield_enabled(tenant) else None,
    )


def create_holds(link, slots, user):
    resorts = dict(Resorts.objects.filter(client_id=link.client_id, campuses=link.campus_id,
                                        name__in={name for _, name in slots}).values_list('name', 'pk'))
    StaffLinkCapacityHold.objects.bulk_create([
        StaffLinkCapacityHold(
            client_id=link.client_id, staff_link=link, course_template=slot.template,
            resort_id=resorts[name], date=slot.date, start_time=slot.start_time, end_time=slot.end_time,
            expires_at=link.expires_at, created_by=user,
        )
        for slot, name in slots
    ])


def release_holds(link, *, converted=False):
    now = timezone.now()
    holds = link.capacity_holds.filter(client_id=link.client_id, released_at__isnull=True)
    if converted:
        holds = holds.filter(expires_at__gt=now)
        return holds.update(released_at=now, converted_at=now)
    return holds.update(released_at=now)
