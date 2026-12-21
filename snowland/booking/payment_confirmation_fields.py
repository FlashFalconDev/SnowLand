"""Managed order-number / name rows for school-managed payment_confirmed Email templates.

Only ``payment_confirmed`` + ``email`` templates use this. Every other notification keeps the
shared renderer's plain replacement. A field is shown only when the template's own flag is on
(and, for the name, when the recipient is provably the account holder). Otherwise the whole row,
and any hand-typed ``{order_number}`` / ``{customer_name}`` token with its label, is removed.
"""
import re

from django.contrib.auth.models import User

from Client.email_policy import bcc_for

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


def verified_customer_name(delivery):
    """Return the account holder's own name, or '' when the recipient cannot be proven to be them.

    Never uses group.name, learner names, the payer's or contact's alternate names. All must hold:
    primary audience, an active order account with a full name, the delivery address is that
    account's own email, no other account shares it, the payer is that same account, and no BCC
    copy would share this message with other people.
    """
    group = delivery.group
    user = group.user if group.user_id else None
    if user is None or not user.is_active or (delivery.payload or {}).get('audience') == 'participant':
        return ''
    name = user.get_full_name().strip()
    address = _email(delivery.recipient)
    if not name or not address or address != _email(user.email):
        return ''
    if User.objects.filter(email__iexact=address).exclude(pk=user.pk).exists():
        return ''
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    if payment is not None and payment.user_id not in (None, user.pk):
        return ''
    if bcc_for(group.client_id, delivery.template.event, delivery.recipient):
        return ''
    return name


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
