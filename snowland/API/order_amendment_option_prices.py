"""Price tags for single changes in the amendment editor.

Each amount comes from the same quote the editor would request with that one change.
None means the quote rejects it or it cannot be determined before a preview. Amounts use the order currency.
The editor asks for one menu at a time, only when the user opens it, so every option in it gets its amount.
"""
from rest_framework.exceptions import APIException

from Resorts.models import EquipmentAssistanceTimeSlot

from .order_amendments import (
    _editor_resort_settings, _same_resort_templates, _seconds, quote_order_amendment, shared_quote_reads,
    split_purchase_locked,
)

# Slots do not change the equipment fee: the first one that quotes is enough.
EQUIPMENT_QUOTE_LIMIT = 2
FIELDS = ('equipment', 'coaches', 'templates', 'coach_reprice')
UNPRICEABLE = (APIException, ValueError)


def _unchanged_draft(reservation, bookings):
    """The draft the editor starts from."""
    levels = reservation.ability_level_counts or {reservation.max_ability_level or 'no_exp': reservation.number_of_people}
    return {
        'reservation_id': reservation.pk, 'number_of_people': reservation.number_of_people,
        'language': reservation.language, 'equipment': reservation.equipment,
        'equipment_assistance_time_slot_id': reservation.equipment_assistance_time_slot_id,
        'is_preferred_coach': reservation.is_preferred_coach,
        'preferred_coach_id': reservation.preferred_coach_id if reservation.is_preferred_coach else None,
        'reprice_coach_fee': False, 'discount_amount': int(reservation.discount_amount or 0),
        'ability_level_counts': dict(levels),
        'retained_member_ids': [member.pk for member in reservation.members.live().all()],
        'courses': [
            {'booking_id': booking.pk, 'template_id': booking.course_template_id or reservation.course_template_id,
             'date': booking.date, 'start_time': booking.start_time, 'end_time': booking.end_time}
            for booking in bookings
        ],
    }


def _difference(group, actor, draft):
    try:
        quote = quote_order_amendment(group, {'changes': [draft]}, actor, signed=False)
    except UNPRICEABLE:
        return None
    availability = quote['items'][0]['coach_availability']
    if availability and availability['blocked']:
        return None
    return (quote.get('settlement') or quote)['difference_amount']


def _session(previous, template, booking):
    """The editor's time selection when switching templates. Mirrors selectTemplate in the dialog."""
    start = booking.start_time
    if previous.duration_hours == template.duration_hours:
        return start, booking.end_time
    sessions = sorted((row for row in template.sessions.all() if row.is_active), key=lambda row: row.start_time)
    for row in sessions:
        if row.start_time == start:
            return row.start_time, row.end_time
    for row in sessions:
        if row.start_time < start < row.end_time:
            return row.start_time, row.end_time
    if sessions:
        return sessions[0].start_time, sessions[0].end_time
    end = int(_seconds(start.replace(hour=0, minute=0, second=0), start)) + template.duration_hours * 3600
    if end >= 86400:
        return None
    return start, start.replace(hour=end // 3600, minute=end % 3600 // 60, second=end % 60)


def _meets_student_level(template, draft):
    """Confirmation enforces the template minimum, so do not price a choice it would refuse."""
    from booking.api_views import ABILITY_LEVEL_KEYS

    minimum = template.minimum_student_level
    return not minimum or all(
        ABILITY_LEVEL_KEYS.index(level) >= ABILITY_LEVEL_KEYS.index(minimum)
        for level, count in draft['ability_level_counts'].items() if count
    )


def amendment_option_prices(group, reservation, actor, field, booking_id=None, coach_id=None):
    """Prices for the options of one menu. field is one of FIELDS.

    templates need the lesson's booking_id. coach_reprice needs the coach_id and prices that coach's designation
    difference; the editor asks only after the user ticks it. All quotes of one call share what they read.
    """
    with shared_quote_reads():
        return _amendment_option_prices(group, reservation, actor, field, booking_id, coach_id)


def _amendment_option_prices(group, reservation, actor, field, booking_id, coach_id):
    result = {
        'currency': (group.currency_snapshot or {}).get('currency', 'TWD'),
        'equipment': None, 'coaches': {}, 'coach_reprice': {}, 'templates': {},
    }
    resort = reservation.resort
    if (reservation.status in {'completed', 'cancelled', 'deleted'} or reservation.shared_course_class_id
            or not resort or resort.client_id != group.client_id):
        return result
    bookings = list(reservation.bookings.live().select_related('course_template__course_type__category').order_by('pk'))
    current = [booking.course_template or reservation.course_template for booking in bookings]
    if not bookings or any(template is None for template in current):
        return result
    base = _unchanged_draft(reservation, bookings)
    if field in ('equipment', 'coaches', 'coach_reprice') and split_purchase_locked(group):
        return result

    if field == 'equipment' and reservation.equipment != 'purchaseAssistanceTime':
        # The editor asks for a slot after the option is chosen. Slots do not change the fee.
        for slot in EquipmentAssistanceTimeSlot.objects.filter(
                resort=resort, is_active=True, equipment_option='purchaseAssistanceTime')[:EQUIPMENT_QUOTE_LIMIT]:
            result['equipment'] = _difference(group, actor, {
                **base, 'equipment': 'purchaseAssistanceTime', 'equipment_assistance_time_slot_id': slot.pk,
            })
            if result['equipment'] is not None:
                break

    if field == 'coaches':
        coach_ids = [row['id'] for row in _editor_resort_settings(group, reservation, resort, [])['coaches']
                     if not (reservation.is_preferred_coach and row['id'] == reservation.preferred_coach_id)]
        for menu_coach_id in coach_ids:
            selected = {**base, 'is_preferred_coach': True, 'preferred_coach_id': menu_coach_id}
            result['coaches'][str(menu_coach_id)] = _difference(group, actor, selected)

    if field == 'coach_reprice' and coach_id and not (
            reservation.is_preferred_coach and coach_id == reservation.preferred_coach_id):
        result['coach_reprice'][str(coach_id)] = _difference(group, actor, {
            **base, 'is_preferred_coach': True, 'preferred_coach_id': coach_id, 'reprice_coach_fee': True,
        })

    if field == 'templates':
        templates = list(_same_resort_templates(reservation, {template.pk for template in current})
                         .select_related('course_type__category').prefetch_related('sessions'))
        for index, booking in enumerate(bookings):
            if booking.pk != booking_id:
                continue
            prices = result['templates'][str(booking.pk)] = {}
            for template in templates:
                if template.pk == current[index].pk or not template.is_active:
                    continue
                times = _session(current[index], template, booking)
                tag = None
                if times and _meets_student_level(template, base):
                    courses = [dict(course) for course in base['courses']]
                    courses[index].update(template_id=template.pk, start_time=times[0], end_time=times[1])
                    amount = _difference(group, actor, {**base, 'courses': courses})
                    if amount is not None:
                        tag = {'amount': amount, 'start_time': times[0].isoformat(), 'end_time': times[1].isoformat()}
                prices[str(template.pk)] = tag
    return result
