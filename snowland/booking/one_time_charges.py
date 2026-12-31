"""Original charge identities travel with lessons through grouping and scheduling."""

from collections import defaultdict
from uuid import NAMESPACE_OID, uuid5

from django.db.models import Q

from .models import Booking


EQUIPMENT_FIELDS = (
    'equipment', 'need_equipment', 'equipment_assistance_time_slot_id', 'equipment_assistance_time_label',
)
NO_EQUIPMENT = dict(zip(EQUIPMENT_FIELDS, (None, False, None, '')))
CHARGE_KINDS = ('specified', 'assistance')


def charge_entry(reservation, kind, rank, *, event=None, key=None):
    return {
        'kind': kind,
        'key': key or f'{reservation.group_id}:{kind}:{event or reservation.pk}',
        'origin': reservation.pk,
        'rank': rank,
    }


def equipment_fields(reservation):
    return {field: getattr(reservation, field) for field in EQUIPMENT_FIELDS}


def previous_fee(booking, name):
    return (booking.fee_snapshot.get(name) or 0) if isinstance(booking.fee_snapshot, dict) else 0


def seed_allocations(reservation, bookings, *, equipment_booking_id=None, legacy_scopes=None):
    """Make an initial in-memory representation without touching the receipt."""
    scopes = legacy_scopes or {}
    bookings = sorted(bookings, key=lambda row: (row.date, row.start_time, row.pk))
    if not bookings:
        return {}
    if equipment_booking_id is None:
        marked = [row for row in bookings if previous_fee(row, 'equipment')]
        equipment_booking_id = (marked[0] if len(marked) == 1 else bookings[0]).pk
    has_equipment = bool(reservation.equipment_rental_fee or reservation.equipment_assistance_time_slot_id
                         or reservation.equipment_assistance_time_label)
    records = {}
    for rank, row in enumerate(bookings):
        if row.one_time_charge_allocations is not None:
            records[row.pk] = row.one_time_charge_allocations
            continue
        records[row.pk] = []
        amount = previous_fee(row, 'coach')
        if reservation.coach_fee > 0 and (amount > 0 or (
                rank == 0 and not any(previous_fee(lesson, 'coach') for lesson in bookings))):
            key = scopes.get('specified')
            records[row.pk].append({**charge_entry(reservation, 'specified', rank, key=key),
                                    'amount': amount or reservation.coach_fee})
        if has_equipment:
            entry = charge_entry(reservation, 'assistance', rank, key=scopes.get('assistance'))
            if row.pk == equipment_booking_id:
                entry.update(amount=reservation.equipment_rental_fee, service=equipment_fields(reservation))
            records[row.pk].append(entry)
    return records


def store_allocations(bookings, records):
    if not records or not any(records.values()) and all(row.one_time_charge_allocations is None for row in bookings):
        return
    changed = []
    for row in bookings:
        if row.pk in records and row.one_time_charge_allocations != records[row.pk]:
            row.one_time_charge_allocations = records[row.pk]
            changed.append(row)
    if changed:
        Booking.all_objects.bulk_update(changed, ('one_time_charge_allocations',))


def recorded_equipment(bookings):
    return [(row.pk, entry) for row in bookings for entry in (getattr(row, 'one_time_charge_allocations', None) or [])
            if entry['kind'] == 'assistance' and 'service' in entry]


def amended_allocations(reservation, old, lessons, item, *, event, designated_changed):
    """Refresh verified financial shares and preserve the same identities on ordinary edits."""
    coverage = item.get('original_equipment_coverage')
    if not coverage and all(row.one_time_charge_allocations is None for row in old.values()):
        return {}
    before = {row.pk: row.one_time_charge_allocations or [] for row in old.values()}
    existing_designations = {entry['key']: entry for entries in before.values() for entry in entries
                             if entry['kind'] == 'specified'}
    records = {row.pk: [] for row in lessons}
    for index, row in enumerate(lessons):
        amount = (row.fee_snapshot or {}).get('coach') or 0
        if not amount:
            continue
        previous = [entry for entry in before.get(row.pk, ()) if entry['kind'] == 'specified']
        if previous:
            entry = previous[0]
        elif len(existing_designations) == 1:
            entry = {**next(iter(existing_designations.values())), 'rank': len(old) + index}
        elif not existing_designations:
            entry = charge_entry(reservation, 'specified', index, event=event)
        else:
            # An added lesson does not purchase a second award for any of the original sources.
            continue
        if designated_changed and existing_designations:
            key = uuid5(NAMESPACE_OID, f"{event}:{entry['key']}").hex
            entry = {**entry, 'key': f'{reservation.group_id}:specified:{key}'}
        records[row.pk].append({**entry, 'amount': amount})

    if not item['equipment_assistance_time_slot_id'] and not item['equipment_fee']:
        return records
    previous_services = [(row_id, entry) for row_id, entries in before.items() for entry in entries
                         if entry['kind'] == 'assistance' and 'service' in entry]
    details = {
        'equipment': item['equipment'],
        'need_equipment': item['equipment'] in ('assistDuringCourse', 'purchaseAssistanceTime'),
        'equipment_assistance_time_slot_id': item['equipment_assistance_time_slot_id'],
        'equipment_assistance_time_label': item.get('equipment_assistance_time_label', reservation.equipment_assistance_time_label),
    }
    if coverage:
        anchor = coverage['booking_id']
        entry = charge_entry(reservation, 'assistance', 0)
        previous_services = [(anchor, {**entry, 'included_addon': coverage['addon_fee']})]
    elif not previous_services:
        previous_services = [(lessons[0].pk, charge_entry(reservation, 'assistance', 0, event=event))]
    _, remainder = divmod(item['equipment_fee'], len(previous_services))
    amount_each = item['equipment_fee'] // len(previous_services)
    equal_amounts = len({entry.get('amount', 0) for _, entry in previous_services}) == 1
    unchanged_amount = sum(entry.get('amount', 0) for _, entry in previous_services) == item['equipment_fee']
    if not unchanged_amount and not equal_amounts:
        raise ValueError('這組含多筆原裝備協助，無法分配新的裝備費，請先依原堂次拆回，再逐組修改。')
    for index, (lesson_id, entry) in enumerate(previous_services):
        same_source = [row for row in lessons if any(
            candidate['key'] == entry['key'] for candidate in before.get(row.pk, ())
        )]
        if lesson_id in records:
            anchor = lesson_id
        elif same_source or len(previous_services) == 1:
            anchor = (same_source or lessons)[0].pk
        else:
            raise ValueError('移除堂次後無法辨認裝備協助歸屬，請先依原堂次拆回，再逐組修改。')
        service = entry.get('service', details)
        if item['equipment'] != service['equipment'] or (
                item['equipment_assistance_time_slot_id'] != service['equipment_assistance_time_slot_id']):
            service = details
            if entry.get('included_addon'):
                entry = charge_entry(reservation, 'assistance', entry['rank'], event=event)
        entry = {**entry, 'service': service,
                 'amount': entry['amount'] if unchanged_amount and 'amount' in entry else amount_each + (index < remainder)}
        records[anchor].append(entry)
        for row in same_source:
            if row.pk != anchor:
                records[row.pk].append({key: value for key, value in entry.items() if key not in ('service', 'amount')})
    return records


def payroll_sources(bookings=(), *, order_ids=(), recovered=()):
    """Resolve all candidates with one order-wide query, before reading any coach's rates."""
    ids = set(order_ids) | {row.reservation.group_id for row in bookings}
    if not ids:
        return {}
    rows = Booking.objects.live().filter(
        reservation__group_id__in=ids, one_time_charge_allocations__isnull=False,
    ).exclude(reservation__status__in=('cancelled', 'deleted')).select_related(
        'reservation__course_type__category', 'reservation__course_template', 'reservation__group',
        'course_template__course_type__category',
    )
    sources = defaultdict(list)
    for row in [*rows, *recovered]:
        if row.reservation.status in ('cancelled', 'deleted'):
            continue
        for entry in row.one_time_charge_allocations:
            if entry['kind'] == 'assistance' and not entry.get('service', {}).get('equipment_assistance_time_slot_id'):
                continue
            sources[entry['key']].append((row, entry))
    return sources


def published_charge_records(sources, tenant_id, *, exclude_statement=None):
    """Batch by the immutable order id, including rows whose lesson was removed."""
    from Coach.models import PayrollLine

    if not sources:
        return {}
    order_ids = {rows[0][0].reservation.group_id for rows in sources.values()}
    lines = PayrollLine.all_objects.filter(
        Q(booking__reservation__group_id__in=order_ids) | Q(metadata__charge_order_id__in=order_ids),
        is_deleted=False, statement__is_deleted=False, line_type__in=CHARGE_KINDS,
        statement__coach__client_id=tenant_id, statement__status__in=('review', 'confirmed', 'paid'),
    ).exclude(statement_id=exclude_statement)
    by_lesson = defaultdict(set)
    for key, members in sources.items():
        for row, entry in members:
            by_lesson[row.pk, entry['kind']].add(key)
    claimed = {}
    for booking, coach, kind, metadata, past, amount in lines.values_list(
        'booking_id', 'statement__coach_id', 'line_type', 'metadata', 'booking__one_time_charge_allocations', 'total_amount',
    ):
        if key := metadata.get('charge_key'):
            claimed[key] = (booking, coach, kind, amount)
            continue
        keys = by_lesson[booking, kind] | {entry['key'] for entry in past or [] if entry['kind'] == kind}
        for key in keys:
            claimed[key] = (booking, coach, kind, amount) if len(keys) == 1 else None
    return claimed


def owned_charges(bookings, coach, *, include_history=False):
    from .legacy_one_time_charges import recover_order_charges

    recovered, unresolved = recover_order_charges(
        {row.reservation.group_id for row in bookings if row.one_time_charge_allocations is None},
    )
    for row in bookings:
        if row.pk in recovered:
            row.one_time_charge_allocations = recovered[row.pk].one_time_charge_allocations
    visible = {row.pk: row for row in bookings}
    sources = payroll_sources(bookings, recovered=recovered.values())
    claimed = published_charge_records(sources, coach.client_id)
    for key, settlement in claimed.items():
        if settlement is None:
            unresolved.update(row.reservation_id for row, _ in sources.get(key, ()))
    owners = select_owned_charges(sources, claimed, visible, coach)
    history = defaultdict(list)
    if include_history:
        for key, settlement in claimed.items():
            if settlement is None:
                continue
            booking, coach_id, kind, amount = settlement
            if booking in visible and coach_id == coach.pk and visible[booking].reservation.status == 'completed':
                history[booking, kind].append((key, amount))
    return owners, history, unresolved


def select_owned_charges(sources, claimed, visible, coach):
    from Coach.payroll import lesson_pay_rules

    lesson_choices = {}
    owned = defaultdict(list)
    for key, candidates in sources.items():
        if key in claimed:
            continue
        candidates.sort(key=lambda pair: (pair[1].get('priority', 0), pair[1]['rank'], pair[0].pk))
        owner, entry = candidates[0]
        if owner.reservation.preferred_coach_id is None:
            assigned = [(row, source) for row, source in candidates
                        if row.reservation.preferred_coach_id and row.reservation.status == 'completed']
            if not assigned:
                continue
            owner, entry = assigned[0]
        if owner.reservation.preferred_coach_id != coach.pk:
            continue
        lesson_choices[key, entry['kind']] = [row for row, _ in candidates if row.reservation_id == owner.reservation_id]
    courses = {row.pk: row for (key, kind), rows in lesson_choices.items() if kind == 'specified' for row in rows}
    rules = lesson_pay_rules(courses.values(), coach) if courses else {}
    for (key, kind), rows in lesson_choices.items():
        owner = rows[0]
        if kind == 'specified':
            for row in rows:
                rule = rules[row.pk]
                if rule is None or isinstance(rule, ValueError) or rule.specified_fee > 0:
                    owner = row
                    break
        if owner.pk in visible:
            owned[owner.pk, kind].append(key)
    return owned


def validate_charge_publication(statement):
    from Coach.models import PayrollLine
    from Coach.payroll import _money, lesson_pay_rules
    from .legacy_one_time_charges import recover_order_charges

    lines = list(statement.lines.filter(line_type__in=CHARGE_KINDS).select_related('booking__reservation'))
    legacy = [line for line in lines if line.booking_id and not line.metadata.get('charge_key')]
    orders = {line.metadata['charge_order_id'] for line in lines if line.metadata.get('charge_order_id')}
    orders.update(line.booking.reservation.group_id for line in legacy)
    recovered, unresolved = recover_order_charges(orders)
    sources = payroll_sources(order_ids=orders, recovered=recovered.values())
    review = '指定費或裝備協助的歸屬已變更，請重新計算草稿。'
    if any(line.booking.reservation_id in unresolved for line in legacy):
        raise ValueError(review)

    related = defaultdict(list)
    for key, members in sources.items():
        for row, entry in members:
            related[row.pk, entry['kind']].append(key)
    newly_keyed = []
    for line in legacy:
        keys = related[line.booking_id, line.line_type]
        if not keys and line.booking.one_time_charge_allocations is None and line.booking_id not in recovered:
            continue
        if len(keys) != 1:
            raise ValueError(review)
        line.metadata = {**line.metadata, 'charge_key': keys[0],
                         'charge_order_id': line.booking.reservation.group_id}
        newly_keyed.append(line)

    submitted = [line for line in lines if line.metadata.get('charge_key')]
    if not submitted:
        return
    keys = {line.metadata['charge_key'] for line in submitted}
    if len(keys) != len(submitted):
        raise ValueError(review)
    claimed = published_charge_records(sources, statement.coach.client_id, exclude_statement=statement.pk)
    if claimed.keys() & keys:
        raise ValueError('這筆指定費或裝備協助已由其他薪資單送出，請重新計算草稿。')

    owned = select_owned_charges(sources, claimed, {line.booking_id for line in submitted}, statement.coach)
    lessons = {}
    for line in submitted:
        key = line.metadata['charge_key']
        if key not in owned.get((line.booking_id, line.line_type), ()):
            raise ValueError(review)
        lesson = next((row for row, _ in sources[key]
                       if row.pk == line.booking_id and row.reservation.preferred_coach_id == statement.coach_id
                       and row.reservation.status == 'completed'
                       and statement.period_start <= row.date <= statement.period_end), None)
        if lesson is None:
            raise ValueError(review)
        lessons[lesson.pk] = lesson
    rules = lesson_pay_rules(lessons.values(), statement.coach)
    for line in submitted:
        rule = rules[line.booking_id]
        if rule is None or isinstance(rule, ValueError):
            raise ValueError('指定費或裝備協助的薪資規則待確認，請核對規則並重新計算草稿。')
        expected = rule.specified_fee if line.line_type == 'specified' else _money(rule.hourly_rate * rule.assistance_hour_factor)
        if expected != line.total_amount:
            raise ValueError('指定費或裝備協助的薪資金額已變更，請重新計算草稿。')
    if newly_keyed:
        PayrollLine.all_objects.bulk_update(newly_keyed, ('metadata',))
