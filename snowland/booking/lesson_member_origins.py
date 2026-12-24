"""Resolve per-lesson evidence without changing its original MemberDetail."""

from django.db.models import Exists, F, OuterRef, Prefetch, Q, Subquery

from .models import Booking, LessonMemberOrigin, MemberDetail


def has_reconciled_lessons(reservation):
    return LessonMemberOrigin.objects.filter(booking__reservation=reservation).exists()


def has_member_origins(reservation, group_ids):
    """這筆預約帶有逐堂來源，或任一訂單是已核對組。"""
    return LessonMemberOrigin.objects.filter(
        Q(booking__reservation=reservation) | Q(original_reservation=reservation)
        | Q(booking__reservation__group_id__in=group_ids) | Q(revision__group_id__in=group_ids)
    ).exists()


def current_origins():
    # Select a whole version per booking, never mix the seats of two operations.
    latest = LessonMemberOrigin.objects.filter(booking_id=OuterRef('booking_id')).order_by('-revision__version')
    return LessonMemberOrigin.objects.filter(revision_id=Subquery(latest.values('revision_id')[:1]))


def live_origins():
    return current_origins().filter(
        Booking.live_filter('booking'),
        booking__reservation__group_id=F('revision__group_id'),
        original_member__reservation__group_id=F('revision__group_id'),
        original_member__is_deleted=False, original_member__is_active=True,
    ).exclude(booking__reservation__status__in=('cancelled', 'deleted'))


def origins_for_booking(booking):
    return current_origins().filter(
        booking=booking, revision__group_id=booking.reservation.group_id,
    ).select_related('original_member', 'logical_member').order_by('logical_member_id')


def members_for_booking(booking):
    """Use the original records of this booking, including a soft-deleted parent.

    A legacy booking without any provenance continues to use its own reservation.
    An archived original record is retained for history but isn't a live learner.
    """
    current = current_origins().filter(booking=booking)
    if not current.exists():
        if current_origins().filter(booking__reservation_id=booking.reservation_id, booking__is_deleted=False).exists():
            # A new/unmapped lesson in a reconciled group has no known origin.
            # Reusing a confirmed form from another lesson would fabricate evidence.
            return MemberDetail.all_objects.none()
        return booking.reservation.members.live()
    return MemberDetail.all_objects.filter(
        pk__in=current.filter(revision__group_id=booking.reservation.group_id).values('original_member_id'),
        is_active=True, is_deleted=False, reservation__group_id=booking.reservation.group_id,
    )


def evidence_members():
    """Original records still associated with live lessons, plus legacy places."""
    linked = live_origins().filter(original_member_id=OuterRef('pk'))
    mapped = live_origins().filter(logical_member_id=OuterRef('pk'))
    return MemberDetail.all_objects.filter(
        (Q(MemberDetail.live_filter(), lesson_source__isnull=True) & ~Exists(mapped)) | Exists(linked),
        is_active=True, is_deleted=False,
    )


def prefetch_member_origins(queryset):
    return queryset.prefetch_related(Prefetch(
        'original_lesson_origins', queryset=live_origins().select_related('booking'), to_attr='live_lesson_origins',
    ), Prefetch(
        'reservation__bookings', queryset=Booking.objects.annotate(
            has_member_origins=Exists(LessonMemberOrigin.objects.filter(booking_id=OuterRef('pk'))),
        ),
    ))


def evidence_dates(member):
    """Return only the dates of this member's original evidence after reconciliation."""
    if hasattr(member, 'live_lesson_origins'):
        origins = member.live_lesson_origins
    else:
        origins = list(live_origins().filter(original_member=member).select_related('booking'))
    if origins:
        return sorted({row.booking.date for row in origins})
    if member.reservation.is_deleted or member.reservation.status in ('cancelled', 'deleted'):
        return []
    # A legacy reservation without links keeps the existing dates. Mapped
    # bookings with no link to this record cannot carry its confirmation.
    bookings = [row for row in member.reservation.bookings.all() if not row.is_deleted]
    if not bookings:
        return []
    if all(hasattr(row, 'has_member_origins') for row in bookings):
        return [] if any(row.has_member_origins for row in bookings) else sorted({row.date for row in bookings})
    mapped = set(current_origins().filter(booking_id__in=[row.pk for row in bookings]).values_list('booking_id', flat=True))
    return [] if mapped else sorted({row.date for row in bookings})


def evidence_bookings(member):
    """Resolve the current live lessons without using a historical parent's dates."""
    links = live_origins().filter(original_member=member)
    mapped = LessonMemberOrigin.objects.filter(booking__reservation_id=OuterRef('reservation_id'), booking__is_deleted=False)
    return Booking.objects.live().filter(
        Q(pk__in=links.values('booking_id')) | (Q(reservation_id=member.reservation_id) & ~Exists(mapped)),
    ).exclude(reservation__status__in=('cancelled', 'deleted')).select_related('reservation')


def _booking_origins(reservation, bookings):
    current = live_origins().filter(revision__group_id=reservation.group.pk)
    ids = {getattr(booking, 'pk', None) for booking in bookings} - {None}
    mapped = {}
    for booking_id, origin_id in current.filter(booking_id__in=ids).values_list('booking_id', 'original_reservation_id'):
        mapped.setdefault(booking_id, set()).add(origin_id)
    # Amendment previews use proposed lessons without IDs. Conservatively use
    # the source reservation's complete set of original groups for those slots.
    fallback = set(current.filter(booking__reservation_id=reservation.pk).values_list('original_reservation_id', flat=True))
    return [mapped.get(getattr(booking, 'pk', None), fallback) for booking in bookings]


def origin_day_keys(reservation, bookings):
    """The same provenance used by the fixed-coach guard, for a tentative solution."""
    return {(origin, booking.date) for booking, origins in zip(bookings, _booking_origins(reservation, bookings))
            for origin in origins}


def conflicting_origin_slots(reservation, bookings, slots, coach_id, *, released_reservations=()):
    """A split must preserve one coach for each original group on its lesson day."""
    if not reservation.pk:
        return set()
    current = live_origins().filter(revision__group_id=reservation.group.pk)
    ids = {getattr(booking, 'pk', None) for booking in bookings} - {None}
    others = current.filter(booking__date__in={slot[0] for slot in slots}, booking__is_scheduled=True).exclude(
        booking__reservation_id=reservation.pk,
    ).exclude(booking__reservation_id__in=released_reservations).exclude(booking_id__in=ids).exclude(booking__reservation__preferred_coach_id=coach_id)
    occupied = set(others.values_list('original_reservation_id', 'booking__date'))
    return {slot for origins, slot in zip(_booking_origins(reservation, bookings), slots)
            if any((origin, slot[0]) in occupied for origin in origins)}


def has_origin_day_coach_conflict(group):
    """Check the final assignment state, including multiple changes in one save."""
    origins = {}
    reservation_origins = {}
    for booking_id, reservation_id, original_id in live_origins().filter(revision__group=group).values_list(
        'booking_id', 'booking__reservation_id', 'original_reservation_id',
    ):
        origins.setdefault(booking_id, set()).add(original_id)
        reservation_origins.setdefault(reservation_id, set()).add(original_id)
    if not origins:
        return False
    assigned = {}
    for booking_id, reservation_id, day, coach_id in Booking.objects.live().filter(
        reservation__group=group, is_scheduled=True, reservation__preferred_coach__isnull=False,
        reservation_id__in=reservation_origins,
    ).exclude(reservation__status__in=('cancelled', 'deleted')).values_list(
        'pk', 'reservation_id', 'date', 'reservation__preferred_coach_id',
    ):
        # Newly added lessons without provenance must not bypass the staffing
        # rule. Treat all known origins of their current group as possible for
        # the check only; do not store inferred provenance.
        for original_id in origins.get(booking_id, reservation_origins[reservation_id]):
            key = (original_id, day)
            if key in assigned and assigned[key] != coach_id:
                return True
            assigned[key] = coach_id
    return False
