"""The one way to replace a reservation's coach or remove its designation.

Rule: when the assigned coach changes, or the designation is removed, a supplemented original
designation fee that was applied to the current fees goes back on record, because that amount belongs
to the coach the customer designated. Payroll reads a positive coach fee as a designation. Course
plus designation fee never changes, so the amount due stays the same. Fees recorded before a
supplement stay.

Application code calls assign_coach / clear_designation. The model layer (Reservation.save and
ReservationQuerySet.update) runs the same release for every other write, so Django Admin, a related
manager or a new caller cannot skip it. Locks are always taken reservation first, then lessons,
each by primary key.
"""
from django.apps import apps
from django.db import models, transaction
from django.db.models import F

from booking.fee_supplement import restored_snapshot
from snowland.soft_delete import SoftDeleteQuerySet

COACH_FIELDS = ('preferred_coach', 'preferred_coach_id')
DESIGNATION_FIELD = 'is_preferred_coach'
ASSIGNMENT_FIELDS = frozenset((*COACH_FIELDS, DESIGNATION_FIELD))


def assign_coach(reservation, coach, *, designated=None, **fields):
    """Give the reservation this coach (instance, id or None), writing only the named columns.

    designated=None keeps the designation flag. Other columns that change together go in fields.
    The instance receives the written values and the released fees, so a later save() stays correct.
    """
    with transaction.atomic():
        values = write_assignment(reservation.pk, coach, designated=designated, **fields)
        _reload_fees(reservation)
    if isinstance(coach, models.Model):
        reservation.preferred_coach = coach
    else:
        reservation.preferred_coach_id = values['preferred_coach_id']
    for name, value in values.items():
        if name != 'preferred_coach_id':
            setattr(reservation, name, value)


def write_assignment(pk, coach, *, designated=None, **fields):
    """assign_coach without touching an instance, for planners that reuse theirs after a rollback.

    Returns the written values.
    """
    values = {'preferred_coach_id': _coach_id(coach), **fields}
    if designated is not None:
        values[DESIGNATION_FIELD] = designated
    apps.get_model('booking', 'Reservation').all_objects.filter(pk=pk).update(**values)
    return values


def clear_designation(reservation, **fields):
    """Remove both the coach and the designation."""
    assign_coach(reservation, None, designated=False, **fields)


def lock_assignments(reservations):
    """Lock several reservations before reassigning them, in the shared order, and reload them.

    Call inside the transaction that writes the new assignments.
    """
    if not reservations:
        return
    model = apps.get_model('booking', 'Reservation')
    pks = [reservation.pk for reservation in reservations]
    list(model.all_objects.select_for_update().filter(pk__in=pks).order_by('pk').values_list('pk', flat=True))
    list(apps.get_model('booking', 'Booking').all_objects.select_for_update().filter(
        reservation_id__in=pks).order_by('pk').values_list('pk', flat=True))
    for reservation in reservations:
        reservation.refresh_from_db()


class ReservationQuerySet(SoftDeleteQuerySet):
    def update(self, **kwargs):
        if not ASSIGNMENT_FIELDS & kwargs.keys():
            return super().update(**kwargs)
        with transaction.atomic(using=self.db):
            pks = list(self.values_list('pk', flat=True))
            _release_changed(self.model, pks, kwargs)
            return super(ReservationQuerySet, self.filter(pk__in=pks)).update(**kwargs)


def save_with_release(reservation, update_fields, save):
    """Reservation.save() for an existing row that writes assignment columns."""
    written = ASSIGNMENT_FIELDS if update_fields is None else ASSIGNMENT_FIELDS & set(update_fields)
    if reservation.pk is None or not written:
        return save()
    values = {}
    if written & set(COACH_FIELDS):
        values['preferred_coach_id'] = reservation.preferred_coach_id
    if DESIGNATION_FIELD in written:
        values[DESIGNATION_FIELD] = reservation.is_preferred_coach
    with transaction.atomic():
        if _release_changed(type(reservation), [reservation.pk], values):
            # The instance still holds the split that was just released; never write it back.
            # To set new fees together with a new coach, call assign_coach first.
            _reload_fees(reservation)
        return save()


def _coach_id(value):
    if isinstance(value, models.Model):
        return value.pk
    return None if value in (None, '') else int(value)


def _changes(row, values):
    """Whether writing values replaces the coach or removes the designation."""
    for name in COACH_FIELDS:
        if name in values:
            value = values[name]
            # A database expression cannot be compared, so it counts as a change.
            if hasattr(value, 'resolve_expression') or _coach_id(value) != row['preferred_coach_id']:
                return True
    # Anything but True removes an existing designation, including an expression.
    return row[DESIGNATION_FIELD] and values.get(DESIGNATION_FIELD, True) is not True


def _release_changed(model, pks, values):
    """Move applied supplements back on record for the rows the write will change.

    Runs inside the caller's transaction, before the assignment is written. Returns the changed
    primary keys that had something to release. Writing the same values again releases nothing.
    """
    rows = model.all_objects.select_for_update().filter(pk__in=pks).order_by('pk').values(
        'pk', 'preferred_coach_id', DESIGNATION_FIELD)
    changed = [row['pk'] for row in rows if _changes(row, values)]
    if not changed:
        return []
    booking_model = apps.get_model('booking', 'Booking')
    moved = {}
    lessons = booking_model.all_objects.select_for_update().filter(
        reservation_id__in=changed, is_deleted=False).order_by('pk')
    for lesson in lessons:
        snapshot, shift = restored_snapshot(lesson.fee_snapshot)
        if shift:
            booking_model.all_objects.filter(pk=lesson.pk).update(fee_snapshot=snapshot)
            moved[lesson.reservation_id] = moved.get(lesson.reservation_id, 0) + shift
    for pk, total in moved.items():
        model.all_objects.filter(pk=pk).update(
            course_fee=F('course_fee') + total, coach_fee=F('coach_fee') - total)
    return list(moved)


def _reload_fees(reservation):
    fees = type(reservation).all_objects.filter(pk=reservation.pk).values('course_fee', 'coach_fee').get()
    reservation.course_fee, reservation.coach_fee = fees['course_fee'], fees['coach_fee']
