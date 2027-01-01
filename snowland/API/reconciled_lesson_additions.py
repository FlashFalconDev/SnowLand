"""Explicit source review for new lessons in an already reconciled reservation."""

from django.core import signing
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import PermissionDenied, ValidationError

from booking.insurance_identity import insurance_id_type_for_display, insurance_id_type_missing, mask_id_number
from booking.lesson_member_origins import current_origins, has_reconciled_lessons
from booking.models import LearnerProfile, LessonMemberOrigin, MemberDetail

from .admin_permissions import user_has_admin_permission
from .group_member_reconcile import _identity_conflict, _match_kind, _roster, verified_origin_identity
from .order_group_merge import MergeBlocked
from .manual_notifications import NotificationConflict


SOURCE_PREVIEW_SALT = 'snowland.added-lesson-sources'


def source_selection_state(group, reservation, actor):
    from .order_amendments import amendment_state
    return {'order': group.pk, 'reservation': reservation.pk, 'actor': actor.pk, 'state': amendment_state(group)}


def can_review_sources(actor, group):
    return all(user_has_admin_permission(actor, key, group.client) for key in ('order_edit', 'insurance_records'))


@sensitive_variables()
def verified_sources(group, reservation):
    """Offer only current, structurally complete, independently verified origin rows."""
    logical_members = list(reservation.members.live().order_by('pk'))
    origins = list(current_origins().filter(
        booking__reservation=reservation, booking__is_deleted=False,
    ).select_related('booking', 'revision', 'original_member__reservation', 'original_member__learner',
                     'logical_member__learner').order_by('booking__date', 'booking_id', 'logical_member_id'))
    profiles = LearnerProfile.objects.in_bulk({row.learner_id for row in logical_members if row.learner_id})
    roster = _roster(reservation, logical_members, profiles, group.client)
    expected = set(roster)
    by_booking = {}
    choices = {pk: [] for pk in expected}
    for row in origins:
        member, logical = row.original_member, row.logical_member
        if (row.revision.group_id != group.pk or row.revision.is_deleted or logical.pk not in expected
                or member.reservation_id != row.original_reservation_id
                or member.reservation.group_id != group.pk or member.is_deleted or not member.is_active):
            raise MergeBlocked('逐堂學員來源缺漏、已封存或不屬於這組課程，請先核對')
        by_booking.setdefault(row.booking_id, set()).add(logical.pk)
        profile, document = verified_origin_identity(member, group)
        if _identity_conflict(member, logical):
            raise MergeBlocked(f'學員 #{logical.pk} 的來源身分資料有矛盾，請先核對')
        if _match_kind(profile, roster[logical.pk][0], document, roster[logical.pk][1]):
            choices[logical.pk].append(row)
        else:
            raise MergeBlocked(f'學員 #{logical.pk} 的來源證據不足或相互矛盾，請先核對')
    if set(by_booking) != set(reservation.bookings.live().values_list('pk', flat=True)) or any(
        seats != expected for seats in by_booking.values()
    ):
        raise MergeBlocked('既有堂次缺少逐堂學員來源，請先核對')
    if not all(choices.values()):
        raise MergeBlocked('部分學員缺少已核實的來源，請先核對')
    return logical_members, choices


def source_options(group, reservation, actor):
    if not has_reconciled_lessons(reservation):
        return {}
    if not can_review_sources(actor, group):
        return {'lesson_sources': [], 'lesson_source_error': '新增堂次須具有保險與聲明書紀錄權限'}
    state = source_selection_state(group, reservation, actor)
    try:
        logical_members, choices = verified_sources(group, reservation)
    except MergeBlocked as error:
        return {'lesson_sources': [], 'lesson_source_error': error.msg}
    if state != source_selection_state(group, reservation, actor):
        return {'lesson_sources': [], 'lesson_source_error': '學員來源已變更，請重新開啟修改視窗'}
    return {'lesson_source_token': signing.dumps(state, salt=SOURCE_PREVIEW_SALT), 'lesson_sources': [{
        'logical_member_id': logical.pk, 'name': logical.display_name,
        'options': [{
            'id': row.pk, 'date': str(row.booking.date), 'booking_id': row.booking_id,
            'original_reservation_id': row.original_reservation_id,
            'original_member_id': row.original_member_id,
            'name': row.original_member.display_name,
            'masked_number': mask_id_number((row.original_member.insurance_data or {}).get('id_number')),
            'evidence_kind': row.evidence_kind,
        } for row in choices[logical.pk]],
    } for logical in logical_members]}


def validate_lesson_additions(group, reservation, change, actor):
    added = [course for course in change['courses'] if course.get('booking_id') is None]
    for course in change['courses']:
        if course.get('booking_id') is not None and 'source_origin_ids' in course:
            raise ValidationError('既有堂次不可重新指定學員來源')
    if not added:
        return False
    if not has_reconciled_lessons(reservation):
        if any('source_origin_ids' in course for course in added):
            raise ValidationError('此組課程沒有已核對的逐堂來源')
        return False
    if not can_review_sources(actor, group):
        raise PermissionDenied('沒有核對新增堂次學員來源的權限')
    try:
        state = signing.loads(change.get('lesson_source_token', ''), salt=SOURCE_PREVIEW_SALT, max_age=15 * 60)
    except signing.BadSignature as error:
        raise NotificationConflict('學員來源預覽無效或已過期，請重新開啟修改視窗') from error
    if state != source_selection_state(group, reservation, actor):
        raise NotificationConflict('學員來源資料已變更，請重新開啟修改視窗核對')
    try:
        logical_members, choices = verified_sources(group, reservation)
    except MergeBlocked as error:
        raise ValidationError(error.msg) from error
    expected = {row.pk for row in logical_members}
    existing = {row.pk: row for row in reservation.bookings.live()}
    retained = change.get('retained_member_ids')
    if (change.get('number_of_people', reservation.number_of_people) != reservation.number_of_people
            or (retained is not None and (len(retained) != len(expected) or set(retained) != expected))
            or change.get('removed_booking_ids') or change.get('resort_id', reservation.resort_id) != reservation.resort_id
            or any(course['date'] != existing[course['booking_id']].date
                   or course['template_id'] != (existing[course['booking_id']].course_template_id or reservation.course_template_id)
                   for course in change['courses'] if course.get('booking_id') in existing)):
        raise ValidationError('新增已核對堂次時請保留原組人員、日期及模板，其他修改請另行核對')
    allowed = {row.pk: logical_id for logical_id, rows in choices.items() for row in rows}
    for course in added:
        selection = course.get('source_origin_ids', [])
        if any(pk not in allowed for pk in selection):
            raise ValidationError('新增堂次的學員來源無效、已變更或不屬於這組課程，請重新核對')
        chosen = [allowed[pk] for pk in selection]
        if len(chosen) != len(set(chosen)):
            raise ValidationError('新增堂次的學員來源重複，請每位學員只選一筆')
        if set(chosen) != expected:
            raise ValidationError(f'新增堂次 {course["date"]} 缺少學員來源，請逐一核對每位學員')
    return True


@sensitive_variables()
def create_added_lesson_origins(revision, booking, source_ids):
    """Keep the selected identity and account; date-specific evidence starts pending."""
    for source in LessonMemberOrigin.objects.filter(pk__in=source_ids).select_related('original_member'):
        member = source.original_member
        identity = member.insurance_data or {}
        # Prefill stable identity, not a completed insurance or waiver form.
        identity_fields = ('full_name', 'birth_date', 'id_type', 'id_number', 'id_version', 'insurance_residency')
        insurance_data = {key: identity[key] for key in identity_fields if key in identity}
        if (revision.group.client.internal_code == 'snowland' and identity.get('insurance_residency') != 'non_resident'
                and insurance_id_type_missing(identity.get('id_type'))):
            if id_type := insurance_id_type_for_display(identity):
                insurance_data['id_type'] = id_type
        added = MemberDetail.all_objects.create(
            reservation=booking.reservation, lesson_source=source, user_id=member.user_id,
            guardian_id=member.guardian_id, learner_id=member.learner_id,
            filled_by=member.filled_by, age_range=member.age_range,
            insurance_data=insurance_data,
        )
        LessonMemberOrigin.objects.create(
            revision=revision, booking=booking, logical_member_id=source.logical_member_id,
            original_member=added, original_reservation=booking.reservation,
            evidence_kind=source.evidence_kind,
        )
