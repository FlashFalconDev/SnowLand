"""Price tags for single changes in the amendment editor.

Each amount is the difference the quote would report if that one option were the only change.
None means it cannot be determined before a preview. Amounts use the order currency.
"""
from decimal import Decimal

from rest_framework.exceptions import APIException

from Coach.models import Coach
from Resorts.models import EquipmentAssistanceTimeSlot, ResortFee
from booking.currency import convert_twd_amount, foreign_currency

from .order_amendments import (
    _coach_fee_known, _configured_addons, _designation_fee, _editor_resort_settings, _quote_item,
    _same_resort_templates, _seconds, _was_imported,
)

# Template tags run a full read-only quote each. Larger menus show「依試算」instead.
TEMPLATE_QUOTE_LIMIT = 80
UNPRICEABLE = (APIException, ValueError)


def _native(group, difference):
    snapshot = group.currency_snapshot or {}
    currency = snapshot.get('currency')
    if difference is None or not foreign_currency(currency):
        return difference
    rate = Decimal(snapshot['rate'])
    base = sum(group.reservations.live().exclude(status__in=['deleted', 'cancelled'])
               .values_list('payment_amount', flat=True))
    return convert_twd_amount(base + difference, rate, currency) - convert_twd_amount(base, rate, currency)


def _session(template, booking):
    """The editor's time selection when switching to a template."""
    sessions = sorted((row for row in template.sessions.all() if row.is_active), key=lambda row: row.start_time)
    if template.duration_hours * 3600 == _seconds(booking.start_time, booking.end_time):
        return booking.start_time, booking.end_time
    for row in sessions:
        if row.start_time == booking.start_time or row.start_time < booking.start_time < row.end_time:
            return row.start_time, row.end_time
    if sessions:
        return sessions[0].start_time, sessions[0].end_time
    start = booking.start_time
    end = start.hour * 3600 + start.minute * 60 + start.second + template.duration_hours * 3600
    if end >= 86400:
        return None
    return start, start.replace(hour=end // 3600, minute=end % 3600 // 60, second=end % 60)


def _has_applicable_slot(resort, template, booking):
    from booking.api_views import resolve_equipment_assistance_time_slot

    for slot in EquipmentAssistanceTimeSlot.objects.filter(
            resort=resort, is_active=True, equipment_option='purchaseAssistanceTime'):
        try:
            resolve_equipment_assistance_time_slot(
                resort, 'purchaseAssistanceTime', slot.pk, duration_hours=template.duration_hours,
                session_start_time=booking.start_time, course_template_id=template.pk,
            )
            return True
        except ValueError:
            continue
    return False


def amendment_option_prices(group, reservation):
    result = {
        'currency': (group.currency_snapshot or {}).get('currency', 'TWD'),
        'equipment': None, 'coaches': {}, 'templates': {},
    }
    resort = reservation.resort
    if (reservation.status in {'completed', 'cancelled', 'deleted'} or reservation.shared_course_class_id
            or not resort or resort.client_id != group.client_id):
        return result
    imported = _was_imported(group)
    bookings = list(reservation.bookings.live().select_related('course_template__course_type__category').order_by('pk'))
    current = [booking.course_template or reservation.course_template for booking in bookings]
    if not bookings or any(template is None for template in current):
        return result
    people, language = reservation.number_of_people, reservation.language
    templates = list(_same_resort_templates(reservation, {template.pk for template in current})
                     .select_related('course_type__category').prefetch_related('sessions'))

    if reservation.equipment != 'purchaseAssistanceTime':
        try:
            _configured_addons(resort, None, current[0], people, 'purchaseAssistanceTime', preserve_coach_fee=True)
            fee = int(ResortFee.get_equipment_fee(resort, people))
            if _has_applicable_slot(resort, current[0], bookings[0]):
                result['equipment'] = _native(group, fee - reservation.equipment_rental_fee)
        except UNPRICEABLE:
            pass

    from booking.api_views import representative_course_template

    representative = representative_course_template(current)
    coach_ids = [row['id'] for row in _editor_resort_settings(group, reservation, resort, [])['coaches']]
    known = _coach_fee_known(bookings, imported)
    for coach in Coach.objects.filter(pk__in=coach_ids):
        if reservation.is_preferred_coach and coach.pk == reservation.preferred_coach_id:
            continue
        difference = None
        if known and language in coach.languages:
            try:
                difference = _designation_fee(
                    resort, coach, representative, people, language, len(bookings),
                ) - reservation.coach_fee
            except UNPRICEABLE:
                pass
        result['coaches'][str(coach.pk)] = _native(group, difference)

    quoted = 0
    original_courses = [
        {'booking_id': booking.pk, 'template_id': template.pk, 'date': booking.date,
         'start_time': booking.start_time, 'end_time': booking.end_time}
        for booking, template in zip(bookings, current)
    ]
    for index, booking in enumerate(bookings):
        prices = result['templates'][str(booking.pk)] = {}
        for template in templates:
            if template.pk == current[index].pk or not template.is_active:
                continue
            times = _session(template, booking)
            difference = None
            if times and quoted < TEMPLATE_QUOTE_LIMIT:
                quoted += 1
                courses = [dict(course) for course in original_courses]
                courses[index].update(template_id=template.pk, start_time=times[0], end_time=times[1])
                try:
                    item = _quote_item(group, reservation, {'reservation_id': reservation.pk, 'courses': courses},
                                       imported=imported, check_availability=False)
                    difference = item['new_amount'] - item['previous_amount']
                except UNPRICEABLE:
                    pass
            prices[str(template.pk)] = _native(group, difference)
    return result
