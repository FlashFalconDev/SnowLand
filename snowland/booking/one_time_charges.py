"""Original charge identities travel with lessons through grouping and scheduling."""

from collections import defaultdict

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from .lesson_member_origins import current_origins
from .models import Booking


EQUIPMENT_FIELDS = (
    'equipment', 'need_equipment', 'equipment_assistance_time_slot_id', 'equipment_assistance_time_label',
)
NO_EQUIPMENT = dict(zip(EQUIPMENT_FIELDS, (None, False, None, '')))
CHARGE_KINDS = ('specified', 'assistance')
AWAITING_SPLIT = 'awaiting_split'
MERGE_REASON = '併入同組'


def awaiting_split(booking):
    return any(entry['kind'] == AWAITING_SPLIT for entry in booking.one_time_charge_allocations or ())


def split_allocations(records):
    return {pk: [entry for entry in entries if entry['kind'] != AWAITING_SPLIT]
            for pk, entries in records.items()}


def complete_lesson_prices(reservation, bookings):
    snapshots = [row.fee_snapshot for row in bookings]
    return bool(snapshots) and all(
        isinstance(item, dict) and item.get('coach_fee_known', True)
        and all(type(item.get(field)) is int and item[field] >= 0 for field in ('course', 'coach'))
        for item in snapshots
    ) and (sum(item['course'] for item in snapshots), sum(item['coach'] for item in snapshots)) == (
        reservation.course_fee, reservation.coach_fee,
    )


def unverified_merged_fees(reservation, bookings):
    if not any(row.one_time_charge_allocations is None for row in bookings):
        return ()
    specified = reservation.coach_fee > 0
    assistance = bool(reservation.equipment_rental_fee or reservation.equipment_assistance_time_slot_id
                      or reservation.equipment_assistance_time_label)
    if not (specified or assistance) or not LogEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(reservation), object_id=str(reservation.pk),
        action_flag=CHANGE, change_message__startswith=f'{MERGE_REASON}：',
    ).exists():
        return ()
    if not complete_lesson_prices(reservation, bookings):
        return ('逐堂原價',)

    origin_ids = defaultdict(set)
    for booking_id, group_id in current_origins().filter(booking_id__in=[row.pk for row in bookings]).values_list(
        'booking_id', 'original_reservation_id',
    ):
        origin_ids[booking_id].add(group_id)

    missing = []
    if specified:
        covered = [origin_ids[row.pk] for row in bookings if previous_fee(row, 'coach')]
        if not covered or any(len(ids) != 1 for ids in covered) or len(set.union(*covered)) != 1:
            missing.append('原指定費與原組別')
    if assistance:
        anchors = [row.pk for row in bookings if previous_fee(row, 'equipment')]
        if (len(anchors) != 1 or len(origin_ids[anchors[0]]) != 1
                or not reservation.equipment_assistance_time_slot_id
                or sum(previous_fee(row, 'equipment') for row in bookings) != reservation.equipment_rental_fee):
            missing.append('原裝備收費與協助時段')
    return tuple(missing)


def merge_allocations(source, source_bookings, target, target_bookings):
    if not (complete_lesson_prices(source, source_bookings) and complete_lesson_prices(target, target_bookings)):
        return
    if unverified_merged_fees(source, source_bookings) or unverified_merged_fees(target, target_bookings):
        return
    bookings = source_bookings + target_bookings
    records = {**seed_allocations(source, source_bookings), **seed_allocations(target, target_bookings)}
    if not any(records.values()):
        return
    if all(row.one_time_charge_allocations is None or awaiting_split(row) for row in bookings):
        # Store the original components before merging, while the released payroll rule
        # still treats the merged reservation as one group. Actual splitting activates them.
        records = {pk: [*entries, {'kind': AWAITING_SPLIT}]
                   for pk, entries in split_allocations(records).items()}
    else:
        records = split_allocations(records)
    store_allocations(bookings, records)


def charge_entry(reservation, kind, rank, *, event=None):
    source = f'{reservation.pk}:{event}' if event else reservation.pk
    return {
        'kind': kind,
        'key': f'{reservation.group_id}:{kind}:{source}',
        'origin': reservation.pk,
        'rank': rank,
    }


def equipment_fields(reservation):
    return {field: getattr(reservation, field) for field in EQUIPMENT_FIELDS}


def previous_fee(booking, name):
    return (booking.fee_snapshot.get(name) or 0) if isinstance(booking.fee_snapshot, dict) else 0


def seed_allocations(reservation, bookings, *, equipment_booking_id=None):
    """Make an initial in-memory representation without touching the receipt."""
    bookings = sorted(bookings, key=lambda row: (row.date, row.start_time, row.pk))
    if not bookings:
        return {}
    if equipment_booking_id is None:
        marked = [row for row in bookings if previous_fee(row, 'equipment')]
        equipment_booking_id = (marked[0] if len(marked) == 1 else bookings[0]).pk
    has_equipment = bool(reservation.equipment_rental_fee or reservation.equipment_assistance_time_slot_id
                         or reservation.equipment_assistance_time_label)
    has_designation_snapshot = any(previous_fee(row, 'coach') > 0 for row in bookings)
    records = {}
    for rank, row in enumerate(bookings):
        if row.one_time_charge_allocations is not None:
            records[row.pk] = row.one_time_charge_allocations
            continue
        records[row.pk] = []
        amount = previous_fee(row, 'coach')
        if reservation.coach_fee > 0 and (amount > 0 or (rank == 0 and not has_designation_snapshot)):
            records[row.pk].append({**charge_entry(reservation, 'specified', rank),
                                    'amount': amount if has_designation_snapshot else reservation.coach_fee,
                                    'designated_coach': reservation.preferred_coach_id if reservation.is_preferred_coach else None})
        if has_equipment:
            entry = charge_entry(reservation, 'assistance', rank)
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
            if entry['kind'] == 'assistance' and 'service' in entry and not entry.get('inactive')]


def _redistribute_amount(entries, total):
    """Keep existing component shares when a changed amount has to be allocated."""
    weights = [entry.get('amount', 0) for entry in entries]
    denominator = sum(weights)
    if not denominator:
        weights = [1] * len(entries)
        denominator = len(entries)
    allocated = accumulated = 0
    for entry, weight in zip(entries, weights):
        accumulated += weight
        end = total * accumulated // denominator
        entry['amount'] = end - allocated
        allocated = end


def _move_amended_charge(members, records):
    """Keep surviving lessons in a source and move a removed amount to an existing lesson."""
    retained = [(pk, entry.copy()) for pk, entry in members if pk in records]
    if not retained:
        pk = next(iter(records))
        retained = [(pk, members[0][1].copy())]
    return retained


def amended_allocations(reservation, old, lessons, item, *, event, previous, has_difference):
    """A confirmed increase can start a new charge. Edits to its owner reuse the original key."""
    if all(row.one_time_charge_allocations is None for row in old.values()):
        return {}
    before = {row.pk: row.one_time_charge_allocations or [] for row in old.values()}
    details = {
        'equipment': item['equipment'],
        'need_equipment': item['equipment'] in ('assistDuringCourse', 'purchaseAssistanceTime'),
        'equipment_assistance_time_slot_id': item['equipment_assistance_time_slot_id'],
        'equipment_assistance_time_label': item.get('equipment_assistance_time_label', reservation.equipment_assistance_time_label),
    }
    amounts = {'specified': item['coach_fee'], 'assistance': item['equipment_fee']}
    if (before.keys() == {row.pk for row in lessons} and amounts == previous['amounts']
            and details == previous['equipment']):
        return before

    records = {row.pk: [] for row in lessons}
    first_id = lessons[0].pk
    keys = {kind: defaultdict(list) for kind in CHARGE_KINDS}
    for pk, entries in before.items():
        for entry in entries:
            if entry['kind'] in keys:
                keys[entry['kind']][entry['key']].append((pk, entry))

    coach_id = item['preferred_coach_id'] if item['is_preferred_coach'] else None
    returning = bool(coach_id and coach_id != previous['designated_coach'] and any(
        entry.get('designated_coach') == coach_id
        for members in keys['specified'].values() for _, entry in members
    ))
    for kind, by_key in keys.items():
        total = amounts[kind]
        increase = max(0, total - previous['amounts'][kind]) if has_difference else 0
        if kind == 'specified' and (not coach_id or returning):
            increase = 0
        entries = []
        for members in by_key.values():
            retained = _move_amended_charge(members, records)
            if kind == 'assistance':
                # Only the anchor owns the service and its amount. Keep the other
                # lessons linked to the same original purchase for later regrouping.
                original_anchor = next(((pk, entry) for pk, entry in members if 'service' in entry), None)
                if original_anchor is None:
                    for pk, entry in retained:
                        records[pk].append(entry)
                    continue
                original_id, original = original_anchor
                anchor = original_id if original_id in records else retained[0][0]
                service = original.get('service', details) if details == previous['equipment'] else details
                charge = {**original, 'service': service}
                retained = [(pk, {k: v for k, v in entry.items() if k not in ('service', 'amount')})
                            for pk, entry in retained if pk != anchor]
                retained.append((anchor, charge))
                entries.append(charge)
            else:
                if len(by_key) == 1:
                    for row in lessons:
                        if row.pk not in before:
                            retained.append((row.pk, {**retained[0][1], 'rank': len(old) + len(retained), 'amount': 0}))
                entries.extend(entry for _, entry in retained)
            for pk, entry in retained:
                entry.pop('inactive', None)
                if not total and (kind == 'specified' or not details['equipment_assistance_time_slot_id']):
                    entry['inactive'] = True
                records[pk].append(entry)
        _redistribute_amount(entries, total - increase)
        if increase:
            event_entry = charge_entry(reservation, kind, len(old), event=event)
            if kind == 'assistance':
                event_entry['service'] = details
            else:
                event_entry['designated_coach'] = coach_id
            records[first_id].append({**event_entry, 'amount': increase})
    if all(awaiting_split(row) for row in old.values()):
        for entries in records.values():
            entries.append({'kind': AWAITING_SPLIT})
    return records


def payroll_sources(bookings=(), *, order_ids=()):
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
    for row in rows:
        if awaiting_split(row):
            continue
        for entry in row.one_time_charge_allocations:
            if entry.get('inactive') or (entry['kind'] == 'assistance'
                    and not entry.get('service', {}).get('equipment_assistance_time_slot_id')):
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
    visible = {row.pk: row for row in bookings}
    sources = payroll_sources(bookings)
    claimed = published_charge_records(sources, coach.client_id)
    owners = select_owned_charges(sources, claimed, visible, coach)
    history = defaultdict(list)
    if include_history:
        for key, settlement in claimed.items():
            if settlement is None:
                continue
            booking, coach_id, kind, amount = settlement
            if booking in visible and coach_id == coach.pk and visible[booking].reservation.status == 'completed':
                history[booking, kind].append((key, amount))
    return owners, history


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

    lines = list(statement.lines.filter(line_type__in=CHARGE_KINDS).select_related('booking__reservation'))
    legacy = [line for line in lines if line.booking_id and not line.metadata.get('charge_key')]
    orders = {line.metadata['charge_order_id'] for line in lines if line.metadata.get('charge_order_id')}
    orders.update(line.booking.reservation.group_id for line in legacy)
    sources = payroll_sources(order_ids=orders)
    review = '指定費或裝備協助的歸屬已變更，請重新計算草稿。'

    related = defaultdict(list)
    for key, members in sources.items():
        for row, entry in members:
            related[row.pk, entry['kind']].append(key)
    newly_keyed = []
    for line in legacy:
        keys = related[line.booking_id, line.line_type]
        if not keys and (line.booking.one_time_charge_allocations is None or awaiting_split(line.booking)):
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
