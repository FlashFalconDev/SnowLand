"""Resolve course reminder recipients from current learner ownership, not a saved email list."""
from collections import defaultdict
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Prefetch
from django.utils import timezone

from .insurance_cutoff import insurance_course_dates, with_insurance_history
from .insurance_eligibility import insurance_operation_block, member_insurance_eligibility
from .legal_documents import get_current_waiver
from .models import MemberDetail
from .lesson_member_origins import current_origins, evidence_dates, live_origins, members_for_booking, prefetch_member_origins
from .participant_forms import insurance_details_complete, signer_details_complete
from .pre_course_questions import insurance_questions_need_update


COURSE_RECIPIENT_EVENTS = {'pre_course', 'missing_documents', 'line_group'}


def _document_reminder(member, document, *, dates):
    insurance = member.insurance_data if isinstance(member.insurance_data, dict) else {}
    eligibility, _ = member_insurance_eligibility(member, dates=dates)
    # Existing reminder eligibility should not start a new mailing for a
    # historical acknowledgement. Insurance operations check the document separately.
    insurance_waived = bool(insurance_operation_block(eligibility))
    insurance_done = insurance_waived or (
        member.insurance_completed_at and insurance_details_complete(insurance, require_valid_id=False)
        and not insurance_questions_need_update(member, document)
    )
    waiver_done = (
        member.waiver_completed_at and member.waiver_signature and not member.waiver_resign_required
        and member.waiver_document_version == document['version'] and signer_details_complete(insurance)
    )
    if insurance_done and waiver_done:
        return None
    return 'waiver_only' if insurance_waived else 'documents'


def group_documents_missing(group):
    document = get_current_waiver(group.client)
    today = timezone.localdate()
    reservations = group.reservations.live().exclude(status__in=['cancelled', 'deleted']).filter(
        bookings__is_deleted=False, bookings__date__gte=today,
    ).select_related('group__client').prefetch_related('bookings', Prefetch(
        'members', queryset=with_insurance_history(MemberDetail.objects.live()), to_attr='live_members',
    )).distinct()
    for reservation in reservations:
        if current_origins().filter(booking__reservation=reservation, booking__is_deleted=False).exists():
            for booking in reservation.bookings.all():
                if booking.is_deleted or booking.date < today:
                    continue
                places = list(with_insurance_history(members_for_booking(booking)))
                if reservation.number_of_people > len(places) or any(
                    _document_reminder(member, document, dates=evidence_dates(member)) for member in places
                ):
                    return True
            continue
        dates = insurance_course_dates(reservation)
        if reservation.number_of_people > len(reservation.live_members) or any(
            _document_reminder(member, document, dates=dates) for member in reservation.live_members
        ):
            return True
    return False


def channel_recipient(channel, value):
    value = str(value or '').strip()
    if not value or len(value) > 200:
        return ''
    if channel == 'email':
        try:
            validate_email(value)
        except ValidationError:
            return ''
        return value.casefold()
    return value


def account_recipient(user, channel, client=None):
    if not user or not user.is_active:
        return ''
    if channel == 'email':
        return channel_recipient(channel, user.email)
    if channel == 'line':
        from Client.memberships import member_profile
        profile = member_profile(user, client) if client else None
        return channel_recipient(channel, profile.line_user_id if profile else '')
    if channel == 'in_app':
        return str(user.pk)
    return ''


def course_notification_recipients(group, template, *, channel=None, rearm_booking_ids=()):
    """Return canonical destination -> current audience, date and non-personal delivery metadata."""
    channel = channel or template.channel
    if (template.event not in COURSE_RECIPIENT_EVENTS or template.client_id != group.client_id
            or not template.is_active or (template.campus_id and template.campus_id != group.campus_id)):
        return {}
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if not payment or payment.status != 'paid':
        return {}
    if template.event == 'line_group':
        # Lazy import keeps URL validation in its existing single implementation.
        from .operations import validate_class_group_url
        try:
            if not validate_class_group_url(group.line_group_url) and not group.line_group_qr:
                return {}
        except ValueError:
            return {}
    today = timezone.localdate()
    reservations = group.reservations.live().exclude(status__in=['cancelled', 'deleted']).filter(
        bookings__is_deleted=False, bookings__date__gte=today,
    ).distinct()
    selected_templates = list(template.course_templates.values_list('pk', flat=True))
    if selected_templates:
        reservations = reservations.filter(course_template_id__in=selected_templates)
    reservations = list(reservations.prefetch_related('bookings', 'members'))
    if not reservations:
        return {}
    dates = {reservation.pk: insurance_course_dates(reservation) for reservation in reservations}
    first_dates = {reservation_id: next(day for day in days if day >= today) for reservation_id, days in dates.items()}
    links = list(live_origins().filter(booking__reservation_id__in=first_dates, booking__date__gte=today)
                 .values_list('booking__reservation_id', 'original_member_id', 'booking__date', 'booking_id'))
    linked_reservations = set(current_origins().filter(booking__reservation_id__in=first_dates,
                                                     booking__is_deleted=False).values_list('booking__reservation_id', flat=True))
    mapped_ids = {member_id for _, member_id, _, _ in links}
    from django.db.models import Q
    queryset = MemberDetail.all_objects.filter(
        Q(MemberDetail.live_filter(), reservation_id__in=set(first_dates) - linked_reservations) | Q(pk__in=mapped_ids),
        is_active=True, is_deleted=False,
    ).select_related(
        'user__snowland_member_profile', 'guardian__snowland_member_profile', 'reservation__group__client',
    )
    document = get_current_waiver(group.client) if template.event == 'missing_documents' else None
    members = list(prefetch_member_origins(with_insurance_history(queryset)) if document is not None else queryset)
    member_first_dates = {member.pk: first_dates[member.reservation_id] for member in members if member.pk not in mapped_ids}
    added_member_dates = defaultdict(set)
    for _, member_id, day, booking_id in links:
        member_first_dates[member_id] = min(member_first_dates.get(member_id, day), day)
        if booking_id in rearm_booking_ids:
            added_member_dates[member_id].add(day)
    missing_members = {
        member.pk: reminder for member in members
        if document is not None and (reminder := _document_reminder(
            member, document, dates=evidence_dates(member) if member.pk in mapped_ids else dates[member.reservation_id],
        ))
    }
    contact_data = payment.DataJSON if isinstance(payment.DataJSON, dict) else {}
    contact = contact_data.get('contact') if isinstance(contact_data.get('contact'), dict) else {}
    booking_contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
    primary = {
        'email': contact.get('email') or booking_contact.get('email') or (group.user.email if group.user_id else ''),
        'line': contact.get('messenger_id') or account_recipient(group.user, 'line', group.client),
        'in_app': str(group.user_id or ''),
    }.get(channel, '')
    destinations = {}
    rearm_dates = defaultdict(set)

    def add(recipient, member=None, *, organizer=False, first_date=None, waiver_only=False, added_dates=()):
        recipient = channel_recipient(channel, recipient)
        if not recipient:
            return
        first_date = first_date or (member_first_dates[member.pk] if member else min(first_dates.values()))
        payload = {'audience': 'participant'}
        if waiver_only:
            payload['waiver_only'] = True
        context = destinations.setdefault(recipient, {'first_course': first_date, 'payload': payload})
        context['first_course'] = min(context['first_course'], first_date)
        if organizer:
            context['payload'].pop('audience', None)
        if not waiver_only:
            context['payload'].pop('waiver_only', None)
        if rearm_booking_ids:
            rearm_dates[recipient].update(added_member_dates[member.pk] if member else added_dates)

    owned_members = [member for member in members if group.user_id and (
        member.user_id == group.user_id or member.guardian_id == group.user_id
        or (not member.user_id and not member.guardian_id)
    )]
    owner_missing = [member for member in owned_members if member.pk in missing_members]
    unfilled_courses = {reservation.pk for reservation in reservations if reservation.number_of_people > len(reservation.members.live().all())}
    for reservation in reservations:
        if reservation.pk in linked_reservations and any(
            members_for_booking(booking).count() < reservation.number_of_people
            for booking in reservation.bookings.all() if not booking.is_deleted and booking.date >= today
        ):
            unfilled_courses.add(reservation.pk)
    owner_missing_dates = [member_first_dates[member.pk] for member in owner_missing]
    owner_missing_dates.extend(first_dates[pk] for pk in unfilled_courses)
    if template.event != 'missing_documents':
        add(primary, organizer=True, added_dates={day for days in added_member_dates.values() for day in days})
    elif owner_missing_dates:
        add(primary, organizer=True, first_date=min(owner_missing_dates),
            waiver_only=not unfilled_courses and all(missing_members[member.pk] == 'waiver_only' for member in owner_missing),
            added_dates={day for member in owner_missing for day in added_member_dates[member.pk]})
    for member in members:
        if document is not None and member.pk not in missing_members:
            continue
        for user in [member.user, member.guardian]:
            if user and user.pk != group.user_id:
                add(account_recipient(user, channel, group.client), member,
                    waiver_only=missing_members.get(member.pk) == 'waiver_only')
    for recipient, added_dates in rearm_dates.items():
        if added_dates and (template.event == 'missing_documents'
                            or template.event == 'pre_course' and destinations[recipient]['first_course'] in added_dates):
            destinations[recipient]['rearm_course'] = True
    return destinations


def email_notification_account_ids(delivery):
    """Resolve only currently entitled, explicitly related accounts; never claim users by email alone."""
    from django.contrib.auth.models import User

    group = delivery.group
    if delivery.template.event not in COURSE_RECIPIENT_EVENTS:
        return [group.user_id] if group.user_id and group.user.is_active else []
    entitled = course_notification_recipients(group, delivery.template, channel='in_app')
    target = channel_recipient('email', delivery.recipient)
    result = []
    for user in User.objects.filter(pk__in=entitled, is_active=True):
        if user.pk == group.user_id:
            # The organizer's order contact can differ from their account email.
            if (delivery.payload or {}).get('audience') != 'participant':
                result.append(user.pk)
        elif account_recipient(user, 'email') == target:
            result.append(user.pk)
    return result
