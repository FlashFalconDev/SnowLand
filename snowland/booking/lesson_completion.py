from .learning_portal import private_lesson_photo
from .lesson_member_origins import members_for_booking
from .models import CourseEvaluation, OrderRevision
from .split_history import started_in_undivided_group


LESSON_COMPLETION_KEY = 'completed_lessons'


def required_completion_evidence(bookings, cutoff, legacy_slots=()):
    # Booking.date is the resort's local calendar date, not the UTC date.
    if cutoff is None or not bookings or min(lesson.date for lesson in bookings) < cutoff:
        return set()
    return {lesson.pk for lesson in bookings if (
        lesson.pk, lesson.date.isoformat(), lesson.start_time.strftime('%H:%M'), lesson.end_time.strftime('%H:%M'),
    ) not in legacy_slots and not started_in_undivided_group(lesson, cutoff)}


def completion_evidence_mode(bookings, required):
    if not required:
        return 'legacy'
    return 'evidence' if len(required) == len(bookings) else 'mixed'


def sealed_lesson_records(booking):
    snapshots = OrderRevision.objects.filter(
        group_id=booking.reservation.group_id, snapshot__has_key=LESSON_COMPLETION_KEY,
    ).values_list('snapshot', flat=True)
    return (record for snapshot in snapshots for record in snapshot[LESSON_COMPLETION_KEY]
            if record['booking_id'] == booking.pk)


def is_sealed_assessment(evaluation):
    return any(evaluation.pk in record['assessment_ids'] for record in sealed_lesson_records(evaluation.booking))


def lesson_completion_evidence(booking):
    members = set(members_for_booking(booking).filter(is_active=True).values_list('pk', flat=True))
    evaluations = dict(CourseEvaluation.objects.live().filter(
        booking=booking, member_id__in=members, completed_at__isnull=False,
    ).values_list('member_id', 'pk'))
    photo = private_lesson_photo(booking)
    content = (booking.teaching_content or '').strip()
    missing = []
    if not content:
        missing.append('當次教學內容')
    if members.difference(evaluations):
        missing.append('學員評量')
    if photo is None:
        missing.append('本堂私有照片')
    return missing, {
        'booking_id': booking.pk,
        'teaching_content': content,
        'assessment_ids': sorted(evaluations.values()),
        'photo': photo,
    }
