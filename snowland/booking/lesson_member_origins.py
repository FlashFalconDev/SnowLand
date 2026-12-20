"""Resolve per-lesson evidence without changing its original MemberDetail."""

from django.db.models import Exists, F, OuterRef, Prefetch, Q, Subquery

from .models import Booking, LessonMemberOrigin, MemberDetail


def has_reconciled_lessons(reservation):
    return LessonMemberOrigin.objects.filter(booking__reservation=reservation).exists()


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
    return MemberDetail.all_objects.filter(
        (Q(MemberDetail.live_filter(), lesson_source__isnull=True) | Exists(linked)),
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
