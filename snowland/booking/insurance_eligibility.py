"""SnowLand insurance eligibility for a learner's effective first lesson."""
from datetime import date

from Client.tenant_settings import minor_insurance_first_lesson_date

from .insurance_cutoff import STARTED_STATUSES, insurance_history_exists, insurance_was_submitted
from .lesson_member_origins import evidence_dates
from .insurance_identity import insurance_id_ready


RESIDENCY_KEY = 'insurance_residency'
RESIDENCY_CHOICES = ('resident', 'non_resident')
_ROLLOUT_DATE_UNSET = object()
LABELS = {
    'eligible': '符合',
    'under_15': '不投保：未滿 15 歲',
    'non_resident': '不投保：非台灣居民',
    'manual': '不投保：人工標記',
    'needs_manual_review': '資格需人工核對（已有投保紀錄）',
}


def _result(status, reason):
    return {'status': status, 'reason': reason, 'label': LABELS.get(reason, '待核對')}


def _iso_date(value):
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except (TypeError, ValueError):
        return None


def _under_15_on(birth_date, lesson_date):
    age = lesson_date.year - birth_date.year - ((lesson_date.month, lesson_date.day) < (birth_date.month, birth_date.day))
    return age < 15


def evaluate_insurance_eligibility(data, lesson_date, processing_status, *, has_history=False, first_covered_lesson=None):
    """Evaluate using the Taipei booking date and the learner's civil birth date."""
    if processing_status == 'ineligible':
        return _result('ineligible', 'manual')
    birth_date = _iso_date(data.get('birth_date'))

    reason = None
    if data.get(RESIDENCY_KEY) == 'non_resident':
        reason = 'non_resident'
    elif lesson_date and birth_date and birth_date <= lesson_date:
        if (first_covered_lesson is None or lesson_date < first_covered_lesson) and _under_15_on(birth_date, lesson_date):
            reason = 'under_15'
    if reason:
        if has_history or processing_status in STARTED_STATUSES:
            return _result('review', 'needs_manual_review')
        return _result('ineligible', reason)
    if not birth_date or (lesson_date and birth_date > lesson_date):
        return _result('review', 'missing_birth_date')
    if not lesson_date:
        return _result('review', 'missing_lesson_date')
    if not insurance_id_ready(data):
        return _result('review', 'residency_unknown')
    return _result('eligible', 'eligible')


def has_protected_insurance(member):
    return (member.insurance_processing_status in STARTED_STATUSES
            or (member.insurance_premium_amount or 0) > 0
            or insurance_history_exists(member))


def insurance_submission_locked(member):
    """Shared by cross-course copying and extra days: returning a status never unlocks a record."""
    return insurance_was_submitted(member) or has_protected_insurance(member)


def member_insurance_eligibility(member, *, data=None, dates=None, first_covered_lesson=_ROLLOUT_DATE_UNSET):
    """Return the eligibility payload and its reference date for SnowLand members."""
    tenant = member.reservation.group.client
    if tenant.internal_code != 'snowland':
        return None, None
    if first_covered_lesson is _ROLLOUT_DATE_UNSET:
        first_covered_lesson = minor_insurance_first_lesson_date(tenant)
    if dates is None:
        dates = evidence_dates(member)
    reference_date = min(dates, default=None)
    return evaluate_insurance_eligibility(
        (member.insurance_data or {}) if data is None else data,
        reference_date, member.insurance_processing_status,
        has_history=has_protected_insurance(member),
        first_covered_lesson=first_covered_lesson,
    ), reference_date


def insurance_exempt(eligibility):
    return bool(eligibility and eligibility['status'] == 'ineligible')


def insurance_operation_block(eligibility):
    if insurance_exempt(eligibility) or (eligibility and eligibility['reason'] == 'needs_manual_review'):
        return eligibility['label']
    return ''
