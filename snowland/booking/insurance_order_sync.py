"""Apply one saved insurance form to the same learner's places in the order's other course groups.

An order is a ReservationGroup and a course group is a Reservation. A place is matched only by the
bound LearnerProfile; names and the buyer's account never identify a person. An unbound place is
written only when the person filling the form selects it. Existing values are never replaced.
"""
from django.db.models import Q
from django.utils import timezone

from .insurance_cutoff import (
    INSURANCE_ONLY_FIELDS, insurance_cutoff_date, insurance_history_exists, insurance_intake_closed,
    preserve_insurance_intake,
)
from .insurance_eligibility import RESIDENCY_KEY, insurance_operation_block, member_insurance_eligibility
from .insurance_identity import identity_version, normalize_id_number
from .models import MemberDetail
from .participant_forms import GUARDIAN_AGE_LIMIT, insurance_details_complete, participant_age
from .pre_course_questions import required_answers_complete


PENDING_KEY = 'insurance_sync_pending'
INACTIVE_STATUSES = ('cancelled', 'deleted', 'completed')
SIGNER_FIELDS = (
    'full_name', 'birth_date', 'waiver_signer_role', 'guardian_name', 'guardian_relationship', 'guardian_id_number',
)
DOCUMENT_FIELDS = ('id_type', 'id_number')
SHARED_FIELDS = SIGNER_FIELDS + DOCUMENT_FIELDS + (
    'nickname', 'phone', 'email', 'address', 'emergency_contact', 'emergency_phone', RESIDENCY_KEY,
)
SKIP_MESSAGES = {
    'locked': '這個名額已有投保進度或保費紀錄，未變更',
    'conflict': '這個名額已填的資料不同，未覆寫',
    'signed': '這個名額已簽署聲明書，未變更簽署相關資料',
    'cutoff': '這個名額已超過加保截止時間，未變更',
    'bound_other': '這個名額已連結其他學員，未變更',
    'other_account': '這個名額由其他帳號填寫，未變更',
}
INVALID_SELECTION = '勾選的名額無法套用，請重新載入後再選擇'
DUPLICATE_SELECTION = '同一課程只能勾選一個名額給同一位學員'


def bound_learner_id(member):
    """The learner identity of a place, only while the profile still belongs to that place's account."""
    if not member.learner_id:
        return None
    learner = member.learner
    if (learner.client_id != member.reservation.group.client_id
            or learner.owner_id != (member.guardian_id or member.user_id)):
        return None
    return member.learner_id


def _order_places(source):
    """Active places in the same order but in other, still open course groups."""
    return MemberDetail.objects.live().filter(
        reservation__group_id=source.reservation.group_id,
    ).exclude(reservation_id=source.reservation_id).exclude(reservation__status__in=INACTIVE_STATUSES)


def selected_places(source, requester, raw_ids):
    """Validate the places the person ticked. Raise before anything is written."""
    if raw_ids in (None, []):
        return set()
    if (not isinstance(raw_ids, list) or len(raw_ids) > 100
            or any(type(value) is not int or not 0 < value <= 9223372036854775807 for value in raw_ids)
            or len(set(raw_ids)) != len(raw_ids)):
        raise ValueError(INVALID_SELECTION)
    # Another order, another school or another account all look the same to the caller.
    places = list(_order_places(source).filter(Q(user=requester) | Q(guardian=requester), pk__in=raw_ids))
    if len(places) != len(raw_ids):
        raise ValueError(INVALID_SELECTION)
    reservations = [place.reservation_id for place in places]
    if len(set(reservations)) != len(reservations):
        raise ValueError(DUPLICATE_SELECTION)
    learner_id = bound_learner_id(source)
    if learner_id and any(
        place.learner_id != learner_id and _order_places(source).filter(
            reservation_id=place.reservation_id, learner_id=learner_id,
        ).exists() for place in places
    ):
        raise ValueError(DUPLICATE_SELECTION)
    return set(raw_ids)


def _text(data, key):
    value = data.get(key)
    if key == 'id_number':
        return normalize_id_number(value)
    return str(value or '').strip()


def _insurance_answers(member):
    answers = member.pre_course_answers if isinstance(member.pre_course_answers, dict) else {}
    section = answers.get('insurance')
    return section if isinstance(section, dict) else {}


def _compare(source, target):
    """Return (fields to fill, whether answers are missing, whether any stored value differs)."""
    source_data, target_data = source.insurance_data or {}, target.insurance_data or {}
    fills, conflict = {}, False
    for key in SHARED_FIELDS:
        value, current = _text(source_data, key), _text(target_data, key)
        if not value:
            continue
        if not current:
            fills[key] = source_data[key]
        elif current != value:
            conflict = True
    # A non-resident form holds no document, so a document on the other place contradicts it.
    if source_data.get(RESIDENCY_KEY) == 'non_resident' and _text(target_data, 'id_number'):
        conflict = True
    source_answers = _insurance_answers(source).get('answers') or {}
    target_answers = _insurance_answers(target).get('answers') or {}
    missing_answers = False
    for key, value in source_answers.items():
        if value in (None, '', []):
            continue
        if target_answers.get(key) in (None, '', []):
            missing_answers = True
        elif target_answers[key] != value:
            conflict = True
    return fills, missing_answers, conflict


def _locked(member):
    return (member.insurance_processing_status != 'pending'
            or (member.insurance_premium_amount or 0) > 0
            or insurance_history_exists(member))


def _apply_to(source, target, *, cutoff, snowland, guardian_id_required):
    """Fill one place. Return 'applied', 'unchanged' or the reason it was left alone."""
    fills, missing_answers, conflict = _compare(source, target)
    data = {**(target.insurance_data or {}), **fills}
    if snowland and any(key in fills for key in DOCUMENT_FIELDS):
        data['id_version'] = identity_version(target.insurance_data or {}) + 1
    eligibility, _ = member_insurance_eligibility(target, data=data)
    exempt = bool(insurance_operation_block(eligibility))
    answers = dict(target.pre_course_answers or {})
    copy_answers = missing_answers and not exempt
    if copy_answers:
        section = _insurance_answers(source)
        answers['insurance'] = {
            **section,
            'answers': {**(_insurance_answers(target).get('answers') or {}), **(section.get('answers') or {})},
        }
    complete = False
    if not exempt:
        section = answers.get('insurance') or {}
        try:
            age = participant_age(data.get('birth_date'))
        except ValueError:
            age = None
        guardian_missing = (guardian_id_required and age is not None and age < GUARDIAN_AGE_LIMIT
                            and not _text(data, 'guardian_id_number'))
        complete = (not guardian_missing and insurance_details_complete(data, require_valid_id=snowland)
                    and required_answers_complete(section.get('questions') or [], section.get('answers') or {}))
    completes = complete and not target.insurance_completed_at
    if not (fills or copy_answers or completes or conflict):
        return 'unchanged'
    if _locked(target):
        return 'locked'
    if conflict:
        return 'conflict'
    if target.waiver_completed_at and any(key in fills for key in SIGNER_FIELDS):
        return 'signed'
    if ((not exempt or any(key in fills for key in INSURANCE_ONLY_FIELDS))
            and insurance_intake_closed(target, cutoff)):
        return 'cutoff'
    answers.pop(PENDING_KEY, None)
    target.insurance_data = data
    if completes:
        target.insurance_completed_at = timezone.now()
    target.pre_course_answers = preserve_insurance_intake(target, answers)
    target.save(update_fields=['insurance_data', 'pre_course_answers', 'insurance_completed_at'])
    return 'applied'


def _set_pending(member, marker):
    answers = dict(member.pre_course_answers or {})
    current = answers.get(PENDING_KEY)
    if marker is None:
        if current is None:
            return
        del answers[PENDING_KEY]
    else:
        if current and all(current.get(key) == marker[key] for key in ('reason', 'source_member_id')):
            return
        answers[PENDING_KEY] = {**marker, 'at': timezone.now().isoformat()}
    member.pre_course_answers = answers
    member.save(update_fields=['pre_course_answers'])


def clear_pending(member):
    _set_pending(member, None)


def pending_notice(member):
    answers = member.pre_course_answers if isinstance(member.pre_course_answers, dict) else {}
    marker = answers.get(PENDING_KEY)
    if not isinstance(marker, dict):
        return None
    reason = marker.get('reason')
    return {'reason': reason, 'label': SKIP_MESSAGES.get(reason, '請核對跨課程的保險資料')}


def _resolve_own_pending(member):
    """Drop this place's marker once its values no longer differ from the form that raised it."""
    marker = (member.pre_course_answers or {}).get(PENDING_KEY)
    if not isinstance(marker, dict):
        return
    origin = MemberDetail.objects.live().filter(
        pk=marker.get('source_member_id'), reservation__group_id=member.reservation.group_id,
    ).first()
    if origin:
        fills, missing_answers, conflict = _compare(origin, member)
        if not (fills or missing_answers or conflict):
            clear_pending(member)


def sync_order_insurance(source, requester, selected, *, source_complete, guardian_id_required):
    """Copy a completed form across the order. The caller holds the tenant lock inside a transaction."""
    result = {'source_incomplete': False, 'applied': [], 'unchanged': [], 'skipped': []}
    _resolve_own_pending(source)
    learner_id = bound_learner_id(source)
    match = Q(pk__in=selected)
    if learner_id:
        match |= Q(learner_id=learner_id)
    targets = list(_order_places(source).filter(match).select_for_update().order_by('pk'))
    if not targets:
        return result
    if not source_complete:
        result['source_incomplete'] = True
        return result
    client = source.reservation.group.client
    cutoff = insurance_cutoff_date(client)
    for target in targets:
        if target.learner_id and (target.learner_id != learner_id or bound_learner_id(target) != learner_id):
            outcome = 'bound_other'
        elif requester.pk not in (target.user_id, target.guardian_id):
            outcome = 'other_account'
        else:
            outcome = _apply_to(source, target, cutoff=cutoff, snowland=client.internal_code == 'snowland',
                                guardian_id_required=guardian_id_required)
        row = {'member_id': target.pk, 'reservation_id': target.reservation_id}
        if outcome in ('applied', 'unchanged'):
            clear_pending(target)
            result[outcome].append(row)
        else:
            _set_pending(target, {'reason': outcome, 'source_member_id': source.pk})
            result['skipped'].append({**row, 'reason': outcome, 'message': SKIP_MESSAGES[outcome]})
    return result
