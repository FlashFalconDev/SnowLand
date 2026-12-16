"""Let a staff-link designated coach take over a narrow class of manually assigned lessons.

Only a coach without a login account can yield: nothing records past schedule visibility.
Only used for open staff booking links of schools that turned
``staff_link_coach_yield_enabled`` on. Ordinary customer checkout keeps strict
coach occupancy. Nothing here reschedules or sends a message: a displaced
reservation goes back to the staff queue with its fees untouched.
"""
import json
from collections import defaultdict
from datetime import time as dt_time, datetime, timedelta

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from .models import (
    Booking, CancellationRequest, NotificationDelivery, OrderAmendment, OrderRevision, Payment, Reservation,
    ReservationGroup,
)
from .operations import record_order_revision, sync_group_payment_window
from .schedule_publication import TAIPEI, photo_lessons, with_course_history

YIELD_WINDOW_HOURS = 48
# Order and payment notices carry no coach, so they do not count as published.
GENERIC_NOTICE_EVENTS = ('order_created', 'payment_confirmed', 'shared_class_ready')
AUDIT_PREFIX = '代客連結指定教練讓位 '
REVISION_REASON = '代客連結客人指定教練，原人工排課改回員工待排'
QUEUED_STATUS = 'manual_assignment_needed'


class CoachYieldConflict(Exception):
    """The set of lessons that may yield changed or is not safe any more."""


def displaced_reservation_ids(group):
    """Reservations of this order that a designated-coach checkout sent back to staff and nobody placed again."""
    ids = set()
    for snapshot in OrderRevision.objects.live().filter(group=group, reason=REVISION_REASON).values_list('snapshot', flat=True):
        listed = snapshot.get('displaced_reservation_ids') if isinstance(snapshot, dict) else None
        if isinstance(listed, list):
            ids.update(item for item in listed if isinstance(item, int) and not isinstance(item, bool))
    if not ids:
        return set()
    return set(Reservation.objects.live().filter(group=group, pk__in=ids, status=QUEUED_STATUS).exclude(
        Exists(Booking.objects.live().filter(reservation_id=OuterRef('pk'), is_scheduled=True)),
    ).values_list('pk', flat=True))


def lapsed_reservation_ids(group):
    """Displaced reservations of this order whose coach the paid new order now holds.

    The only thing payment pages look at. Once staff place the lesson again it is no longer
    waiting in the staff queue, so the mark stops applying (it is not cleared)."""
    return set(Reservation.objects.live().filter(
        group=group, coach_slot_lapsed=True, status=QUEUED_STATUS,
    ).exclude(
        Exists(Booking.objects.live().filter(reservation_id=OuterRef('pk'), is_scheduled=True)),
    ).values_list('pk', flat=True))


def takeovers(created_group_ids, displaced):
    """Map each new order to the displaced reservations whose designated coach and time it took."""
    taken = defaultdict(list)
    for row in displaced:
        for lesson in row['lessons']:
            taken[row['coach_id']].append((
                row['reservation_id'], datetime.fromisoformat(lesson['date']).date(),
                dt_time.fromisoformat(lesson['start_time']), dt_time.fromisoformat(lesson['end_time']),
            ))
    result = defaultdict(set)
    overlapping = set()
    for reservation_id, group_id, coach_id, day, start, end in Booking.objects.live().filter(
        reservation__group_id__in=created_group_ids, reservation__is_preferred_coach=True,
        reservation__preferred_coach_id__in=taken,
    ).exclude(reservation__status__in=['cancelled', 'deleted']).values_list(
        'reservation_id', 'reservation__group_id', 'reservation__preferred_coach_id', 'date', 'start_time', 'end_time',
    ):
        for old_id, d, s, e in taken[coach_id]:
            if d == day and s < end and e > start:
                overlapping.add(reservation_id)
                result[group_id].add(old_id)
    return overlapping, result


def lapse_taken_over(group, *, actor=None):
    """Call when finance confirms this order's payment, inside the order lock.

    Marks the displaced reservations this order took; an unpaid or unreported new order never calls this."""
    ids = set()
    for snapshot in OrderRevision.objects.live().filter(group=group).values_list('snapshot', flat=True):
        listed = snapshot.get('takeover_reservation_ids') if isinstance(snapshot, dict) else None
        if isinstance(listed, list):
            ids.update(item for item in listed if isinstance(item, int) and not isinstance(item, bool))
    if not ids:
        return
    rows = list(Reservation.objects.live().select_for_update().filter(
        pk__in=ids, group__client_id=group.client_id, status=QUEUED_STATUS, coach_slot_lapsed=False,
    ).exclude(
        Exists(Booking.objects.live().filter(reservation_id=OuterRef('pk'), is_scheduled=True)),
    ).select_related('group').order_by('pk'))
    if not rows:
        return
    Reservation.objects.filter(pk__in=[row.pk for row in rows]).update(coach_slot_lapsed=True)
    for old_group in sorted({row.group for row in rows}, key=lambda g: g.pk):
        LogEntry.objects.create(
            user=actor if getattr(actor, 'pk', None) else None,
            content_type=ContentType.objects.get_for_model(ReservationGroup), object_id=str(old_group.pk),
            object_repr=old_group.order_number, action_flag=CHANGE,
            change_message='指定教練名額已失效 ' + json.dumps({
                'reservation_ids': [row.pk for row in rows if row.group_id == old_group.pk],
                'taken_by_group_id': group.pk,
            }, ensure_ascii=False),
        )


def _candidate_queryset(now, coach_ids=None):
    cutoff = (now + timedelta(hours=YIELD_WINDOW_HOURS)).astimezone(TAIPEI)
    lessons = Booking.objects.live().filter(reservation_id=OuterRef('pk'))
    today = now.astimezone(TAIPEI).date()
    # "My courses" shows a manual lesson to its coach inside this window (all of it for full visibility).
    visible_to_coach = (
        Q(reservation__preferred_coach__schedule_visibility='full')
        | Q(reservation__preferred_coach__schedule_visibility='fourteen_days', date__lte=today + timedelta(days=14))
        | (~Q(reservation__preferred_coach__schedule_visibility__in=('full', 'fourteen_days'))
           & Q(date__lte=today + timedelta(days=10)))
    )
    unsafe = lessons.filter(
        Q(date__lt=cutoff.date()) | Q(date=cutoff.date(), start_time__lte=cutoff.time())
        | Q(is_scheduled=False) | photo_lessons() | visible_to_coach,
    )
    # A failed send may have reached the provider, so include every non-scheduled row.
    published = NotificationDelivery.all_objects.filter(group_id=OuterRef('group_id')).filter(
        Q(sent_at__isnull=False) | ~Q(status__in=('scheduled', 'cancelled')),
    ).exclude(template__event__in=GENERIC_NOTICE_EVENTS)
    candidates = Reservation.objects.live().filter(
        Q(addon_fee__isnull=True) | Q(addon_fee=0),
        Exists(lessons), ~Exists(unsafe), ~Exists(published),
        group__client_id__isnull=False, group__is_test=False, preferred_coach_id__isnull=False,
        is_preferred_coach=False, status='manually_assigned', scheduling_locked=False,
        shared_course_class_id__isnull=True, requires_support_confirmation=False,
        coach_fee=0, language_fee=0,
        group__line_group_url='', group__line_group_qr='',
        group__client_id=F('preferred_coach__client_id'),
        preferred_coach__availability_status='active', preferred_coach__is_support_coach=False,
        # The schedule visibility setting has no history, so a coach who has a login may once have
        # seen any lesson (for example while on the full schedule). Only a coach without an account is safe.
        preferred_coach__user_id__isnull=True,
    ).exclude(pk__in=with_course_history(Reservation.objects.live()).values('pk'))
    if coach_ids is not None:
        candidates = candidates.filter(preferred_coach_id__in=coach_ids)
    return candidates


def _has_not_accepted(reservation, revisions):
    """Positive evidence only: a recorded direct staff assignment of this coach that nothing later changed.

    Accepting a pending assignment writes plain ``manually_assigned`` with no record, and a later
    payment save snapshots that status too, so a snapshot alone proves nothing. Only a revision
    carrying ``staff_assignments`` (written when staff place an active coach) counts, and any later
    snapshot that shows another coach or a pending state cancels it. ``revisions`` is oldest first."""
    proven = False
    for snapshot in revisions:
        rows = snapshot.get('reservations') if isinstance(snapshot, dict) else None
        if not isinstance(rows, list):
            return False
        marked = snapshot.get('staff_assignments')
        row = next((item for item in rows if isinstance(item, dict) and item.get('id') == reservation.pk), None)
        if row is None:
            continue
        if row.get('status') == 'pending_coach_confirmation':
            return False
        same = row.get('status') == 'manually_assigned' and row.get('coach_id') == reservation.preferred_coach_id
        if isinstance(marked, dict) and marked.get(str(reservation.pk)) == reservation.preferred_coach_id and same:
            proven = True
        elif not same:
            proven = False
    return proven


def _fee_value_blocks(value):
    return isinstance(value, bool) or not isinstance(value, (int, float)) or value > 0


def _lesson_surcharge_ids(reservation_ids):
    """Reservations with a recorded designation or language surcharge on any lesson. Unreadable data blocks."""
    blocked = set()
    for reservation_id, snapshot in Booking.objects.live().filter(reservation_id__in=reservation_ids).values_list(
        'reservation_id', 'fee_snapshot',
    ):
        if snapshot in (None, {}):
            continue
        if (not isinstance(snapshot, dict) or snapshot.get('coach_fee_known') is False
                or any(_fee_value_blocks(snapshot.get(key, 0)) for key in ('coach', 'language', 'addon'))):
            blocked.add(reservation_id)
    return blocked


def _payment_keeps_eligibility(payments):
    """payments: the group's live payments, newest first."""
    if not payments or any(row.status not in ('paid', 'unpaid') for row in payments):
        return False
    latest = payments[0]
    if latest.status == 'unpaid':
        return not any(row.status == 'paid' for row in payments[1:]) and (
            latest.expires_at is None or latest.expires_at > timezone.now()
        )
    return True


def _quiet_group_ids(group_ids):
    """Orders without a cancellation, outstanding balance or payment that would lose eligibility."""
    loud = set(CancellationRequest.objects.live().filter(group_id__in=group_ids).exclude(
        status='rejected',
    ).values_list('group_id', flat=True))
    loud.update(OrderRevision.objects.live().filter(group_id__in=group_ids, change_type='cancel').values_list(
        'group_id', flat=True))
    loud.update(OrderAmendment.objects.filter(
        group_id__in=group_ids, status__in=['topup_due', 'topup_reported', 'refund_account_due', 'refund_due'],
    ).values_list('group_id', flat=True))
    payments = defaultdict(list)
    for payment in Payment.objects.live().filter(reservation_group_id__in=group_ids).order_by('-created_at', '-pk'):
        payments[payment.reservation_group_id].append(payment)
    return {gid for gid in group_ids if gid not in loud and _payment_keeps_eligibility(payments[gid])}


def yieldable_reservation_ids(coach_ids, *, within=None, dates=None, now=None):
    """Reservations of these coaches that may yield right now.

    ``within`` restricts the answer to rows the caller already locked. ``dates`` limits the
    check to reservations with a lesson on those days. Query count does not grow with rows."""
    now = now or timezone.now()
    if not coach_ids:
        return set()
    rows = _candidate_queryset(now, coach_ids)
    if within is not None:
        rows = rows.filter(pk__in=within)
    if dates is not None:
        rows = rows.filter(Exists(Booking.objects.live().filter(reservation_id=OuterRef('pk'), date__in=dates)))
    candidates = list(rows.only('id', 'group_id', 'preferred_coach_id'))
    if not candidates:
        return set()
    group_ids = {row.group_id for row in candidates}
    quiet = _quiet_group_ids(group_ids)
    surcharged = _lesson_surcharge_ids([row.pk for row in candidates])
    revisions = defaultdict(list)
    for group_id, snapshot in OrderRevision.all_objects.filter(group_id__in=group_ids).order_by('version').values_list('group_id', 'snapshot'):
        revisions[group_id].append(snapshot)
    return {
        row.pk for row in candidates
        if row.group_id in quiet and row.pk not in surcharged and _has_not_accepted(row, revisions[row.group_id])
    }


def candidate_ids_for(coach_ids, dates):
    """Superset used to lock rows before the final check: every manual lesson of these coaches on these dates."""
    if not coach_ids or not dates:
        return set()
    return set(Booking.objects.live().filter(
        reservation__preferred_coach_id__in=coach_ids, reservation__status='manually_assigned', date__in=dates,
    ).values_list('reservation_id', flat=True))


def lock_candidates(ids):
    """Fixed order shared with order amendments: order, reservations, lessons (all by primary key)."""
    if not ids:
        return set()
    group_ids = sorted(set(Reservation.objects.live().filter(pk__in=ids).values_list('group_id', flat=True)))
    list(ReservationGroup.objects.live().select_for_update().filter(pk__in=group_ids).order_by('pk').values_list('pk', flat=True))
    locked = list(Reservation.objects.live().select_for_update().filter(pk__in=ids).order_by('pk').values_list('pk', flat=True))
    list(Booking.objects.live().select_for_update().filter(reservation_id__in=locked).order_by('pk').values_list('pk', flat=True))
    return set(locked)


def _overlaps(lesson, slot):
    return lesson[0] == slot.date and lesson[1] < slot.end_time and lesson[2] > slot.start_time


def displaced_for(requests, yieldable):
    """Reservation ids of designated coaches' lessons that overlap a requested slot."""
    wanted = defaultdict(list)
    for slot, _, coach_id in requests:
        if coach_id:
            wanted[coach_id].append(slot)
    if not wanted or not yieldable:
        return set()
    lessons = Booking.objects.live().filter(
        reservation_id__in=yieldable, reservation__preferred_coach_id__in=wanted,
    ).values_list('reservation_id', 'reservation__preferred_coach_id', 'date', 'start_time', 'end_time')
    return {
        reservation_id for reservation_id, coach_id, day, start, end in lessons
        if any(_overlaps((day, start, end), slot) for slot in wanted[coach_id])
    }


def yield_displaced(tenant, requests, locked, *, actor, staff_link, before_write=None):
    """Move the overlapping manual reservations back to staff. Caller holds the tenant, link and coach locks.

    Re-evaluates on the locked rows. A row that stopped qualifying aborts the whole checkout."""
    yieldable = yieldable_reservation_ids({c for _, _, c in requests if c}, within=locked)
    displaced = displaced_for(requests, yieldable)
    if not displaced:
        return []
    if before_write:
        before_write()
    results = []
    for reservation in Reservation.objects.live().filter(pk__in=displaced).order_by('pk').select_related('group', 'preferred_coach'):
        if reservation.group.client_id != tenant.pk:
            raise CoachYieldConflict('教練的課程不屬於此學校')
        lessons = list(Booking.objects.live().filter(reservation=reservation).order_by('date', 'start_time', 'pk'))
        before = {
            'reservation_id': reservation.pk, 'group_id': reservation.group_id, 'order_number': reservation.group.order_number,
            'coach_id': reservation.preferred_coach_id, 'coach_name': reservation.preferred_coach.name,
            'before_status': reservation.status, 'after_status': QUEUED_STATUS,
            'fees': {key: getattr(reservation, key) for key in (
                'course_fee', 'coach_fee', 'language_fee', 'equipment_rental_fee', 'addon_fee',
                'total_fee', 'discount_amount', 'payment_amount',
            )},
            'lessons': [{'id': lesson.pk, 'date': lesson.date.isoformat(), 'start_time': lesson.start_time.isoformat(),
                         'end_time': lesson.end_time.isoformat()} for lesson in lessons],
            'staff_link_id': staff_link.pk if staff_link else None,
        }
        # update() keeps every fee field exactly as it was; save() would recalculate them.
        Reservation.objects.filter(pk=reservation.pk).update(
            preferred_coach=None, is_preferred_coach=False, status=QUEUED_STATUS, assignment_unpublished_until=None,
        )
        Booking.objects.filter(pk__in=[lesson.pk for lesson in lessons]).update(is_scheduled=False)
        results.append((reservation, before))
    for group_id in sorted({reservation.group_id for reservation, _ in results}):
        group = ReservationGroup.objects.live().get(pk=group_id)
        mine = [before for reservation, before in results if reservation.group_id == group_id]
        record_order_revision(
            group, user=actor, reason=REVISION_REASON,
            displaced_reservation_ids=[row['reservation_id'] for row in mine],
        )
        LogEntry.objects.create(
            user=actor, content_type=ContentType.objects.get_for_model(ReservationGroup), object_id=str(group.pk),
            object_repr=group.order_number, action_flag=CHANGE,
            change_message=AUDIT_PREFIX + json.dumps({'reservations': mine}, ensure_ascii=False),
        )
        # The unfinished lesson pauses an unpaid deadline; paid or reported money is untouched.
        sync_group_payment_window(group)
    return [before for _, before in results]
