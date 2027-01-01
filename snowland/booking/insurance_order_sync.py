"""Apply one saved insurance form to the same learner's places in the order's other course groups.

An order is a ReservationGroup and a course group is a Reservation. A place is matched only by the
bound LearnerProfile; names and the buyer's account never identify a person. An unbound place is
written only when the person filling the form selects it. Existing values are never replaced.
"""
import hashlib
from datetime import datetime, timedelta
import json

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .insurance_cutoff import (
    INSURANCE_ONLY_FIELDS, insurance_cutoff_date, insurance_intake_closed, preserve_insurance_intake,
)
from .insurance_eligibility import (
    RESIDENCY_KEY, insurance_operation_block, insurance_submission_locked, member_insurance_eligibility,
)
from .insurance_identity import identity_version, insurance_id_type_for_display, normalize_id_number
from .lesson_member_origins import current_origins, evidence_members, live_origins
from .models import Booking, MemberDetail, Reservation, ReservationGroup
from .participant_forms import GUARDIAN_AGE_LIMIT, insurance_details_complete, participant_age
from .pre_course_questions import required_answers_complete, validate_answers


PENDING_KEY = 'insurance_sync_pending'
# Counts the copies written into a place, so a draft opened before one cannot overwrite it.
FORM_VERSION_KEY = 'insurance_form_version'
STALE_FORM = '保險資料已由同訂單的其他課程更新，請重新載入後再填寫'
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
    'other_account': '同一訂單另有名額由其他帳號填寫，需承辦處理',
}
INVALID_SELECTION = '勾選的名額無法套用，請重新載入後再選擇'
DUPLICATE_SELECTION = '同一課程只能勾選一個名額給同一位學員'


def form_version(member):
    answers = member.pre_course_answers if isinstance(member.pre_course_answers, dict) else {}
    version = answers.get(FORM_VERSION_KEY)
    return version if type(version) is int else 0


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
    """Other evidence places in the order that still cover an open course group."""
    linked = live_origins().filter(original_member_id=OuterRef('pk')).exclude(booking__reservation__status='completed')
    legacy = Booking.objects.live().filter(reservation_id=OuterRef('reservation_id')).exclude(
        reservation__status__in=('cancelled', 'deleted', 'completed'),
    )
    mapped = current_origins().filter(booking__reservation_id=OuterRef('reservation_id'), booking__is_deleted=False)
    return evidence_members().filter(
        Exists(linked) | (Exists(legacy) & ~Exists(mapped)),
        reservation__group_id=source.reservation.group_id,
    ).exclude(reservation_id=source.reservation_id)


def _fillable_by(requester):
    """Same condition as the form itself: the place's own account or its guardian."""
    return Q(user=requester) | Q(guardian=requester)


def lock_order(group_id):
    """The one lock order for form saving and learner binding: order, course groups, places, each by id.

    Rows are locked by primary key without joins, because a joined locking read also locks the parent
    rows in whatever order MySQL visits them. Callers re-read and revalidate after this returns.
    """
    list(ReservationGroup.all_objects.select_for_update().filter(pk=group_id).values_list('pk', flat=True))
    for model, scope in ((Reservation, {'group_id': group_id}), (MemberDetail, {'reservation__group_id': group_id})):
        ids = list(model.all_objects.filter(**scope).values_list('pk', flat=True))
        list(model.all_objects.select_for_update().filter(pk__in=ids).order_by('pk').values_list('pk', flat=True))


def selected_places(source, requester, raw_ids):
    """Validate the ticked places. The caller holds lock_order. Raise before anything is written."""
    if raw_ids in (None, []):
        return set()
    if (not isinstance(raw_ids, list) or len(raw_ids) > 100
            or any(type(value) is not int or not 0 < value <= 9223372036854775807 for value in raw_ids)
            or len(set(raw_ids)) != len(raw_ids)):
        raise ValueError(INVALID_SELECTION)
    # Another order, another school or another account all look the same to the caller.
    places = list(_order_places(source).filter(_fillable_by(requester), pk__in=raw_ids).order_by('pk'))
    if len(places) != len(raw_ids):
        raise ValueError(INVALID_SELECTION)
    reservations = [place.reservation_id for place in places]
    if len(set(reservations)) != len(reservations):
        raise ValueError(DUPLICATE_SELECTION)
    learner_id = bound_learner_id(source)
    if learner_id:
        # A ticked place must still be unbound; one linked meanwhile needs a fresh page.
        if any(place.learner_id == learner_id for place in places):
            raise ValueError(INVALID_SELECTION)
        if _order_places(source).filter(reservation_id__in=reservations, learner_id=learner_id).exists():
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


def _definitions_differ(source, target):
    """Whether a stored answer was given to a question the source form defines differently."""
    section, current = _insurance_answers(source), _insurance_answers(target)
    if not any(value not in (None, '', []) for value in (section.get('answers') or {}).values()):
        return False  # Nothing would be merged.
    new = {question.get('key'): question for question in section.get('questions') or []}
    old = {question.get('key'): question for question in current.get('questions') or []}
    return any(
        value not in (None, '', []) and (old.get(key) is None or old.get(key) != new.get(key))
        for key, value in (current.get('answers') or {}).items()
    )


def _compare(source, target, *, snowland):
    """Return (fields to fill, whether answers are missing, whether any stored value differs)."""
    source_data, target_data = source.insurance_data or {}, target.insurance_data or {}
    if snowland and source_data.get(RESIDENCY_KEY) != 'non_resident':
        if id_type := insurance_id_type_for_display(source_data):
            source_data = {**source_data, 'id_type': id_type}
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
    conflict = conflict or _definitions_differ(source, target)
    for key, value in source_answers.items():
        if value in (None, '', []):
            continue
        if target_answers.get(key) in (None, '', []):
            missing_answers = True
        elif target_answers[key] != value:
            conflict = True
    return fills, missing_answers, conflict


def _locked(member):
    return member.insurance_processing_status != 'pending' or insurance_submission_locked(member)


def _apply_to(source, target, *, cutoff, snowland, guardian_id_required, first_covered_lesson):
    """Fill one place. Return 'applied', 'unchanged' or the reason it was left alone."""
    # A protected record is never reported as applied, even when its values already match.
    if _locked(target):
        return 'locked'
    fills, missing_answers, conflict = _compare(source, target, snowland=snowland)
    data = {**(target.insurance_data or {}), **fills}
    if snowland and any(key in fills for key in DOCUMENT_FIELDS):
        data['id_version'] = identity_version(target.insurance_data or {}) + 1
    eligibility, _ = member_insurance_eligibility(target, data=data, first_covered_lesson=first_covered_lesson)
    if first_covered_lesson and eligibility and eligibility['reason'] == 'under_15':
        return 'closed_under_15_intake'
    exempt = bool(insurance_operation_block(eligibility))
    answers = dict(target.pre_course_answers or {})
    copy_answers = missing_answers and not exempt
    if copy_answers:
        section, current = _insurance_answers(source), _insurance_answers(target)
        merged = dict(current.get('answers') or {})
        for key, value in (section.get('answers') or {}).items():
            if value not in (None, '', []) and merged.get(key) in (None, '', []):
                merged[key] = value
        answers['insurance'] = {**current, **section, 'answers': merged}
        # The merged result must still be a valid answer sheet for the questions it is stored with.
        try:
            validate_answers(section.get('questions') or [], merged)
        except ValueError:
            conflict = True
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
    if conflict:
        return 'conflict'
    # The signature covers the identity fields and the insurance questions and answers.
    if ((target.waiver_completed_at or target.waiver_signature)
            and (copy_answers or any(key in fills for key in SIGNER_FIELDS))):
        return 'signed'
    if ((not exempt or any(key in fills for key in INSURANCE_ONLY_FIELDS))
            and insurance_intake_closed(target, cutoff)):
        return 'cutoff'
    answers[FORM_VERSION_KEY] = form_version(target) + 1
    target.insurance_data = data
    if completes:
        target.insurance_completed_at = timezone.now()
    target.pre_course_answers = preserve_insurance_intake(target, answers)
    target.save(update_fields=['insurance_data', 'pre_course_answers', 'insurance_completed_at'])
    return 'applied'


def _pending(member):
    """Unresolved markers on this place, one per source place: {source id: {reason, at}}."""
    answers = member.pre_course_answers if isinstance(member.pre_course_answers, dict) else {}
    markers = answers.get(PENDING_KEY)
    # Deep copy: callers edit markers in place, and a shared inner dict would hide the change from _save_pending.
    if not isinstance(markers, dict):
        return {}
    return {key: dict(marker) if isinstance(marker, dict) else marker for key, marker in markers.items()}


def _save_pending(member, markers):
    if markers == _pending(member):
        return
    answers = dict(member.pre_course_answers or {})
    if markers:
        answers[PENDING_KEY] = markers
    else:
        answers.pop(PENDING_KEY, None)
    member.pre_course_answers = answers
    member.save(update_fields=['pre_course_answers'])


def _source_signature(source):
    """Fingerprint of what the source currently offers, so a changed conflict is a new marker."""
    section = _insurance_answers(source)
    raw = json.dumps([source.insurance_data or {}, section.get('answers') or {}], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _next_at(previous):
    """A write time strictly after the marker's previous one, so every re-confirmation is a new version."""
    now = timezone.now()
    try:
        last = datetime.fromisoformat(previous) if previous else None
    except ValueError:
        last = None
    if last is not None and timezone.is_naive(last):
        last = timezone.make_aware(last, timezone.utc)
    if last is not None and now <= last:
        now = last + timedelta(microseconds=1)
    return now.isoformat()


def _set_pending(member, source_id, reason, signature=''):
    """Raise or re-confirm a marker. Every call is a new version, even when nothing in it changed."""
    markers = _pending(member)
    current = markers.get(str(source_id)) or {}
    markers[str(source_id)] = {'reason': reason, 'at': _next_at(current.get('at')), 'sig': signature}
    _save_pending(member, markers)


def _drop_pending(member, source_id):
    markers = _pending(member)
    markers.pop(str(source_id), None)
    _save_pending(member, markers)


def marker_tokens(markers):
    """One token per marker (source and raise time), so a marker raised again is a different one."""
    return sorted(f"{key}:{(marker or {}).get('at') or ''}" for key, marker in markers.items())


def clear_pending(member, seen):
    """Staff reviewed exactly the markers they saw. Newer or re-raised markers stay queued.

    Returns True when markers remain that the staff member did not see.
    """
    markers = _pending(member)
    shown = set(seen)
    kept = {key: marker for key, marker in markers.items() if marker_tokens({key: marker})[0] not in shown}
    _save_pending(member, kept)
    return bool(kept)


def pending_notice(member):
    markers = _pending(member)
    if not markers:
        return None
    reasons = list(dict.fromkeys(
        markers[key].get('reason') for key in sorted(markers, key=lambda key: markers[key].get('at') or '')
    ))
    return {'reason': reasons[0], 'seen': marker_tokens(markers),
            'label': '；'.join(SKIP_MESSAGES.get(reason, '請核對跨課程的保險資料') for reason in reasons)}


def _resolve_own_pending(member):
    """Revalidate each source's marker and drop only those whose own conflict is gone."""
    markers = _pending(member)
    for source_id, marker in list(markers.items()):
        reason = marker.get('reason')
        if reason == 'other_account' or (reason == 'locked' and _locked(member)):
            continue
        origin = MemberDetail.objects.live().filter(
            pk=source_id, reservation__group_id=member.reservation.group_id,
        ).first()
        if not origin or (reason == 'bound_other' and member.learner_id != origin.learner_id):
            continue
        fills, missing_answers, conflict = _compare(
            origin, member, snowland=member.reservation.group.client.internal_code == 'snowland',
        )
        if not (fills or missing_answers or conflict):
            del markers[source_id]
        else:
            marker['at'] = _next_at(marker.get('at'))  # still open: confirmed again, so earlier pages are stale
    _save_pending(member, markers)


def _flag_for_staff(source, others):
    """Record on the filler's own place that places they may not fill need staff. Nothing else is stored."""
    if others:
        _set_pending(source, source.pk, 'other_account')
    elif (_pending(source).get(str(source.pk)) or {}).get('reason') == 'other_account':
        _drop_pending(source, source.pk)


def sync_order_insurance(source, requester, selected, *, source_complete, guardian_id_required, first_covered_lesson):
    """Copy a completed form across the order. The caller holds the tenant lock inside a transaction.

    The caller holds lock_order and has already run selected_places.
    """
    result = {'source_incomplete': False, 'applied': [], 'unchanged': [], 'skipped': [], 'needs_staff_count': 0}
    _resolve_own_pending(source)
    learner_id = bound_learner_id(source)
    match = Q(pk__in=selected)
    if learner_id:
        match |= Q(learner_id=learner_id)
    candidates = _order_places(source).filter(match)
    # Authorization comes first: other places are only counted, never written or identified.
    targets = list(candidates.filter(_fillable_by(requester)).order_by('pk'))
    others = candidates.exclude(pk__in=[target.pk for target in targets]).count() if learner_id else 0
    if not targets and not others:
        _flag_for_staff(source, 0)
        return result
    if not source_complete:
        result['source_incomplete'] = True
        return result
    result['needs_staff_count'] = others
    _flag_for_staff(source, others)
    client = source.reservation.group.client
    cutoff = insurance_cutoff_date(client)
    for target in targets:
        if target.learner_id and (target.learner_id != learner_id or bound_learner_id(target) != learner_id):
            outcome = 'bound_other'
        else:
            outcome = _apply_to(source, target, cutoff=cutoff, snowland=client.internal_code == 'snowland',
                                guardian_id_required=guardian_id_required, first_covered_lesson=first_covered_lesson)
        row = {'member_id': target.pk, 'reservation_id': target.reservation_id}
        if outcome in ('applied', 'unchanged'):
            # Only this source is settled; other sources' markers are rechecked against their own forms.
            _drop_pending(target, source.pk)
            _resolve_own_pending(target)
            result[outcome].append(row)
        elif outcome == 'closed_under_15_intake':
            result['skipped'].append({**row, 'reason': 'cutoff', 'message': SKIP_MESSAGES['cutoff']})
        else:
            _set_pending(target, source.pk, outcome, _source_signature(source))
            result['skipped'].append({**row, 'reason': outcome, 'message': SKIP_MESSAGES[outcome]})
    return result
