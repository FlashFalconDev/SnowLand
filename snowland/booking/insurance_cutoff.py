from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db.models import Exists, OuterRef
from django.utils import timezone

from Client.tenant_settings import insurance_cutoff_days

from .insurance_identity import identity_deductions
from .models import MemberCourseDocumentRevision
from .lesson_member_origins import evidence_dates, live_origins


INSURANCE_CUTOFF_MESSAGE = '已超過加保截止時間，無法新增保險。'
INSURANCE_ONLY_FIELDS = ('id_type', 'id_number', 'address')
INSURANCE_INTAKE_STARTED = 'insurance_intake_started'
# True once a place was submitted or insured; False when tracked processing never reached that.
INSURANCE_EVER_SUBMITTED = 'insurance_ever_submitted'
INSURANCE_COURSE_CHANGE_REVIEW = 'insurance_course_change_review'
STARTED_STATUSES = ('processing', 'insured')
TAIPEI = ZoneInfo('Asia/Taipei')


def insurance_cutoff_date(tenant):
    return timezone.localdate(timezone=TAIPEI) + timedelta(days=insurance_cutoff_days(tenant))


def insurance_course_dates(reservation):
    if reservation.status in {'cancelled', 'deleted'}:
        return []
    # The reverse booking manager includes archived rows, even when prefetched.
    return sorted({booking.date for booking in reservation.bookings.all() if not booking.is_deleted})


def _has_current_intake_evidence(member):
    answers = member.pre_course_answers
    return (
        (isinstance(answers, dict) and answers.get(INSURANCE_INTAKE_STARTED) is True)
        or bool(member.insurance_completed_at)
        or (member.insurance_premium_amount or 0) > 0
        or member.insurance_processing_status in STARTED_STATUSES
    )


def preserve_insurance_intake(member, answers):
    """Carry forward proof before a form or processing change clears the original fields."""
    if _has_current_intake_evidence(member):
        answers = {**(answers if isinstance(answers, dict) else {}), INSURANCE_INTAKE_STARTED: True}
    if isinstance(member.pre_course_answers, dict) and member.pre_course_answers.get(INSURANCE_COURSE_CHANGE_REVIEW) is True:
        answers = {**(answers if isinstance(answers, dict) else {}), INSURANCE_COURSE_CHANGE_REVIEW: True}
    stored = _stored_submission(member)
    if member.insurance_processing_status in STARTED_STATUSES:
        stored = True
    if stored is not None:
        answers = {**(answers if isinstance(answers, dict) else {}), INSURANCE_EVER_SUBMITTED: stored}
    return answers


def _stored_submission(member):
    answers = member.pre_course_answers
    value = answers.get(INSURANCE_EVER_SUBMITTED) if isinstance(answers, dict) else None
    return value if isinstance(value, bool) else None


def record_insurance_processing(member, answers, next_status):
    """Call before a processing change overwrites the member's status and update time."""
    answers = preserve_insurance_intake(member, answers)
    answers = dict(answers) if isinstance(answers, dict) else {}
    if next_status in STARTED_STATUSES:
        answers[INSURANCE_EVER_SUBMITTED] = True
    elif INSURANCE_EVER_SUBMITTED not in answers and member.insurance_processing_updated_at is None:
        answers[INSURANCE_EVER_SUBMITTED] = False
    return answers


def insurance_was_submitted(member):
    """Rows processed before submissions were tracked stay protected for staff to check."""
    stored = _stored_submission(member)
    return stored if stored is not None else member.insurance_processing_updated_at is not None


def _course_insurance_history(member_id):
    from django.db.models import Q

    linked = live_origins().filter(original_member_id=OuterRef('member_id'))
    return MemberCourseDocumentRevision.all_objects.filter(
        Q(MemberCourseDocumentRevision.live_filter()) | Q(is_deleted=False, revision__is_deleted=False) & Exists(linked),
        member_id=member_id, snapshot__insurance_processing_status__in=STARTED_STATUSES,
    )


def with_insurance_history(queryset):
    return queryset.annotate(_has_insurance_history=(
        Exists(_course_insurance_history(OuterRef('pk')))
        | Exists(identity_deductions(OuterRef('reservation__group__client_id')).filter(member_record_id=OuterRef('pk')))
    ))


def insurance_history_exists(member):
    if hasattr(member, '_has_insurance_history'):
        return member._has_insurance_history
    return member.pk is not None and (
        _course_insurance_history(member.pk).exists()
        or identity_deductions(member.reservation.group.client_id).filter(member_record_id=member.pk).exists()
    )


def insurance_intake_closed(member, cutoff, *, dates=None):
    if _has_current_intake_evidence(member):
        return False
    if dates is None:
        dates = evidence_dates(member)
    if not dates or min(dates) > cutoff:
        return False
    return not insurance_history_exists(member)


def changes_insurance_fields(submitted, previous):
    if not isinstance(submitted, dict):
        return False
    previous = previous if isinstance(previous, dict) else {}
    return any(
        str(submitted.get(key) or '').strip() not in ('', str(previous.get(key) or '').strip())
        for key in INSURANCE_ONLY_FIELDS
    )
