"""Which campus supplies the coaches for a lesson.

Normally the order's campus. A cross-campus move that kept the order on its original campus
leaves the lesson at another campus's resort; that campus is stored on the course group itself
(`Reservation.lesson_campus`) and is never inferred from the audit trail.
"""
from .models import Booking, OrderAmendment, Reservation

CROSS_CAMPUS_KEY = 'cross_campus'


def lesson_campus_id(group, resort_id=None, reservation_id=None):
    """Teaching campus of one course group. Without a saved group (a proposed destination) it is the group's campus."""
    campus_id = group.campus_id
    if not campus_id or not reservation_id or not getattr(group, 'pk', None):
        return campus_id
    stored = Reservation.all_objects.filter(pk=reservation_id, group_id=group.pk).values_list(
        'lesson_campus_id', flat=True).first()
    return stored or campus_id


def cross_campus_lessons(client_id):
    """Completed lessons of orders that went through a cross-campus move, for payroll eligibility."""
    return Booking.objects.live().filter(
        reservation__group__client_id=client_id, reservation__status='completed',
        reservation__group_id__in=OrderAmendment.all_objects.filter(
            group__client_id=client_id, before_snapshot__has_key=CROSS_CAMPUS_KEY,
        ).values('group_id'),
    )
