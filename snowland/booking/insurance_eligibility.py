"""SnowLand insurance eligibility for a learner's effective first lesson."""
from datetime import date

from .insurance_cutoff import (
    INSURANCE_EVER_SUBMITTED, STARTED_STATUSES, insurance_cutoff_date, insurance_history_exists, insurance_was_submitted,
)
from .lesson_member_origins import evidence_dates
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


def evaluate_insurance_eligibility(data, lesson_date, processing_status, *, cutoff=None, has_history=False):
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

    protected = has_history or processing_status in STARTED_STATUSES
    if data.get(RESIDENCY_KEY) == 'non_resident':
        if protected:
            return result('review', 'needs_manual_review')
        return result('ineligible', 'non_resident')
    if cutoff and lesson_date and birth_date and birth_date <= lesson_date <= cutoff and not protected:
        # Preserve the prior exclusion for closed intake. A saved form timestamp
        # by itself does not establish that the learner was submitted for insurance.
        age = lesson_date.year - birth_date.year - ((lesson_date.month, lesson_date.day) < (birth_date.month, birth_date.day))
        if age < 15:
            return result('ineligible', 'under_15')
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


def member_insurance_eligibility(member, *, data=None, dates=None, cutoff=None):
    """Return the eligibility payload and its reference date for SnowLand members."""
    tenant = member.reservation.group.client
    if tenant.internal_code != 'snowland':
        return None, None
    if dates is None:
        dates = evidence_dates(member)
    reference_date = min(dates, default=None)
    answers = member.pre_course_answers
    submitted = isinstance(answers, dict) and answers.get(INSURANCE_EVER_SUBMITTED) is True
    return evaluate_insurance_eligibility(
        (member.insurance_data or {}) if data is None else data,
        reference_date, member.insurance_processing_status,
        cutoff=(cutoff or insurance_cutoff_date(tenant)) if reference_date else None,
        has_history=submitted or has_protected_insurance(member),
    ), reference_date


def insurance_exempt(eligibility):
    return bool(eligibility and eligibility['status'] == 'ineligible')


def insurance_operation_block(eligibility):
    if insurance_exempt(eligibility) or (eligibility and eligibility['reason'] == 'needs_manual_review'):
        return eligibility['label']
    return ''
