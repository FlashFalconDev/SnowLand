"""Plan and record a split using the same versioned member origins as reconciliation."""
from booking.group_split import SplitBlocked
from booking.lesson_member_origins import origins_for_booking
from booking.models import Booking, CourseAlbumAsset, CourseEvaluation, LessonMemberOrigin, MemberDetail, OrderRevision, Reservation
from booking.insurance_ledger_models import InsuranceLedgerEntry

from .group_member_reconcile import _require_known_legacy_origin, _verified_profile, record_origins
from .order_group_merge import MergeBlocked


CURRENT_PLACE = 'current_place'


def plan_split_origins(group, source, bookings, moved):
    members = list(MemberDetail.all_objects.filter(
        reservation=source, is_deleted=False, lesson_source__isnull=True,
    ).order_by('pk'))
    if members and (len(members) != source.number_of_people or any(not row.is_active for row in members)):
        raise SplitBlocked('participant_source_required', '原組學員名額與現況不一致，請先核對')
    for member in members:
        try:
            _verified_profile(member, {member.learner_id: member.learner}, group.client_id)
        except MergeBlocked as exc:
            raise SplitBlocked('participant_source_required', exc.msg) from exc
    revisions = list(OrderRevision.all_objects.filter(group=group).order_by('version').values('reason', 'snapshot'))
    member_ids = {row.pk for row in members}
    rows = []
    linked = False
    unmapped = False
    for booking in bookings:
        originals = list(origins_for_booking(booking))
        if originals:
            linked = True
            if {row.logical_member_id for row in originals} != member_ids:
                raise SplitBlocked('participant_source_required', '逐堂來源與現行學員不一致')
            for row in originals:
                original = row.original_member
                if (original.reservation_id != row.original_reservation_id or original.reservation.group_id != group.pk
                        or original.is_deleted or not original.is_active):
                    raise SplitBlocked('participant_source_required', '原始名額已封存或來源不一致，請先核對')
                try:
                    _verified_profile(original, {original.learner_id: original.learner}, group.client_id)
                except MergeBlocked as exc:
                    raise SplitBlocked('participant_source_required', exc.msg) from exc
                rows.append((booking.pk, row.logical_member_id, original.pk, row.original_reservation_id, row.evidence_kind))
        else:
            unmapped = True
            try:
                _require_known_legacy_origin(booking, source, revisions)
            except MergeBlocked as exc:
                raise SplitBlocked('participant_source_required', exc.msg) from exc
            if MemberDetail.all_objects.filter(reservation__group=group, reservation__is_deleted=True).exists():
                raise SplitBlocked('participant_source_required', '有舊組歷史但堂次缺少原始名額來源')
            rows.extend((booking.pk, member.pk, member.pk, source.pk, CURRENT_PLACE) for member in members)
    if linked and (unmapped or len(rows) != len(bookings) * source.number_of_people):
        raise SplitBlocked('participant_source_required', '有堂次缺少完整原始名額來源')

    pairs = {(booking, original) for booking, _, original, _, _ in rows}
    evaluations = CourseEvaluation.all_objects.filter(booking__in=bookings)
    if any((booking, member) not in pairs for booking, member in evaluations.values_list('booking_id', 'member_id')):
        raise SplitBlocked('document_source_required', '評量無法連到該堂原始學員')
    for asset in CourseAlbumAsset.objects.filter(booking__in=bookings):
        if any((asset.booking_id, member) not in pairs for member in asset.tagged_members.values_list('pk', flat=True)):
            raise SplitBlocked('document_source_required', '課程附件無法連到該堂原始學員')
    for entry in InsuranceLedgerEntry.objects.filter(order_id=group.pk):
        record_id = entry.member_record_id or entry.member_id
        if (entry.account.client_id != group.client_id or not record_id or
                (entry.member_id and entry.member_id != record_id) or
                not MemberDetail.all_objects.filter(pk=record_id, reservation__group=group).exists()):
            raise SplitBlocked('insurance_source_required', '訂單保費帳本缺少可核實的原始名額編號')

    # Restore only a complete archived roster with precisely these live original bookings.
    moved_ids = {booking.pk for booking in moved}
    moved_rows = [row for row in rows if row[0] in moved_ids]
    original_groups = {row[3] for row in moved_rows}
    restore_id = None
    restore_members = {}
    if linked and len(original_groups) == 1:
        original_id = next(iter(original_groups))
        archived = Reservation.all_objects.filter(pk=original_id, group=group, is_deleted=True).first()
        if archived and not Booking.all_objects.filter(reservation=archived, is_deleted=False).exists():
            all_ids = set(LessonMemberOrigin.objects.filter(original_reservation=archived, revision__group=group)
                          .values_list('booking_id', flat=True))
            roster = list(MemberDetail.all_objects.filter(
                reservation=archived, is_deleted=False, lesson_source__isnull=True,
            ).order_by('pk'))
            mapping = {logical: {row[2] for row in moved_rows if row[1] == logical} for logical in member_ids}
            if (all_ids == moved_ids and len(roster) == source.number_of_people and all(row.is_active for row in roster)
                    and all(len(ids) == 1 for ids in mapping.values())
                    and {row[2] for row in moved_rows} == {row.pk for row in roster}):
                restore_id = archived.pk
                restore_members = {logical: next(iter(ids)) for logical, ids in mapping.items()}
    return {'members': members, 'rows': rows, 'restore_id': restore_id, 'restore_members': restore_members}


def save_split_origins(plan, source, new, retained, moved, revision):
    members = plan['members']
    rows = plan['rows']
    if not members:
        members = [MemberDetail.objects.create(reservation=source, user=source.group.user, age_range='')
                   for _ in range(source.number_of_people)]
        rows = [(booking.pk, member.pk, member.pk, source.pk, CURRENT_PLACE)
                for booking in retained + moved for member in members]
    mapping = plan['restore_members']
    if not mapping:
        # Only the logical place and identity link are copied. Forms, signatures,
        # ledger and assessment ownership remain on the original MemberDetail.
        mapping = {member.pk: MemberDetail.objects.create(
            reservation=new, user_id=member.user_id, guardian_id=member.guardian_id,
            learner_id=member.learner_id, age_range=member.age_range,
            snowboard_skills=member.snowboard_skills, ski_skills=member.ski_skills,
        ).pk for member in members}
    moved_ids = {row.pk for row in moved}
    record_origins({'origins': [(booking, mapping[logical] if booking in moved_ids else logical,
                               original, original_group, kind)
                              for booking, logical, original, original_group, kind in rows]}, revision)
