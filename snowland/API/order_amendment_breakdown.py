"""Itemised old/new amounts for an amendment quote. Reports quoted fees; never prices anything."""
from decimal import Decimal

from booking.currency import convert_twd_amount

_UNSPLIT_PHOTO = '金額未拆分，含於加購'

# (key, label, shown even when both sides are zero)
ROWS = (
    ('course', '課程費', True),
    ('coach', '指定費', True),
    ('photo', '攝影（加購／攝影堂次）', True),
    ('addon', '其他加購', False),
    ('equipment', '裝備', True),
    ('language', '語言費', False),
    ('discount', '折扣（人工折抵、優惠）', True),
    ('adjustment', '原議價調整', False),
    ('other_courses', '其他課程（本次未修改）', False),
)


def _item_amounts(fees, amount, *, photography):
    addon = fees['addon'] or 0
    values = {
        'course': 0 if photography else fees['course'],
        'coach': fees['coach'],
        # A generic add-on amount says nothing about its kind: only a photography course counts as photography.
        'photo': fees['course'] + addon if photography else 0,
        'addon': 0 if photography else addon,
        'equipment': fees['equipment'],
        'language': fees['language'],
        'discount': -fees['discount'],
    }
    # Agreed prices can differ from the sum of their fee fields.
    values['adjustment'] = amount - sum(values.values())
    return values


def price_breakdown(items, *, previous_total, new_total, settlement, outcome):
    previous = dict.fromkeys((key for key, _, _ in ROWS), 0)
    new = dict(previous)
    for item in items:
        old_values = _item_amounts(item['previous_fees'], item['previous_amount'], photography=item['photography'])
        kept = item.get('kept_coach_shift', 0)
        new_values = _item_amounts(
            {'course': item['course_fee'] - kept, 'coach': item['coach_fee'] + kept, 'addon': item['addon_fee'],
             'equipment': item['equipment_fee'], 'language': item['language_fee'], 'discount': item['discount_amount']},
            item['new_amount'], photography=item['photography'],
        )
        if not item['coach_fee_known']:
            # This group's unrecorded fee is still inside its agreed amounts. Report that part with its
            # course (or photography) fee. Recorded lessons, a known change and other groups stay as they are.
            host = 'photo' if item['photography'] else 'course'
            unrecorded_part = max(0, min(old_values['coach'] - item.get('previous_known_coach_fee', 0),
                                         new_values['coach'] - item.get('known_coach_fee', 0)))
            for values in (old_values, new_values):
                values[host] += unrecorded_part
                values['coach'] -= unrecorded_part
        for target, values in ((previous, old_values), (new, new_values)):
            for key, value in values.items():
                target[key] += value
    previous['other_courses'] = previous_total - sum(item['previous_amount'] for item in items)
    new['other_courses'] = new_total - sum(item['new_amount'] for item in items)

    unrecorded = any(not item['coach_fee_known'] for item in items)
    # A recorded photography item on an ordinary course has no amount of its own: never report it as zero.
    unsplit = [item for item in items if item.get('photo_recorded') and not item['photography']]
    in_addon = any(item['previous_fees']['addon'] or item['addon_fee'] for item in unsplit)
    photo_note = (_UNSPLIT_PHOTO if in_addon else '金額未拆分') if unsplit else ''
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
            if not previous[key] and not new[key]:
                rows.append({'key': key, 'label': label, 'previous': None, 'new': None, 'difference': None})
                continue
            label = '指定費（部分未記錄）'
        if key == 'photo' and photo_note and not (previous[key] or new[key]):
            rows.append({'key': key, 'label': '攝影', 'previous': None, 'new': None, 'difference': None,
                         'note': photo_note})
            continue
        if key == 'addon' and in_addon:
            label = '加購（含攝影）'
        if always or previous[key] or new[key]:
            rows.append({'key': key, 'label': label, 'previous': previous[key], 'new': new[key],
                         'difference': new[key] - previous[key],
                         **({'note': f'另有攝影加購{photo_note}'} if key == 'photo' and photo_note else {})})
    rounding_previous = total_previous - sum(previous.values())
    rounding_new = total_new - sum(new.values())
    if rounding_previous or rounding_new:
        rows.append({'key': 'rounding', 'label': '匯率進位差', 'previous': rounding_previous,
                     'new': rounding_new, 'difference': rounding_new - rounding_previous})
    return {
        'currency': currency, 'rows': rows, 'previous_total': total_previous, 'new_total': total_new,
        'difference': total_new - total_previous, 'paid': outcome['paid'], 'coach_fee_unrecorded': unrecorded,
        # What confirmation saves: the order-currency balance with older unsettled differences merged in.
        'balance': {
            'amount': outcome['settlement']['balance_amount'] if outcome['settlement'] else outcome['balance'],
            'currency': currency, 'status': outcome['status'], 'includes_prior': outcome['includes_prior'],
        },
    }
