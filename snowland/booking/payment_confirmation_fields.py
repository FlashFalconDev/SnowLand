"""Managed order-number / name rows for school-managed payment_confirmed Email templates.

Only ``payment_confirmed`` + ``email`` templates use this. Every other notification keeps the
shared renderer's plain replacement. A field is shown only when the template's own flag is on
(and, for the name, only while school staff's per-order confirmation of the actual recipient is still valid). Otherwise the whole row,
and any hand-typed ``{order_number}`` / ``{customer_name}`` token with its label, is removed.
"""
import re

EVENT = 'payment_confirmed'
CHANNEL = 'email'

FIELDS = {
    'order_number': {'flag': 'show_order_number', 'row': '訂單編號：{value}',
                     'label': r'(?:訂單編號|訂單號碼|訂單號|Order\s*(?:No\.?|Number|#))'},
    'customer_name': {'flag': 'show_customer_name', 'row': '姓名：{value}',
                      'label': r'(?:客戶姓名|顧客姓名|學員姓名|姓名|親愛的|Dear|Hi|Hello|Name)'},
}
_SEPARATORS = ' \t　、，,;；|｜/／-–—:：'
_GREETING_ONLY = re.compile(r'^(?:您好|你好|先生|小姐|同學|家長|敬啟者|好)?[\s\W_]*$')


def applies(template):
    return template.event == EVENT and template.channel == CHANNEL


def _email(value):
    return str(value or '').strip().casefold()


ADDRESS_SOURCES = {'payment_contact': '付款聯絡 Email', 'booking_contact': '訂課聯絡 Email', 'account': '訂單帳號 Email'}


def computed_address(group):
    """The Email address a payment_confirmed notice is actually sent to, with where it came from.

    Same precedence the scheduler uses: payment contact, then booking contact, then the order account.
    Returns (raw_address, source); raw_address is '' when nothing is set.
    """
    return _address_from_contacts(group, _payment_contact(_latest_payment_data(group)))


def _latest_payment_data(group):
    return group.payments.live().order_by('-created_at', '-pk').values_list('DataJSON', flat=True).first()


def _payment_contact(data):
    contact = data.get('contact') if isinstance(data, dict) else None
    return contact if isinstance(contact, dict) else {}


def _address_from_contacts(group, contact):
    booking_contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
    for source, value in (('payment_contact', contact.get('email')), ('booking_contact', booking_contact.get('email')),
                          ('account', group.user.email if group.user_id else '')):
        if value:
            return value, source
    return '', ''


def candidate_name(group):
    """The only name staff can confirm: the order account's own full name. Never group, learner or payer names."""
    user = group.user if group.user_id else None
    if user is None or not user.is_active:
        return ''
    return user.get_full_name().strip()


def _same_person_name(left, right):
    return ''.join(str(left or '').split()) == ''.join(str(right or '').split())


def supplier_names_other_person(group, name, source, contact):
    """True when the contact that supplies the receiving address names someone other than the order account.

    Then the mailbox belongs to that other person (booked or paid on their behalf), so the account name cannot be
    shown as the recipient. A payer or booker who merely differs in name but does not supply the address changes
    nothing about who receives the Email, and does not count here.
    """
    if source not in ('payment_contact', 'booking_contact'):
        return False
    booking_contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
    supplier = contact if source == 'payment_contact' else booking_contact
    value = supplier.get('name')
    return isinstance(value, str) and bool(value.strip()) and not _same_person_name(value, name)


def recipient_identity(group):
    """Identity and address basis observed at a payment write, independent of unrelated payer data."""
    return _recipient_identity(group, _latest_payment_data(group))


def _recipient_identity(group, payment_data):
    from booking.notification_recipients import channel_recipient

    contact = _payment_contact(payment_data)
    raw, source = _address_from_contacts(group, contact)
    address = channel_recipient('email', raw)
    name = candidate_name(group)
    return (group.user_id, address, source, name,
            bool(name and address and supplier_names_other_person(group, name, source, contact)))


def identity_epoch(group):
    from booking.models import PaymentRecipientIdentityVersion
    return PaymentRecipientIdentityVersion.objects.filter(group=group).values_list('epoch', flat=True).first() or 0


def ensure_identity_row(group):
    from booking.models import PaymentRecipientIdentityVersion
    PaymentRecipientIdentityVersion.objects.get_or_create(group_id=group.pk)


def bump_identity(group_ids):
    """Count one more recipient-identity write for these orders (inside the writer's own transaction)."""
    from django.db.models import F
    from booking.models import PaymentRecipientIdentityVersion

    group_ids = [pk for pk in group_ids if pk]
    if not group_ids:
        return
    PaymentRecipientIdentityVersion.objects.bulk_create(
        [PaymentRecipientIdentityVersion(group_id=pk) for pk in group_ids], ignore_conflicts=True)
    PaymentRecipientIdentityVersion.objects.filter(group_id__in=group_ids).update(epoch=F('epoch') + 1)


def confirmation_state(group):
    """Everything the back office shows and the server re-checks: candidate, address, and confirmation validity.

    Staff reads and writes hold the order lock across the state and version reads.
    """
    from booking.models import PaymentRecipientNameConfirmation
    identity = recipient_identity(group)
    _, address, source, name, other_person = identity
    row = PaymentRecipientNameConfirmation.objects.filter(group=group).select_related('confirmed_by').first()
    valid = _validate_confirmation(row, identity)
    return {'name': name, 'address': address, 'address_source': source, 'confirmation': row, 'valid': valid,
            'other_person': other_person, 'version': f'{identity_epoch(group)}:{group.user_id or 0}'}


def _validate_confirmation(row, identity):
    if row is None or row.invalidated_at:
        return False
    user_id, address, source, name, other_person = identity
    if (user_id and address and name and not other_person and row.confirmed_user_id == user_id
            and row.confirmed_name == name and row.confirmed_address == address
            and row.confirmed_address_source == source):
        return True

    from django.utils import timezone
    from booking.models import PaymentRecipientNameConfirmation
    # Only withdraw the exact confirmation we saw. A newer staff confirmation can commit after a send-time read.
    row.invalidated_at = timezone.now()
    PaymentRecipientNameConfirmation.objects.filter(
        pk=row.pk, confirmed_at=row.confirmed_at, invalidated_at__isnull=True,
    ).update(invalidated_at=row.invalidated_at)
    return False


def withdraw_if_changed(**lookup):
    """Write-time guard: re-judge the confirmations a just-saved row can affect, in the writer's own transaction.

    ``confirmation_state`` stamps ``invalidated_at`` the first time it sees a difference, so running it at every
    save of the account / order / payment turns "A -> B -> A before anyone reads" into a permanent withdrawal.
    """
    from django.db import transaction
    from booking.models import ReservationGroup

    group_ids = []
    if 'group' in lookup:
        group_ids.append(lookup['group'])
    if 'group__user' in lookup:
        group_ids.extend(ReservationGroup.objects.filter(user=lookup['group__user']).values_list('pk', flat=True))
    bump_identity(group_ids)
    _rejudge(lookup)
    # Account writes can run outside an enclosing transaction. Order/payment writers that
    # hold the order lock already serialize against confirmation and need no deferred check.
    if 'group__user' in lookup:
        transaction.on_commit(lambda: _rejudge(lookup), robust=True)


def _rejudge(lookup):
    from django.db.models import Q
    from booking.models import PaymentRecipientNameConfirmation

    query = Q()
    for key, value in lookup.items():
        query |= Q(**{key: value})
    rows = PaymentRecipientNameConfirmation.objects.filter(invalidated_at__isnull=True).filter(query).select_related('group')
    for row in list(rows):
        confirmation_state(row.group)


def payment_email_snapshot(delivery_id, status):
    """Read one consistent view of the data that determines the payment message."""
    from django.contrib.auth import get_user_model
    from django.db.models import Exists, OuterRef, Subquery
    from django.db.models.functions import Trim
    from booking.models import NotificationDelivery, NotificationTemplate, Payment, Reservation

    payment = Payment.objects.live().filter(reservation_group_id=OuterRef('group_id')).order_by('-created_at', '-pk')
    active = Reservation.objects.live().filter(group_id=OuterRef('group_id')).exclude(status__in=['cancelled', 'deleted'])
    template_courses = NotificationTemplate.course_templates.through.objects.filter(
        notificationtemplate_id=OuterRef('template_id'),
    )
    other_accounts = get_user_model().objects.alias(mailbox=Trim('email')).filter(
        mailbox__iexact=Trim(OuterRef('recipient')),
    ).exclude(pk=OuterRef('group__user_id'))
    # At READ COMMITTED, separate queries could combine a new BCC policy with an old
    # confirmation or miss a cancellation. The single read is the send-time cutoff.
    return NotificationDelivery.all_objects.filter(pk=delivery_id, status=status, is_deleted=False).select_related(
        'template', 'group__user', 'group__campus', 'group__client__email_policy',
        'group__payment_recipient_name_confirmation',
    ).annotate(
        latest_payment_status=Subquery(payment.values('status')[:1]),
        latest_payment_data=Subquery(payment.values('DataJSON')[:1]),
        has_active_reservations=Exists(active),
        has_template_courses=Exists(template_courses),
        has_matching_courses=Exists(active.filter(course_template__notification_templates=OuterRef('template_id'))),
        shared_mailbox=Exists(other_accounts),
    ).first()


def payment_email_ineligible(delivery):
    from booking.notification_recipients import channel_recipient

    group = delivery.group
    template = delivery.template
    if group is None or group.is_deleted or group.is_test:
        return 'order_gone'
    if not delivery.has_active_reservations:
        return 'order_cancelled'
    if delivery.latest_payment_status != 'paid':
        return 'payment_not_paid'
    if not channel_recipient(CHANNEL, delivery.recipient):
        return 'invalid_recipient'
    if (not applies(template) or not template.is_active or not group.client_id or template.client_id != group.client_id
            or (template.campus_id and template.campus_id != group.campus_id)
            or (delivery.has_template_courses and not delivery.has_matching_courses)):
        return 'template_not_applicable'
    return None


def name_for_handoff(delivery, bcc):
    """Approve a name from the payment snapshot for the queued address only."""
    identity = _recipient_identity(delivery.group, delivery.latest_payment_data)
    row = getattr(delivery.group, 'payment_recipient_name_confirmation', None)
    valid = _validate_confirmation(row, identity)
    if (valid and not bcc and not delivery.shared_mailbox and delivery.template.show_customer_name
            and (delivery.payload or {}).get('audience') != 'participant' and identity[1] == _email(delivery.recipient)):
        return identity[3]
    return ''


def verified_customer_name(delivery):
    """Return the confirmed recipient name, or '' whenever it cannot be reliably shown.

    Subject, body and managed rows use the same name approved at the final check.
    Never for participant audience, in-app copies, or a message that also goes out as a BCC copy.
    """
    if getattr(delivery, '_suppress_customer_name', False):
        return ''
    return getattr(delivery, '_confirmed_customer_name', '')


def remove_customer_name(text):
    return _strip_fields(text, [('{customer_name}', FIELDS['customer_name']['label'])])


def _remove_token(line, token, label):
    pattern = re.compile(rf'(?:{label}\s*[:：]?\s*)?{re.escape(token)}', re.IGNORECASE)
    return pattern.sub('', line)


def _tidy(line):
    line = re.sub(r'[ \t　]{2,}', ' ', line)
    return line.strip(_SEPARATORS)


def _strip_fields(text, tokens):
    """Remove the given {tokens} with their labels; drop lines that become empty."""
    lines = []
    for line in str(text or '').split('\n'):
        changed = False
        for token, label in tokens:
            if token in line:
                line = _remove_token(line, token, label)
                changed = True
        if changed:
            line = _tidy(line)
            if _GREETING_ONLY.match(line):
                continue
        lines.append(line)
    return '\n'.join(lines)


def render_fields(text, delivery, *, part):
    """Resolve the two managed tokens for one subject/body string. Other tokens are left alone."""
    template = delivery.template
    values = {}
    for key, spec in FIELDS.items():
        if not getattr(template, spec['flag']):
            values[key] = ''
        elif key == 'order_number':
            values[key] = delivery.group.order_number or ''
        else:
            values[key] = verified_customer_name(delivery)
    text = str(text or '')
    removed = [('{' + key + '}', FIELDS[key]['label']) for key, value in values.items() if not value]
    text = _strip_fields(text, removed)
    for key, value in values.items():
        if value:
            text = text.replace('{' + key + '}', value)
    return text


def managed_rows(delivery, *tracked_texts):
    """Rows for selected fields that the template did not already place with a hand-typed token."""
    template = delivery.template
    rows = []
    for key, spec in FIELDS.items():
        if not getattr(template, spec['flag']):
            continue
        if any('{' + key + '}' in str(text or '') for text in tracked_texts):
            continue
        value = delivery.group.order_number or '' if key == 'order_number' else verified_customer_name(delivery)
        if value:
            rows.append(spec['row'].format(value=value))
    return rows
