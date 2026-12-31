from Client.models import ModuleSetting


POLICY_KEY = 'lesson_coach_fees'
SNAPSHOT_KEY = 'lesson_coach_fee'
OVERRIDE_MODES = ('inherit', 'charge', 'waive')


def policy_for(client):
    config = ModuleSetting.objects.filter(
        client=client, module__module_sid='booking', module__is_active=True, is_active=True,
    ).values_list('settings', flat=True).first()
    policy = config.get(POLICY_KEY) if isinstance(config, dict) else None
    return policy if isinstance(policy, dict) and policy.get('enabled') is True else None


def template_waives(policy, template_id):
    templates = policy.get('templates') if policy else None
    return isinstance(templates, dict) and templates.get(str(template_id)) == 'waive'


def lesson_coach_fee(*, resort, template, coach, mode='charge'):
    if mode == 'waive':
        return 0
    from .api_views import compute_addon_fees_authoritative
    fee, _, _ = compute_addon_fees_authoritative(
        resort=resort, coach=coach, course_type=template.course_type,
        language='zh', equipment_value=None, people_count=1, bookings_count=1,
        course_template=template,
    )
    return fee


def fee_decision(mode, *, source, actor_id=None, reason=''):
    return {'version': 1, 'mode': mode, 'source': source, 'actor_id': actor_id, 'reason': reason}


def imported_order(group):
    from .models import Payment
    return Payment.all_objects.filter(reservation_group=group, DataJSON__has_key='import_fingerprint').exists()


def snapshot_has_decision(snapshot):
    return isinstance(snapshot, dict) and SNAPSHOT_KEY in snapshot


def _snapshot_rows(rows):
    if not isinstance(rows, list):
        return ()
    return (row for row in rows if isinstance(row, dict) and type(row.get('id')) is int and row['id'] > 0)


def _revision_has_lesson_fee(reservations):
    for reservation in _snapshot_rows(reservations):
        for booking in _snapshot_rows(reservation.get('bookings')):
            fee = booking.get('fee_snapshot')
            if not isinstance(fee, dict) or fee.get('coach_fee_known') is not True:
                continue
            decision = fee.get(SNAPSHOT_KEY)
            amount = fee.get('coach')
            if (isinstance(decision, dict)
                    and type(decision.get('version')) is int and decision['version'] == 1
                    and decision.get('source') in ('staff_link', 'template', 'rule', 'amendment')
                    and decision.get('mode') in ('charge', 'waive')
                    and type(amount) is int and amount >= 0
                    and (decision['mode'] != 'waive' or amount == 0)):
                return True
    return False


def order_has_lesson_fee_history(group):
    from .models import Booking

    if (group.amendments.filter(before_snapshot__lesson_coach_fee_adjustment=True).exists()
            or Booking.all_objects.filter(reservation__group=group, fee_snapshot__has_key=SNAPSHOT_KEY).exists()):
        return True
    if not group.order_number:
        return False
    # A legacy repricing can overwrite lesson rows. The order's own product revisions
    # can still prove a decision existed, but their amounts cannot prove cash receipt.
    reservations = (group.revisions.filter(snapshot__order_number=group.order_number)
                    .order_by('version').values_list('snapshot__reservations', flat=True))
    return any(_revision_has_lesson_fee(rows) for rows in reservations.iterator(chunk_size=32))


def recorded_lesson_fees(reservation, bookings, *, imported, accept_verified_zero=False):
    # Only stored, reconciled lesson amounts can fund an automatic adjustment.
    fees = {row.pk: row.fee_snapshot for row in bookings}
    if not fees or any(
        not isinstance(fee, dict)
        or any(type(fee.get(key)) is not int or fee[key] < 0 for key in ('course', 'coach'))
        or fee.get('coach_fee_known', not imported) is not True
        or ('original_coach_fee_shift' in fee
            and not (accept_verified_zero and type(fee['original_coach_fee_shift']) is int
                     and fee['original_coach_fee_shift'] == 0))
        for fee in fees.values()
    ):
        return None
    if any(sum(fee[key] for fee in fees.values()) != expected
           for key, expected in (('course', reservation.course_fee), ('coach', reservation.coach_fee))):
        return None
    return fees


STAFF_FEE_KEY = 'coachFeeOverride'


def cart_lesson_fees(item, resort, coach, templates, legacy_per_lesson, *, trusted_staff=False):
    policy = policy_for(resort.client)
    if policy is None:
        if trusted_staff and any(STAFF_FEE_KEY in course for course in item['courses']):
            raise ValueError('此學校已暫停逐堂指定費，請工作人員重新確認代客報價')
        return None
    from .scheduler import coach_matches_course_template

    priced = []
    for course, template in zip(item['courses'], templates):
        if coach is not None and (
            not coach_matches_course_template(coach, template)
            or (template.allowed_coaches.exists() and not template.allowed_coaches.filter(pk=coach.pk).exists())
        ):
            raise ValueError('指定教練不符合個別堂次的模板等級或名單')
        override = course.get(STAFF_FEE_KEY) if trusted_staff else None
        waived = template_waives(policy, template.pk)
        decision = override or fee_decision('waive' if waived else 'charge', source='template' if waived else 'rule')
        amount = lesson_coach_fee(resort=resort, template=template, coach=coach, mode=decision['mode'])
        snapshot = {'coach': amount}
        if override or waived or amount != legacy_per_lesson:
            snapshot.update({SNAPSHOT_KEY: decision, 'coach_fee_known': True})
        priced.append(snapshot)
    return priced
