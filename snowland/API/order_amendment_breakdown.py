"""Itemised old/new amounts for an amendment quote. Reports quoted fees; never prices anything."""
from decimal import Decimal

from booking.currency import convert_twd_amount

# (key, label, shown even when both sides are zero)
ROWS = (
    ('course', '課程費', True),
    ('coach', '指定費', True),
    ('photo', '攝影（加購／攝影堂次）', True),
    ('equipment', '裝備', True),
    ('language', '語言費', False),
    ('discount', '折扣（人工折抵、優惠）', True),
    ('adjustment', '原議價調整', False),
    ('other_courses', '其他課程（本次未修改）', False),
)


def _item_amounts(fees, amount, *, photography):
    values = {
        'course': 0 if photography else fees['course'],
        'coach': fees['coach'],
        'photo': (fees['course'] if photography else 0) + (fees['addon'] or 0),
        'equipment': fees['equipment'],
        'language': fees['language'],
        'discount': -fees['discount'],
    }
    # Agreed prices can differ from the sum of their fee fields.
    values['adjustment'] = amount - sum(values.values())
    return values


def price_breakdown(items, *, previous_total, new_total, settlement, paid):
    previous = dict.fromkeys((key for key, _, _ in ROWS), 0)
    new = dict(previous)
    for item in items:
        for target, fees, amount in (
            (previous, item['previous_fees'], item['previous_amount']),
            (new, {'course': item['course_fee'], 'coach': item['coach_fee'], 'addon': item['addon_fee'],
                   'equipment': item['equipment_fee'], 'language': item['language_fee'],
                   'discount': item['discount_amount']}, item['new_amount']),
        ):
            for key, value in _item_amounts(fees, amount, photography=item['photography']).items():
                target[key] += value
    previous['other_courses'] = previous_total - sum(item['previous_amount'] for item in items)
    new['other_courses'] = new_total - sum(item['new_amount'] for item in items)

    # An unrecorded designation fee is still inside the agreed amounts. Report it with the course
    # (or photography) fee so the column keeps adding up, and mark the designation row unrecorded.
    unrecorded = any(not item['coach_fee_known'] for item in items)
    if unrecorded:
        host = 'photo' if all(item['photography'] for item in items) else 'course'
        for values in (previous, new):
            values[host] += values['coach']
            values['coach'] = 0

    currency = settlement.get('currency', 'TWD') if settlement else 'TWD'
    if settlement:
        rate = Decimal(settlement['rate'])
        for values in (previous, new):
            for key in values:
                values[key] = convert_twd_amount(values[key], rate, currency)
        total_previous, total_new = settlement['previous_total'], settlement['new_total']
    else:
        total_previous, total_new = previous_total, new_total

    rows = []
    for key, label, always in ROWS:
        if key == 'coach' and unrecorded:
            rows.append({'key': key, 'label': label, 'previous': None, 'new': None, 'difference': None})
        elif always or previous[key] or new[key]:
            rows.append({'key': key, 'label': label, 'previous': previous[key], 'new': new[key],
                         'difference': new[key] - previous[key]})
    rounding_previous = total_previous - sum(previous.values())
    rounding_new = total_new - sum(new.values())
    if rounding_previous or rounding_new:
        rows.append({'key': 'rounding', 'label': '匯率進位差', 'previous': rounding_previous,
                     'new': rounding_new, 'difference': rounding_new - rounding_previous})
    return {
        'currency': currency, 'rows': rows, 'previous_total': total_previous, 'new_total': total_new,
        'difference': total_new - total_previous, 'paid': paid, 'coach_fee_unrecorded': unrecorded,
    }
