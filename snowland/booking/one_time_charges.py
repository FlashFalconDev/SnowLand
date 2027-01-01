"""Original charge identities travel with lessons through grouping and scheduling."""

from collections import defaultdict

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from .lesson_member_origins import current_origins
from .models import Booking, OrderAmendment, OrderRevision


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


def charge_entry(reservation, kind, rank):
    return {
        'kind': kind,
        'key': f'{reservation.group_id}:{kind}:{reservation.pk}',
        'origin': reservation.pk,
        'rank': rank,
    }


def equipment_fields(reservation):
    return {field: getattr(reservation, field) for field in EQUIPMENT_FIELDS}


def previous_fee(booking, name):
    return (booking.fee_snapshot.get(name) or 0) if isinstance(booking.fee_snapshot, dict) else 0


def seed_allocations(reservation, bookings, *, equipment_booking_id=None, first_lesson=False):
    """Make an initial in-memory representation without touching the receipt.

    An automatic reassignment keeps candidate links even on lessons with no fee share,
    so a cancelled first lesson can release the same purchase to the next one.
    """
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
        amount = previous_fee(row, 'coach') if has_designation_snapshot else (reservation.coach_fee if rank == 0 else 0)
        if reservation.coach_fee > 0 and (amount > 0 or first_lesson):
            records[row.pk].append({**charge_entry(reservation, 'specified', rank),
                                    'amount': amount,
                                    'designated_coach': reservation.preferred_coach_id if reservation.is_preferred_coach else None})
        if has_equipment:
            entry = charge_entry(reservation, 'assistance', rank)
            if first_lesson:
                entry['assistance_slot_id'] = reservation.equipment_assistance_time_slot_id
            if row.pk == equipment_booking_id:
                entry.update(amount=reservation.equipment_rental_fee, service=equipment_fields(reservation))
            records[row.pk].append(entry)
        if first_lesson:
            for entry in records[row.pk]:
                entry['first_lesson'] = True
    return records


def store_allocations(bookings, records, *, record_empty=False):
    if not records or (not record_empty and not any(records.values())
                       and all(row.one_time_charge_allocations is None for row in bookings)):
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


def _amend_specified(reservation, old, records, by_origin, item, order_bookings, *, preserve_specified_keys):
    coach_id = item['preferred_coach_id'] if item['is_preferred_coach'] else None
    total = item['coach_fee']
    if not by_origin and coach_id and total:
        by_origin[reservation.pk] = []

    # Existing active purchases keep the remaining fee. Dormant origins only retain their history.
    inactive_origins = {origin for origin, members in by_origin.items()
                        if members and all(entry.get('inactive') for _, entry in members)}
    if len(inactive_origins) == len(by_origin):
        inactive_origins.clear()
    active_origin_count = len(by_origin) - len(inactive_origins)

    known_keys = {}
    for booking in order_bookings:
        for entry in booking.one_time_charge_allocations or ():
            if entry['kind'] == 'specified':
                known_keys.setdefault((entry['origin'], entry.get('designated_coach')), entry['key'])

    active = []
    for origin, members in by_origin.items():
        if origin in inactive_origins:
            for pk, entry in members:
                records[pk if pk in records else next(iter(records))].append(entry.copy())
            continue
        by_lesson = defaultdict(list)
        for pk, entry in members:
            by_lesson[pk].append(entry)
        surviving = [pk for pk in by_lesson if pk in records]
        destinations = surviving or [next(iter(records))]
        if active_origin_count == 1:
            destinations.extend(pk for pk in records if pk not in old and pk not in destinations)
        remembered = {entry['key']: entry for _, entry in members}
        key = known_keys.get((origin, coach_id))
        if preserve_specified_keys or coach_id is None:
            # A retained fee still pays the assigned coach after a substitution or removal of the designation.
            key = next((entry['key'] for _, entry in members if not entry.get('inactive')), key)
        if coach_id and key is None:
            key = f'{reservation.group_id}:specified:{origin}:{coach_id}'
        selected = key if total and (surviving or active_origin_count == 1) else None
        for pk in destinations:
            for entry in by_lesson.get(pk, ()):
                if entry['key'] != selected:
                    records[pk].append({**entry, 'inactive': True})
            if selected is None:
                continue
            previous = next((entry for entry in by_lesson.get(pk, ()) if entry['key'] == selected), None)
            basis = previous or next(iter(by_lesson.get(pk, ())), None)
            if basis is None and not surviving and pk == destinations[0] and members:
                basis = min((entry for _, entry in members), key=lambda entry: entry['rank'])
            entry = {
                'kind': 'specified', 'key': selected, 'origin': origin, 'designated_coach': coach_id,
                'rank': basis['rank'] if basis else len(old) + len(active),
                'amount': basis.get('amount', 0) if basis else 0,
            }
            if remembered.get(selected, {}).get('first_lesson'):
                entry['first_lesson'] = True
            records[pk].append(entry)
            active.append(entry)
        # Retain the identity on a surviving lesson even if its original anchor was removed.
        for key, entry in remembered.items():
            if key != selected and not any(row['key'] == key for pk in destinations for row in records[pk]):
                records[destinations[0]].append({**entry, 'inactive': True})
    _redistribute_amount(active, total)


def _amend_assistance(reservation, records, by_key, item):
    total = item['equipment_fee']
    slot_id = item['equipment_assistance_time_slot_id']
    coverage = item.get('original_equipment_coverage')
    bought = item['equipment'] == 'purchaseAssistanceTime' and (total or slot_id)
    details = {
        'equipment': item['equipment'], 'need_equipment': item['equipment'] in ('assistDuringCourse', 'purchaseAssistanceTime'),
        'equipment_assistance_time_slot_id': slot_id,
        'equipment_assistance_time_label': item.get('equipment_assistance_time_label', reservation.equipment_assistance_time_label),
    }
    services = {}
    for key, members in by_key.items():
        original = min((member for member in members if 'service' in member[1]),
                       key=lambda member: bool(member[1].get('inactive')), default=None)
        if original is not None:
            services[key] = original
    reusable = {key: entry for key, (_, entry) in services.items()
                if not entry.get('included_addon') or total == 0}
    selected = {key for key, entry in reusable.items() if not entry.get('inactive')} if bought and not coverage else set()
    if bought and reusable and not selected and not coverage:
        # A group buys a single assistance service. A merged group may also carry inactive
        # purchases from other sources, which remain inactive while a paid service still exists.
        selected.add(min(reusable, key=lambda key: (reusable[key]['origin'] != reservation.pk, key)))

    active = []
    first_id = next(iter(records))
    for key, members in by_key.items():
        retained = [(pk, entry.copy()) for pk, entry in members if pk in records]
        if key not in services:
            for pk, entry in retained:
                records[pk].append(entry)
            continue
        pk, entry = services[key]
        anchor = pk if pk in records else retained[0][0] if retained else first_id
        for pk, link in retained:
            if pk != anchor:
                records[pk].append(link)
        charge = {**entry}
        if key in selected:
            if (entry['service']['equipment'], entry['service']['equipment_assistance_time_slot_id']) != (item['equipment'], slot_id):
                charge['service'] = details
            charge.pop('inactive', None)
            active.append(charge)
        else:
            charge['inactive'] = True
        records[anchor].append(charge)
    if bought and not active:
        charge = charge_entry(reservation, 'assistance', 0)
        if coverage:
            charge.update(included_addon=coverage['addon_fee'], service=details, amount=total)
            anchor = coverage['booking_id']
        else:
            # A purchase by a split group is distinct from the service that stayed with a sibling.
            charge.update(key=f'{reservation.group_id}:assistance:reservation-{reservation.pk}', service=details, amount=total)
            anchor = first_id
        records[anchor].append(charge)
    _redistribute_amount(active, total)


def amended_allocations(reservation, old, lessons, item, *, order_bookings, preserve_specified_keys=False):
    """Reconcile the existing charge identities against the confirmed reservation."""
    if all(row.one_time_charge_allocations is None for row in old.values()):
        coverage = item.get('original_equipment_coverage')
        if not coverage:
            return {}
        seeded = seed_allocations(reservation, lessons, equipment_booking_id=coverage['booking_id'])
        records = {pk: [entry for entry in entries if entry['kind'] == 'specified']
                   for pk, entries in seeded.items()}
        _amend_assistance(reservation, records, {}, item)
        return records
    records = {row.pk: [] for row in sorted(lessons, key=lambda row: (row.date, row.start_time, row.pk))}
    specified = defaultdict(list)
    assistance = defaultdict(list)
    for booking in old.values():
        for entry in booking.one_time_charge_allocations or ():
            if entry['kind'] == 'specified':
                specified[entry['origin']].append((booking.pk, entry))
            elif entry['kind'] == 'assistance':
                assistance[entry['key']].append((booking.pk, entry))
    _amend_specified(reservation, old, records, specified, item, order_bookings,
                     preserve_specified_keys=preserve_specified_keys)
    _amend_assistance(reservation, records, assistance, item)
    if all(awaiting_split(row) for row in old.values()):
        for entries in records.values():
            entries.append({'kind': AWAITING_SPLIT})
    return records


def _unpaid_cancellations(order_ids):
    """Cancelled groups the customer paid nothing for: refunded in full, or cancelled before any payment."""
    from .amendment_workflow import REFUND_STATUSES

    unpaid, waiting = set(), defaultdict(set)
    for order_id, status, balance, details in OrderAmendment.objects.live().filter(group_id__in=order_ids).order_by(
        'group_id', 'pk',
    ).values_list('group_id', 'status', 'balance_amount', 'revision__snapshot__adjustment_details'):
        if (details and details.get('kind') == 'partial_cancel' and details.get('retained_cancellation_amount') == 0
                and (balance < 0 or status == 'included_in_order')):
            waiting[order_id].add(details['reservation_id'])
        # A superseded refund follows the successor balance. Whole-order cancellation has its own settlement.
        if status in (*REFUND_STATUSES, 'cancelled'):
            waiting.pop(order_id, None)
        elif status != 'superseded':
            unpaid.update(waiting.pop(order_id, set()))
    return unpaid.union(*waiting.values())


def payroll_sources(bookings=(), *, order_ids=()):
    """Resolve all candidates with one order-wide query, before reading any coach's rates."""
    ids = set(order_ids) | {row.reservation.group_id for row in bookings}
    if not ids:
        return {}
    rows = Booking.objects.live().filter(
        reservation__group_id__in=ids, one_time_charge_allocations__isnull=False,
    ).select_related(
        'reservation__course_type__category', 'reservation__course_template', 'reservation__group',
        'course_template__course_type__category',
    )
    sources = defaultdict(list)
    original_assistance_slots = {}
    inactive_assistance = set()
    assistance_payers = defaultdict(dict)
    cancelled_purchase_groups = set()
    removed_designations, paid_designations = set(), set()
    for row in rows:
        if awaiting_split(row):
            continue
        active_reservation = row.reservation.status not in ('cancelled', 'deleted')
        for entry in row.one_time_charge_allocations:
            if (entry['kind'] == 'assistance' and entry.get('first_lesson') and not entry.get('inactive')
                    and row.reservation.equipment_rental_fee):
                payers = assistance_payers[entry['key']]
                payers[row.reservation_id] = payers.get(row.reservation_id, False) or 'service' in entry
                if row.reservation.status == 'cancelled':
                    cancelled_purchase_groups.add(row.reservation_id)
            if entry['kind'] == 'assistance' and entry.get('first_lesson') and 'service' in entry:
                if entry.get('inactive'):
                    inactive_assistance.add(entry['key'])
                else:
                    original_assistance_slots[entry['key']] = entry['service'].get('equipment_assistance_time_slot_id')
            if entry['kind'] == 'specified' and entry.get('first_lesson'):
                if entry.get('inactive'):
                    removed_designations.add(entry['key'])
                elif entry.get('amount', 0) > 0:
                    paid_designations.add((entry['key'], row.reservation_id))
                    if row.reservation.status == 'cancelled':
                        cancelled_purchase_groups.add(row.reservation_id)
            if entry.get('inactive') or not active_reservation:
                continue
            if (entry['kind'] == 'assistance' and not entry.get('assistance_slot_id')
                    and not entry.get('service', {}).get('equipment_assistance_time_slot_id')):
                continue
            sources[entry['key']].append((row, entry))

    refunded_groups = cancelled_purchase_groups & _unpaid_cancellations(ids) if cancelled_purchase_groups else set()
    for key, payers in assistance_payers.items():
        # The charge can be marked on a lesson of another group, so follow the group that holds the money.
        holders = {reservation_id for reservation_id, has_service in payers.items() if has_service} or set(payers)
        if holders <= refunded_groups:
            inactive_assistance.add(key)
    refunded_designations = {key for key, reservation_id in paid_designations if reservation_id in refunded_groups}
    retained_designations = {key for key, reservation_id in paid_designations if reservation_id not in refunded_groups}
    for key in (removed_designations | refunded_designations) - retained_designations:
        sources.pop(key, None)

    first_lesson_assistance = {
        key: original_assistance_slots.get(key, members[0][1].get('assistance_slot_id'))
        for key, members in sources.items()
        if members[0][1]['kind'] == 'assistance' and members[0][1].get('first_lesson')
    }
    if first_lesson_assistance:
        from Resorts.models import EquipmentAssistanceTimeSlot
        slots = EquipmentAssistanceTimeSlot.objects.in_bulk(set(first_lesson_assistance.values()) - {None})
        for key, slot_id in first_lesson_assistance.items():
            # A cancelled class may release the award. A removed purchase does not.
            if key in inactive_assistance or slot_id not in slots:
                del sources[key]
                continue
            service_booking, _ = min(sources[key], key=_lesson_order)
            sources[key] = [
                (row, {**entry, 'service_booking': service_booking, 'assistance_slot': slots[slot_id]})
                for row, entry in sources[key]
            ]
    # Completion revisions distinguish groups that finished before the original lesson.
    # A single lookup covers all shared charges in this payroll or course-page request.
    shared_completed = []
    for members in sources.values():
        if members[0][1].get('first_lesson'):
            continue
        completed = [row for row, _ in members if row.reservation.status == 'completed']
        if len({row.reservation_id for row in completed}) > 1:
            shared_completed.extend(completed)
    if shared_completed:
        completion_versions = {}
        for order_id, reservation_id, version in OrderRevision.objects.live().filter(
            group_id__in={row.reservation.group_id for row in shared_completed},
            snapshot__has_key='completed_reservation_id',
        ).order_by('-version').values_list('group_id', 'snapshot__completed_reservation_id', 'version'):
            completion_versions.setdefault((order_id, reservation_id), version)
        for row in shared_completed:
            row.charge_completion_version = completion_versions.get((row.reservation.group_id, row.reservation_id))
    return sources


def published_charge_records(sources, tenant_id, *, exclude_statement=None):
    """Batch by the immutable order id, including rows whose lesson was removed."""
    from Coach.models import PayrollCourseSupplement, PayrollLine

    if not sources:
        return {}
    order_ids = {rows[0][0].reservation.group_id for rows in sources.values()}
    lines = PayrollLine.all_objects.filter(
        Q(booking__reservation__group_id__in=order_ids) | Q(metadata__charge_order_id__in=order_ids),
        is_deleted=False, statement__is_deleted=False, line_type__in=CHARGE_KINDS, total_amount__gt=0,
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
    supplements = PayrollCourseSupplement.objects.filter(
        source_order_id__in=order_ids, source_statement__coach__client_id=tenant_id,
    ).exclude(included_awards=[]).values_list('booking_id', 'source_statement__coach_id', 'included_awards')
    for booking, coach, awards in supplements:
        for award in awards:
            claimed[award['key']] = (booking, coach, award['kind'], award['amount'])
    return claimed


def period_charge_candidates(sources, period_start, period_end):
    """Use a completed group's lesson in this period when its charge anchor is outside it."""
    payable = defaultdict(list)
    fallback = []
    for key, candidates in sources.items():
        groups = defaultdict(list)
        for row, entry in candidates:
            groups[row.reservation_id].append((row, entry))
        for members in groups.values():
            in_period = [(row, entry) for row, entry in members if period_start <= row.date <= period_end]
            if in_period:
                payable[key].extend(in_period)
            else:
                anchor, entry = min(members, key=lambda pair: (pair[1]['rank'], pair[0].pk))
                if anchor.reservation.status == 'completed':
                    fallback.append((key, anchor, entry))
    if not fallback:
        return payable

    lessons = defaultdict(list)
    for row in Booking.objects.live().filter(
        reservation_id__in={row.reservation_id for _, row, _ in fallback}, date__range=(period_start, period_end),
        one_time_charge_allocations__isnull=False,
    ).select_related('reservation__course_type__category', 'reservation__course_template', 'reservation__group',
                     'course_template__course_type__category').order_by('date', 'start_time', 'pk'):
        if not awaiting_split(row):
            lessons[row.reservation_id].append(row)
    for key, anchor, entry in fallback:
        if entry['kind'] == 'assistance' and 'service_booking' not in entry:
            entry = {**entry, 'service_booking': anchor}
        payable[key].extend((row, entry) for row in lessons[anchor.reservation_id])
    return payable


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


def _charge_candidate_order(candidate):
    booking, entry = candidate
    return (getattr(booking, 'charge_completion_version', None) or float('inf'),
            entry.get('priority', 0), entry['rank'], booking.pk)


def _lesson_order(candidate):
    row, _ = candidate
    return row.date, row.start_time, row.pk


def select_owned_charges(sources, claimed, visible, coach, *, period_candidates=None):
    from Coach.payroll import lesson_pay_rules

    lesson_choices = {}
    owned = defaultdict(list)
    for key, candidates in sources.items():
        if key in claimed:
            continue
        first_lesson = any(entry.get('first_lesson') for _, entry in candidates)
        if first_lesson:
            candidates = sorted(candidates, key=_lesson_order)
        else:
            completed = [(row, entry) for row, entry in candidates
                         if row.reservation.status == 'completed' and row.reservation.preferred_coach_id]
            candidates = sorted(completed or candidates, key=_charge_candidate_order)
        owner, entry = candidates[0]
        if owner.reservation.preferred_coach_id is None:
            continue
        if owner.reservation.preferred_coach_id != coach.pk:
            continue
        # The payroll period can move the line to another lesson in the winning group.
        # It cannot make a different group the owner of the same charge.
        if period_candidates is not None:
            candidates = sorted(period_candidates.get(key, ()), key=_lesson_order if first_lesson else _charge_candidate_order)
        lessons = [row for row, _ in candidates if row.reservation_id == owner.reservation_id]
        if lessons:
            lesson_choices[key, entry['kind']] = lessons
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
    from Coach.payroll import _money, assistance_pay_rule, pay_rules_by_date
    from Coach.payroll_awards import assistance_service_date

    lines = list(statement.lines.filter(line_type__in=CHARGE_KINDS).select_related(
        'booking__reservation__equipment_assistance_time_slot',
    ))
    legacy = [line for line in lines if line.booking_id and not line.metadata.get('charge_key')]
    orders = {line.metadata['charge_order_id'] for line in lines if line.metadata.get('charge_order_id')}
    orders.update(line.booking.reservation.group_id for line in legacy)
    sources = payroll_sources(order_ids=orders)
    payable = period_charge_candidates(sources, statement.period_start, statement.period_end)
    review = '指定費或裝備協助的歸屬已變更，請重新計算草稿。'

    related = defaultdict(list)
    for key, members in payable.items():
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

    owned = select_owned_charges(sources, claimed, {line.booking_id for line in submitted}, statement.coach,
                                 period_candidates=payable)
    lessons = {}
    for line in submitted:
        key = line.metadata['charge_key']
        if key not in owned.get((line.booking_id, line.line_type), ()):
            raise ValueError(review)
        candidate = next(((row, entry) for row, entry in payable[key]
                          if row.pk == line.booking_id and row.reservation.preferred_coach_id == statement.coach_id
                          and row.reservation.status == 'completed'), None)
        if candidate is None:
            raise ValueError(review)
        row, entry = candidate
        service_lesson = entry.get('service_booking', row)
        rate_date = service_lesson.date
        if line.line_type == 'assistance':
            rate_date = assistance_service_date(
                rate_date, entry.get('assistance_slot', line.booking.reservation.equipment_assistance_time_slot),
            )
        lessons[line.pk] = (service_lesson, rate_date)
    rules = pay_rules_by_date(lessons.values(), statement.coach)
    for line in submitted:
        service_lesson, rate_date = lessons[line.pk]
        rule = rules[service_lesson.pk, rate_date]
        if line.line_type == 'assistance':
            rule = assistance_pay_rule(rule, statement.coach, rate_date)
            expected = _money(rule.hourly_rate * rule.assistance_hour_factor) if rule else 0
        else:
            if rule is None or isinstance(rule, ValueError):
                raise ValueError('指定費或裝備協助的薪資規則待確認，請核對規則並重新計算草稿。')
            expected = rule.specified_fee
        if expected != line.total_amount:
            raise ValueError('指定費或裝備協助的薪資金額已變更，請重新計算草稿。')
    if newly_keyed:
        PayrollLine.all_objects.bulk_update(newly_keyed, ('metadata',))
