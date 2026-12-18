"""Manual identity matching and versioned provenance for order group merging."""

from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Max
from django.utils.crypto import salted_hmac
import json

from booking.insurance_identity import normalize_id_number
from booking.lesson_member_origins import origins_for_booking
from booking.models import (
    Booking, InsuranceIdentityCorrection, LearnerProfile, LessonMemberOrigin, MemberCourseDocumentRevision,
    MemberDetail, MemberWaiverSignature, OrderRevision,
)
from booking.insurance_ledger_models import InsuranceLedgerEntry

from .order_group_merge import MergeBlocked


EVIDENCE_KIND = 'learner_profile'
PREVIEW_SALT = 'order-group-member-reconcile'
PREVIEW_MAX_AGE = 15 * 60


def _verified_profile(member, profiles, tenant_id):
    profile = profiles.get(member.learner_id)
    if not profile or profile.client_id != tenant_id or profile.owner_id != (member.guardian_id or member.user_id):
        raise MergeBlocked('學員尚無可核實的同租戶學員檔案，請核對身分後再試')
    return profile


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


def _roster(reservation, rows, profiles, tenant_id):
    if len(rows) != reservation.number_of_people or any(not row.is_active for row in rows):
        raise MergeBlocked('學員名額數或留底學員不一致，無法安全核對')
    result = {}
    for member in rows:
        profile = _verified_profile(member, profiles, tenant_id)
        if profile.pk in result:
            raise MergeBlocked('同一學員檔案佔用多個名額，請先人工核對')
        result[profile.pk] = member
    return result


def _lesson_origin_rows(group, reservation, bookings, logical_members, target_ids):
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
                rows.append((booking.pk, target_ids[row.logical_member_id], row.original_member_id, row.original_reservation_id))
        else:
            # Legacy orders can have moved bookings without an identity mapping.
            # Any observed prior ownership change makes the original seats unknown.
            for revision in group.revisions.order_by('version').values_list('snapshot', flat=True):
                if any(item['id'] != reservation.pk and any(lesson['id'] == booking.pk for lesson in item.get('bookings', []))
                       for item in revision.get('reservations', [])):
                    raise MergeBlocked('舊堂次曾移動且缺少原始學員來源，無法安全核對')
            rows.extend((booking.pk, target_ids[member.pk], member.pk, reservation.pk) for member in logical_members)
    return rows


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
    left = _roster(source, source_members, profiles, group.client_id)
    right = _roster(target, target_members, profiles, group.client_id)
    if left.keys() != right.keys():
        raise MergeBlocked('兩組學員檔案不同，無法確認為同一批學員')
    pairs = []
    for profile_id, member in left.items():
        counterpart = right[profile_id]
        if _identity_conflict(member, counterpart):
            raise MergeBlocked('既有身分資料有衝突，需先人工核對')
        pairs.append({'source_member_id': member.pk, 'target_member_id': counterpart.pk, 'evidence_kind': EVIDENCE_KIND})
    origin_rows = []
    for reservation, roster, ids in (
        (source, source_members, {pair['source_member_id']: pair['target_member_id'] for pair in pairs}),
        (target, target_members, {row.pk: row.pk for row in target_members}),
    ):
        own_bookings = [row for row in bookings if row.reservation_id == reservation.pk]
        if not own_bookings:
            raise MergeBlocked('課程沒有可核對的堂次')
        origin_rows.extend(_lesson_origin_rows(group, reservation, own_bookings, roster, ids))
    fingerprint = _fingerprint(group, source, target, members, bookings, profiles, origin_rows, lock=lock)
    return {
        'pairs': pairs, 'origins': origin_rows, 'fingerprint': fingerprint,
        'groups': [{
            'reservation_id': reservation.pk,
            'dates': sorted({str(row.date) for row in bookings if row.reservation_id == reservation.pk}),
            'members': [{'id': member.pk, 'name': profiles[member.learner_id].name,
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
                           evidence_kind=EVIDENCE_KIND)
        for booking, logical, original, reservation in plan['origins']
    ])
