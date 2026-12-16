"""SnowLand insurance eligibility for the current course, independent of intake cutoff."""
from datetime import date

from .insurance_cutoff import (
    STARTED_STATUSES, insurance_course_dates, insurance_history_exists, insurance_was_submitted,
)
from .insurance_identity import insurance_id_ready


RESIDENCY_KEY = 'insurance_residency'
RESIDENCY_CHOICES = ('resident', 'non_resident')
LABELS = {
    'eligible': '符合',
    'under_15': '不投保：未滿 15 歲',
    'non_resident': '不投保：非台灣居民',
    'manual': '不投保：人工標記',
    'needs_manual_review': '資格需人工核對（已有投保紀錄）',
}


def evaluate_insurance_eligibility(data, lesson_date, processing_status, *, has_history=False):
    """Evaluate using the Taipei booking date and the learner's civil birth date."""
    def result(status, reason):
        return {'status': status, 'reason': reason, 'label': LABELS.get(reason, '待核對')}

    if processing_status == 'ineligible':
        return result('ineligible', 'manual')
    try:
        birth = data.get('birth_date') or ''
        birth_date = date.fromisoformat(birth)
        if birth_date.isoformat() != birth:
            birth_date = None
    except (TypeError, ValueError):
        birth_date = None

    reason = None
    # A known exclusion applies even if other answers are still missing.
    if data.get(RESIDENCY_KEY) == 'non_resident':
        reason = 'non_resident'
    elif lesson_date and birth_date and birth_date <= lesson_date:
        # Comparing month/day gives February 29 birthdays a March 1 anniversary
        # in non-leap years. The learner qualifies on the 15th birthday itself.
        age = lesson_date.year - birth_date.year - ((lesson_date.month, lesson_date.day) < (birth_date.month, birth_date.day))
        if age < 15:
            reason = 'under_15'
    if reason:
        if has_history or processing_status in STARTED_STATUSES:
            return result('review', 'needs_manual_review')
        return result('ineligible', reason)
    if not birth_date or (lesson_date and birth_date > lesson_date):
        return result('review', 'missing_birth_date')
    if not lesson_date:
        return result('review', 'missing_lesson_date')
    if not insurance_id_ready(data):
        return result('review', 'residency_unknown')
    return result('eligible', 'eligible')


def has_protected_insurance(member):
    return (member.insurance_processing_status in STARTED_STATUSES
            or (member.insurance_premium_amount or 0) > 0
            or insurance_history_exists(member))


def insurance_submission_locked(member):
    """Shared by cross-course copying and extra days: returning a status never unlocks a record."""
    return insurance_was_submitted(member) or has_protected_insurance(member)


def member_insurance_eligibility(member, *, data=None, dates=None):
    """Return the eligibility payload and its reference date for SnowLand members."""
    if member.reservation.group.client.internal_code != 'snowland':
        return None, None
    if dates is None:
        dates = insurance_course_dates(member.reservation)
    reference_date = min(dates, default=None)
    return evaluate_insurance_eligibility(
        (member.insurance_data or {}) if data is None else data,
        reference_date, member.insurance_processing_status, has_history=has_protected_insurance(member),
    ), reference_date


def insurance_exempt(eligibility):
    return bool(eligibility and eligibility['status'] == 'ineligible')


def insurance_operation_block(eligibility):
    if insurance_exempt(eligibility) or (eligibility and eligibility['reason'] == 'needs_manual_review'):
        return eligibility['label']
    return ''
