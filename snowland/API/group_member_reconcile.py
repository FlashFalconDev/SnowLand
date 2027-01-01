"""Manual identity matching and versioned provenance for order group merging."""

from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Max
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables
from datetime import date
import json

from booking.insurance_identity import insurance_id_valid, normalize_id_number
from booking.insurance_eligibility import insurance_operation_block, member_insurance_eligibility
from booking.lesson_member_origins import live_origins, origins_for_booking
from booking.models import (
    Booking, InsuranceIdentityCorrection, LearnerProfile, LessonMemberOrigin, MemberCourseDocumentRevision,
    MemberDetail, MemberWaiverSignature, OrderRevision,
)
from booking.insurance_ledger_models import InsuranceLedgerEntry

from .order_group_merge import MergeBlocked, REVISION_REASON


EVIDENCE_KIND = 'learner_profile'
DOCUMENT_EVIDENCE_KIND = 'insurance_document'
PREVIEW_SALT = 'order-group-member-reconcile'
PREVIEW_MAX_AGE = 15 * 60


def _verified_profile(member, profiles, tenant_id):
    if not member.learner_id:
        return None
    profile = profiles.get(member.learner_id)
    if not profile or profile.client_id != tenant_id or profile.owner_id != (member.guardian_id or member.user_id):
        raise MergeBlocked('學員尚無可核實的同租戶學員檔案，請核對身分後再試')
    return profile


@sensitive_variables()
def _document_key(member, tenant):
    # This is only the identity evidence already available to SnowLand's
    # insurance operators. Do not return or persist its underlying contents.
    data = member.insurance_data or {}
    if (tenant.internal_code != 'snowland'
            or not (member.insurance_completed_at or member.insurance_processing_status == 'insured')
            or insurance_operation_block(member_insurance_eligibility(member)[0])):
        return None
    return _document_identity_key(data)


@sensitive_variables()
def _document_identity_key(data):
    # Order reconciliation still requires an explicitly stored document type.
    if not isinstance(data, dict) or not insurance_id_valid(data.get('id_type'), data.get('id_number')):
        return None
    birth_date = data.get('birth_date')
    name = data.get('full_name')
    try:
        if date.fromisoformat(birth_date).isoformat() != birth_date:
            return None
    except (TypeError, ValueError):
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    return data['id_type'], normalize_id_number(data['id_number']), birth_date, name.strip().casefold()


@sensitive_variables()
def verified_origin_identity(member, group):
    """A new lesson may have a verified identity before its own documents are completed."""
    profile = _verified_profile(member, {member.learner_id: member.learner}, group.client_id)
    document = _document_key(member, group.client)
    if profile or document or not member.lesson_source_id:
        return profile, document
    expected = _document_identity_key(member.insurance_data)
    if not expected:
        return None, None
    visited = {member.pk}
    while member.lesson_source_id:
        source = member.lesson_source
        original = source.original_member
        if (source.revision.group_id != group.pk or source.revision.is_deleted or original.reservation.group_id != group.pk
                or original.reservation_id != source.original_reservation_id or original.is_deleted
                or not original.is_active or original.pk in visited
                or _document_identity_key(original.insurance_data) != expected):
            raise MergeBlocked('新增堂次的原始身分證據已變更或有矛盾，請先核對')
        if _document_key(original, group.client) == expected:
            return None, expected
        visited.add(original.pk)
        member = original
    return None, None


@sensitive_variables()
def _match_kind(left_profile, right_profile, left_document, right_document, left_origins=(), right_origins=()):
    if left_profile and right_profile:
        return EVIDENCE_KIND if left_profile.pk == right_profile.pk else None
    if left_document and left_document == right_document:
        return DOCUMENT_EVIDENCE_KIND
    if not left_document or not right_document or left_document == right_document:
        if set(left_origins) & set(right_origins):
            return 'current_place'
    return None


@sensitive_variables()
def _identity_conflict(source, target):
    # A common profile cannot override contradictory original identity evidence.
    left, right = source.insurance_data or {}, target.insurance_data or {}
    if not isinstance(left, dict) or not isinstance(right, dict):
        return True
    for key in ('id_number', 'id_type', 'birth_date'):
        first, second = left.get(key), right.get(key)
        if key == 'id_number':
            first, second = normalize_id_number(first), normalize_id_number(second)
        if first and second and first != second:
            return True
    return False


@sensitive_variables()
def _roster(reservation, rows, profiles, tenant):
    if len(rows) != reservation.number_of_people or any(not row.is_active for row in rows):
        raise MergeBlocked('學員名額數或留底學員不一致，無法安全核對')
    result = {}
    used_profiles, used_documents = set(), set()
    for member in rows:
        profile = _verified_profile(member, profiles, tenant.pk)
        document = _document_key(member, tenant)
        origins = list(live_origins().filter(logical_member=member, booking__reservation=reservation)
                       .select_related('original_member'))
        # A split-created logical place has no copied form. Its permanent
        # original records supply identity evidence; unlinked old places do not.
        split_ids = set(LessonMemberOrigin.objects.filter(logical_member=member,
            revision__group_id=reservation.group_id, revision__reason__startswith='依目前堂次拆組／代班',
        ).values_list('original_member_id', flat=True))
        original_ids = {row.original_member_id for row in origins if
                        row.evidence_kind == 'current_place' or row.original_member_id in split_ids}
        if not profile and not document and original_ids:
            documents = [verified_origin_identity(row.original_member, reservation.group)[1]
                         for row in origins if row.original_member_id in original_ids]
            if documents and documents[0] and all(value == documents[0] for value in documents):
                document = documents[0]
        if not profile and not document and not original_ids:
            raise MergeBlocked('學員尚無可核實的同租戶學員檔案或原始身分證據，請先核對身分')
        if profile and profile.pk in used_profiles:
            raise MergeBlocked('同一學員檔案佔用多個名額，請先人工核對')
        if document and document[:2] in used_documents:
            raise MergeBlocked('原始身分證據佔用多個名額，請先人工核對')
        if profile:
            used_profiles.add(profile.pk)
        if document:
            used_documents.add(document[:2])
        result[member.pk] = (profile, document, original_ids)
    return result


def _require_known_legacy_origin(booking, reservation, revisions):
    previous = {}
    for revision in revisions:
        snapshot = revision['snapshot']
        is_merge = revision['reason'].startswith(REVISION_REASON)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('reservations'), list):
            if is_merge:
                raise MergeBlocked('舊併組歷程不足，無法安全核對原始學員來源')
            previous = {}
            continue
        current = {}
        for item in snapshot['reservations']:
            if not isinstance(item, dict) or type(item.get('id')) is not int or not isinstance(item.get('bookings'), list):
                raise MergeBlocked('舊課程歷程不足，無法安全核對原始學員來源')
            if any(not isinstance(lesson, dict) or type(lesson.get('id')) is not int for lesson in item['bookings']):
                raise MergeBlocked('舊堂次歷程不足，無法安全核對原始學員來源')
            current[item['id']] = {lesson['id'] for lesson in item['bookings']}
        if any(owner != reservation.pk and booking.pk in ids for owner, ids in current.items()):
            raise MergeBlocked('舊堂次曾移動且缺少原始學員來源，無法安全核對')
        # An old merge may have replaced the target's blank roster even though
        # the target booking itself never moved. Its member provenance cannot
        # be recovered from a post-merge reservation snapshot.
        if (is_merge and booking.pk in current.get(reservation.pk, set())
                and current[reservation.pk] != previous.get(reservation.pk)):
            raise MergeBlocked('舊堂次曾併組且缺少原始學員來源，無法安全核對')
        previous = current


def _lesson_origin_rows(group, reservation, bookings, logical_members, target_ids, revisions):
    """Carry the original evidence forward when an already linked lesson moves."""
    rows = []
    expected = {member.pk for member in logical_members}
    for booking in bookings:
        previous = list(origins_for_booking(booking))
        if previous:
            if {row.logical_member_id for row in previous} != expected:
                raise MergeBlocked('既有堂次來源與現行名額不一致，需先人工核對')
            for row in previous:
                if (row.original_member.reservation_id != row.original_reservation_id
                        or row.original_member.reservation.group_id != group.pk
                        or row.original_member.is_deleted or not row.original_member.is_active):
                    raise MergeBlocked('既有堂次來源不足或已封存，無法安全再次併組')
                original, logical = row.original_member, row.logical_member
                original_profile, original_document = verified_origin_identity(original, group)
                logical_profile = _verified_profile(logical, {logical.learner_id: logical.learner}, group.client_id)
                if (_identity_conflict(original, logical) or not _match_kind(
                    original_profile, logical_profile, original_document, _document_key(logical, group.client),
                    {original.pk}, {original.pk} if not logical_profile and not _document_key(logical, group.client) and (
                        row.evidence_kind == 'current_place' or LessonMemberOrigin.objects.filter(logical_member=logical,
                            original_member=original, revision__group=group, revision__reason__startswith='依目前堂次拆組／代班').exists()
                    ) else (),
                )):
                    raise MergeBlocked('既有原始學員與現行學員身分有衝突，需先人工核對')
                logical_id, kind = target_ids[row.logical_member_id]
                rows.append((booking.pk, logical_id, row.original_member_id, row.original_reservation_id, kind))
        else:
            # Legacy orders can have moved bookings without an identity mapping.
            # Any observed prior ownership change makes the original seats unknown.
            _require_known_legacy_origin(booking, reservation, revisions)
            rows.extend((booking.pk, target_ids[member.pk][0], member.pk, reservation.pk, target_ids[member.pk][1]) for member in logical_members)
    return rows


@sensitive_variables()
def _fingerprint(group, source, target, members, bookings, profiles, origin_rows, *, lock):
    # Only a keyed digest is included in the signed preview, not member form data.
    original_ids = {row[2] for row in origin_rows} - {row.pk for row in members}
    historical = MemberDetail.all_objects.filter(pk__in=original_ids).order_by('pk')
    if lock:
        historical = historical.select_for_update()
    members = members + list(historical)
    member_ids = [row.pk for row in members]
    payload = {
        'order': group.pk,
        'revision': OrderRevision.all_objects.filter(group=group).aggregate(last=Max('version'))['last'],
        'reservations': [source.pk, target.pk],
        'reservation_state': [{field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}
                              for row in (source, target)],
        'rejected_coaches': [list(row.rejected_coaches.order_by('pk').values_list('pk', flat=True)) for row in (source, target)],
        'members': [{field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields} for row in members],
        'bookings': [{field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields} for row in bookings],
        'profiles': sorted((row.pk, row.client_id, row.owner_id, row.name) for row in profiles.values()),
        'origins': origin_rows,
        'payments': list(group.payments.live().order_by('pk').values('pk', 'status', 'expires_at')),
        'signatures': list(MemberWaiverSignature.objects.filter(member_id__in=member_ids).order_by('pk').values_list('pk', 'member_id', 'signed_at')),
        'document_history': list(MemberCourseDocumentRevision.all_objects.filter(member_id__in=member_ids).order_by('pk').values_list('pk', 'is_deleted', 'revision_id')),
        'identity_corrections': list(InsuranceIdentityCorrection.objects.filter(member_id__in=member_ids).order_by('pk').values_list('pk', flat=True)),
        'ledger': list(InsuranceLedgerEntry.objects.filter(account__client_id=group.client_id, member_record_id__in=member_ids).order_by('pk').values_list('pk', 'kind', 'amount')),
    }
    encoded = json.dumps(payload, cls=DjangoJSONEncoder, sort_keys=True)
    return salted_hmac(PREVIEW_SALT, encoded, algorithm='sha256').hexdigest()


@sensitive_variables()
def plan_reconciliation(group, source, target, member_rows, *, lock=False):
    by_reservation, placeholders = member_rows
    source_members, target_members = by_reservation[source.pk], by_reservation[target.pk]
    if not any(row.pk not in placeholders for row in source_members) or not any(row.pk not in placeholders for row in target_members):
        raise MergeBlocked('此配對適用原有空白名額併組流程')
    members = source_members + target_members
    profiles = LearnerProfile.objects.filter(pk__in={row.learner_id for row in members if row.learner_id}).order_by('pk')
    bookings = Booking.objects.live().filter(reservation__in=(source, target)).order_by('pk')
    if lock:
        profiles = profiles.select_for_update()
        bookings = bookings.select_for_update()
    profiles = {row.pk: row for row in profiles}
    bookings = list(bookings)
    left = _roster(source, source_members, profiles, group.client)
    right = _roster(target, target_members, profiles, group.client)
    pairs = []
    matched_targets = set()
    for member in source_members:
        candidates = []
        left_profile, left_document, left_origins = left[member.pk]
        for counterpart in target_members:
            right_profile, right_document, right_origins = right[counterpart.pk]
            kind = _match_kind(left_profile, right_profile, left_document, right_document, left_origins, right_origins)
            if kind:
                candidates.append((counterpart, kind))
        if len(candidates) != 1:
            raise MergeBlocked('兩組學員身分不同或配對衝突，無法確認為同一批學員')
        counterpart, kind = candidates[0]
        if counterpart.pk in matched_targets:
            raise MergeBlocked('學員配對重複，請先人工核對')
        if _identity_conflict(member, counterpart):
            raise MergeBlocked('既有身分資料有衝突，需先人工核對')
        matched_targets.add(counterpart.pk)
        pairs.append({'source_member_id': member.pk, 'target_member_id': counterpart.pk, 'evidence_kind': kind})
    origin_rows = []
    revisions = list(OrderRevision.all_objects.filter(group=group).order_by('version').values('reason', 'snapshot'))
    for reservation, roster, ids in (
        (source, source_members, {pair['source_member_id']: (pair['target_member_id'], pair['evidence_kind']) for pair in pairs}),
        (target, target_members, {pair['target_member_id']: (pair['target_member_id'], pair['evidence_kind']) for pair in pairs}),
    ):
        own_bookings = [row for row in bookings if row.reservation_id == reservation.pk]
        if not own_bookings:
            raise MergeBlocked('課程沒有可核對的堂次')
        origin_rows.extend(_lesson_origin_rows(group, reservation, own_bookings, roster, ids, revisions))
    fingerprint = _fingerprint(group, source, target, members, bookings, profiles, origin_rows, lock=lock)
    return {
        'pairs': pairs, 'origins': origin_rows, 'fingerprint': fingerprint,
        'groups': [{
            'reservation_id': reservation.pk,
            'dates': sorted({str(row.date) for row in bookings if row.reservation_id == reservation.pk}),
            'members': [{'id': member.pk, 'name': profiles[member.learner_id].name if member.learner_id else member.display_name,
                         'insurance_status': member.insurance_processing_status,
                         'insurance_completed': bool(member.insurance_completed_at),
                         'waiver_completed': bool(member.waiver_completed_at)}
                        for member in roster],
        } for reservation, roster in ((source, source_members), (target, target_members))],
    }


def preview_token(plan, user):
    return signing.dumps({'fingerprint': plan['fingerprint'], 'actor': user.pk}, salt=PREVIEW_SALT)


def verify_confirmation(plan, user, token, pairs):
    try:
        signed = signing.loads(token, salt=PREVIEW_SALT, max_age=PREVIEW_MAX_AGE)
    except (signing.BadSignature, TypeError, AttributeError):
        raise MergeBlocked('預覽無效或已過期，請重新預覽', 409)
    if signed != {'fingerprint': plan['fingerprint'], 'actor': user.pk}:
        raise MergeBlocked('課程或學員資料已變更，請重新預覽', 409)
    if not isinstance(pairs, list) or any(
            not isinstance(pair, dict) or set(pair) != {'source_member_id', 'target_member_id'}
            or any(type(value) is not int for value in pair.values()) for pair in pairs):
        raise MergeBlocked('請逐一確認學員配對')
    expected = {(pair['source_member_id'], pair['target_member_id']) for pair in plan['pairs']}
    supplied = {(pair['source_member_id'], pair['target_member_id']) for pair in pairs}
    if supplied != expected or len(pairs) != len(expected):
        raise MergeBlocked('學員配對不一致或重複，請重新核對')


def record_origins(plan, revision):
    LessonMemberOrigin.objects.bulk_create([
        LessonMemberOrigin(revision=revision, booking_id=booking, logical_member_id=logical,
                           original_member_id=original, original_reservation_id=reservation,
                           evidence_kind=kind)
        for booking, logical, original, reservation, kind in plan['origins']
    ])
