"""Pure rules for an explicitly selected reservation partition."""

from dataclasses import dataclass


class SplitBlocked(ValueError):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


FEE_FIELDS = (
    'course_fee', 'coach_fee', 'language_fee', 'equipment_rental_fee',
    'addon_fee', 'discount_amount', 'total_fee', 'payment_amount',
)
ORIGINAL_COACH_FEE_SHIFT = 'original_coach_fee_shift'


@dataclass
class SplitFinances:
    requirements: dict
    blockers: dict
    allocation: dict
    equipment: tuple = ()
    prices: tuple = ()
    snapshots: dict | None = None


def partition_lessons(bookings, selected_ids):
    """Use current Booking IDs only. Never infer a prior grouping from dates."""
    if (not isinstance(selected_ids, list) or not selected_ids
            or any(type(pk) is not int or pk <= 0 for pk in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)):
        raise SplitBlocked('invalid_selection', '請選擇不重複的堂次', 400)
    selected = set(selected_ids)
    if not selected <= {row.pk for row in bookings}:
        raise SplitBlocked('invalid_selection', '堂次不屬於目前課程，請重新核對', 400)
    retained = [row for row in bookings if row.pk not in selected]
    moved = [row for row in bookings if row.pk in selected]
    if not retained:
        raise SplitBlocked('invalid_selection', '原組必須保留至少一堂課程', 400)
    return retained, moved


def shared_dates(retained, moved):
    return {row.date for row in retained} & {row.date for row in moved}


def check_split_staffing(retained, moved, old_coach_id, new_coach_id):
    if shared_dates(retained, moved) and old_coach_id != new_coach_id:
        raise SplitBlocked('same_day_coach', '同一原組同一天的所有堂次必須由同一位教練上課')


def _money_value(value):
    return type(value) is int and value >= 0


def _allocation_inputs(data, ids, unknown):
    if not isinstance(data, dict) or set(data) - {
        'equipment_booking_id', 'addon_booking_id', 'coach_fees', 'reference',
    }:
        raise SplitBlocked('invalid_allocation', '帳務歸屬格式不正確，請重新預覽', 400)
    for key in ('equipment_booking_id', 'addon_booking_id'):
        pk = data.get(key)
        if pk is not None and (type(pk) is not int or pk not in ids):
            raise SplitBlocked('invalid_allocation', '帳務歸屬只能選這組目前的堂次', 400)
    fees = data.get('coach_fees', {})
    if not isinstance(fees, dict) or any(
        key not in unknown or not _money_value(amount) for key, amount in fees.items()
    ):
        raise SplitBlocked('invalid_allocation', '只可為原指定費未記錄的堂次填入非負整數', 400)
    reference = data.get('reference', '')
    if not isinstance(reference, str) or len(reference) > 250:
        raise SplitBlocked('invalid_allocation', '核對依據請填 250 字以內的內部參考', 400)
    return fees, reference.strip()


def plan_split_finances(reservation, retained, moved, data, *, imported=False, bundled_equipment=False):
    """Partition the already charged fees. A historical coach-fee shift does not reprice payroll."""
    from .lesson_coach_fees import recorded_lesson_fees, snapshot_has_decision

    bookings = sorted(retained + moved, key=lambda row: (row.date, row.start_time, row.pk))
    ids = {row.pk for row in bookings}
    snapshots = {row.pk: row.fee_snapshot for row in bookings}
    unknown = [
        str(pk) for pk, snapshot in snapshots.items()
        if not isinstance(snapshot, dict) or not snapshot.get('coach_fee_known', not imported)
    ]
    coach_fees, reference = _allocation_inputs(data, ids, set(unknown))
    equipment_amount, addon_amount = reservation.equipment_rental_fee, reservation.addon_fee
    equipment = bool(bundled_equipment or reservation.equipment_assistance_time_slot_id or
                     reservation.equipment_assistance_time_label or equipment_amount)
    first_id = bookings[0].pk
    recorded_addons = [pk for pk, snapshot in snapshots.items() if isinstance(snapshot, dict)
                       and addon_amount and snapshot.get('addon') == addon_amount]
    default_addon = recorded_addons[0] if len(recorded_addons) == 1 else (first_id if addon_amount == 0 else None)
    addon_id = data.get('addon_booking_id') or default_addon
    default_equipment = default_addon if equipment and bundled_equipment else None
    from .one_time_charges import NO_EQUIPMENT, recorded_equipment
    known_services = recorded_equipment(bookings)
    covered_addons = [(pk, entry['included_addon']) for pk, entry in known_services if entry.get('included_addon')]
    recorded_coverage = len(covered_addons) == 1 and covered_addons[0][1] == addon_amount
    if recorded_coverage:
        default_addon = covered_addons[0][0]
        addon_id = data.get('addon_booking_id') or default_addon
    equipment_id = data.get('equipment_booking_id') or default_equipment
    if known_services:
        equipment_id = None
    needs_addon_reference = bool(addon_amount and (not default_addon or addon_id != default_addon))
    if (equipment_id and not (equipment or reservation.equipment or reservation.need_equipment)) or (
        addon_id and addon_amount is None
    ):
        raise SplitBlocked('invalid_allocation', '原組沒有要指定的收費或裝備服務，請重新預覽', 400)
    if not equipment:
        equipment_id = None  # A no-charge preference applies to both groups, even on an older preview client.
    allocation = {
        'equipment_booking_id': equipment_id, 'addon_booking_id': addon_id,
        'coach_fees': coach_fees, 'reference': reference,
    }
    requirements = {
        'equipment': {'amount': equipment_amount, 'default_booking_id': default_equipment,
                      'bundled_addon': bundled_equipment} if equipment and not known_services else None,
        'addon': {'amount': addon_amount, 'default_booking_id': default_addon,
                  'requires_reference': needs_addon_reference}
        if addon_amount is not None else None,
        'unknown_coach_booking_ids': [int(pk) for pk in unknown],
    }
    blockers = {}
    result = SplitFinances(requirements, blockers, allocation)
    if any(snapshot_has_decision(row.fee_snapshot) for row in bookings) and recorded_lesson_fees(
        reservation, bookings, imported=imported,
    ) is None:
        blockers['fee_source_required'] = '缺少可核對的原堂指定費或課程費，請先核對原單'
        return result
    if reservation.language_fee:
        blockers['language_fee_source_required'] = '語言費缺少逐堂歸屬，請在訂單明細的修改課程／人數與差額核對原單。'
    if reservation.discount_amount or reservation.discount_code or reservation.discount_name:
        blockers['discount_source_required'] = '原組有折扣，請在訂單明細核對原折扣與帳務歸屬。'
    gross = reservation.course_fee + reservation.coach_fee + reservation.language_fee + equipment_amount + (addon_amount or 0)
    if reservation.total_fee != gross or reservation.payment_amount != max(0, gross - reservation.discount_amount):
        blockers['fee_source_required'] = '原總額或應收和帳務明細不符，請在訂單明細核對原單及歷史版本。'
    if equipment and not equipment_id and not known_services:
        blockers['equipment_allocation_required'] = '請在本視窗選擇裝備協助與時段歸屬的堂次。'
    if addon_amount is not None and not addon_id:
        blockers['addon_allocation_required'] = '請先核對原加購項目，再於本視窗選擇一次性加購歸屬的堂次。'
    if bundled_equipment and equipment_id and addon_id and equipment_id != addon_id:
        blockers['bundled_equipment'] = '原加購已含裝備協助，請把裝備與加購指定給同一堂。'
    if covered_addons and (not recorded_coverage or addon_id != default_addon):
        blockers['bundled_equipment'] = '原加購已含裝備協助，請保留已核對的堂次；多筆來源須先核對。'
    if needs_addon_reference and not reference:
        blockers['allocation_reference_required'] = '請在本視窗填寫核對依據（原加購的內部憑證參考）。'
    if set(unknown) - coach_fees.keys() or (unknown and not reference):
        blockers['coach_fee_source_required'] = '原指定費未記錄，請在本視窗填寫逐堂原指定費與內部憑證參考。未收才填 0。'

    if any(
        not isinstance(snapshot, dict) or not _money_value(snapshot.get('course'))
        or any(snapshot.get(key) is not None and not _money_value(snapshot[key])
               for key in ('coach', 'language', 'equipment', 'addon', 'discount'))
        or type(snapshot.get(ORIGINAL_COACH_FEE_SHIFT, 0)) is not int
        for snapshot in snapshots.values()
    ):
        blockers['fee_source_required'] = '缺少可信的逐堂原價，請在訂單明細核對原收款或匯入來源。'
        return result

    fields = ('course', 'coach', 'language', 'equipment', 'addon', 'discount')
    subtotals = {key: sum(snapshot.get(key) or 0 for snapshot in snapshots.values()) for key in fields}
    if (subtotals['course'], subtotals['coach']) != (reservation.course_fee, reservation.coach_fee):
        blockers['fee_source_required'] = '逐堂原課費或指定費加總不符，請在訂單明細核對原收款。'
    if subtotals['language']:
        blockers['language_fee_source_required'] = '逐堂紀錄有語言費，請在訂單明細核對該收費。'
    if subtotals['discount']:
        blockers['discount_source_required'] = '逐堂紀錄有折扣，請在訂單明細核對該折扣。'
    if known_services and sum(item['amount'] for _, item in known_services) != equipment_amount:
        blockers['equipment_source_required'] = '原裝備收費與各堂裝備紀錄不符，請先在訂單歷程核對。'
    if not known_services and subtotals['equipment'] not in (0, equipment_amount):
        blockers['equipment_source_required'] = '逐堂裝備費與原組金額不符，請在訂單明細核對原裝備收費。'
    if subtotals['addon'] not in (0, addon_amount) or sum((snapshot.get('addon') or 0) > 0 for snapshot in snapshots.values()) > 1:
        blockers['addon_source_required'] = '加購明細無法確認為同一筆費用，請在訂單明細核對原加購及收款。'

    amended = {}
    for pk, old in snapshots.items():
        snapshot = old.copy()
        if str(pk) in coach_fees:
            snapshot.update(coach_fee_known=True, original_coach_fee_shift=coach_fees[str(pk)] - (old.get('coach') or 0))
        shift = snapshot.get(ORIGINAL_COACH_FEE_SHIFT, 0)
        if shift > old['course'] or shift < -(old.get('coach') or 0):
            blockers['coach_fee_source_required'] = '補登金額超出該堂已收費用，請重新核對原憑證與金額。'
        if addon_id:
            snapshot.pop('addon', None)
            if pk == addon_id:
                snapshot['addon'] = addon_amount
        if equipment_id and (equipment_amount or any('equipment' in item for item in snapshots.values())):
            snapshot.pop('equipment', None)
            if pk == equipment_id:
                snapshot['equipment'] = equipment_amount
        if snapshot != old:
            amended[pk] = snapshot
    if blockers:
        return result

    prices, services = [], []
    for rows in (retained, moved):
        part_ids = {row.pk for row in rows}
        selected_services = [entry for lesson_id, entry in known_services if lesson_id in part_ids]
        has_service = equipment_id in part_ids
        equipment_fee = sum(entry['amount'] for entry in selected_services) if known_services else (
            equipment_amount if has_service else 0
        )
        fees = {
            'course_fee': sum(snapshots[pk]['course'] for pk in part_ids),
            'coach_fee': sum(snapshots[pk].get('coach') or 0 for pk in part_ids),
            'language_fee': 0,
            'equipment_rental_fee': equipment_fee,
            'addon_fee': addon_amount if addon_id in part_ids else None,
            'discount_amount': 0,
        }
        total = sum(value or 0 for value in fees.values())
        prices.append({**fees, 'total_fee': total, 'payment_amount': total})
        services.append((selected_services[0]['service'] if selected_services else NO_EQUIPMENT) if known_services else {
            'equipment': reservation.equipment if not equipment or has_service else None,
            'need_equipment': reservation.need_equipment if not equipment or has_service else False,
            'equipment_assistance_time_slot_id': reservation.equipment_assistance_time_slot_id if has_service else None,
            'equipment_assistance_time_label': reservation.equipment_assistance_time_label if has_service else '',
        })
    result.prices, result.equipment, result.snapshots = tuple(prices), tuple(services), amended
    return result
