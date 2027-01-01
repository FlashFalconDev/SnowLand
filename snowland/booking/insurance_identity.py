"""Taiwan document validation and versioning for SnowLand insurance."""
import re

from .insurance_ledger_models import InsuranceLedgerEntry


ID_TYPES = ('national_id', 'resident_certificate')
REGION_CODES = dict(zip('ABCDEFGHJKLMNPQRSTUVXYWZIO', range(10, 36)))
ID_REQUIRED = '證件待核對，請先補齊有效的身分證統一編號或居留證統一證號'
ID_LOCKED = '此筆已投保或已有保費紀錄，請交由保險與財務核對證件'
ID_CONFLICT = '證件資料已更新，請重新載入後再填寫'


def normalize_id_number(value):
    if not isinstance(value, str):
        return ''
    value = value.strip()
    return value.upper() if value.isascii() else value


def insurance_id_valid(id_type, number):
    # See docs/insurance-eligibility.md for the government encoding references.
    number = normalize_id_number(number)
    if id_type == 'national_id':
        pattern = r'[A-Z][12][0-9]{8}'
    elif id_type == 'resident_certificate':
        pattern = r'[A-Z][89A-D][0-9]{8}'
    else:
        return False
    if not re.fullmatch(pattern, number):
        return False
    tens, units = divmod(REGION_CODES[number[0]], 10)
    second = REGION_CODES[number[1]] % 10 if number[1] in 'ABCD' else int(number[1])
    digits = (second, *map(int, number[2:]))
    weights = (8, 7, 6, 5, 4, 3, 2, 1, 1)
    return (tens + 9 * units + sum(digit * weight for digit, weight in zip(digits, weights))) % 10 == 0


def insurance_id_type_missing(id_type):
    return id_type is None or (isinstance(id_type, str) and not id_type.strip())


def infer_insurance_id_type(number):
    # The two validated formats have disjoint second characters.
    return next((id_type for id_type in ID_TYPES if insurance_id_valid(id_type, number)), None)


def insurance_id_type_for_display(data):
    if not isinstance(data, dict):
        return None
    id_type = data.get('id_type')
    return infer_insurance_id_type(data.get('id_number')) if insurance_id_type_missing(id_type) else id_type


def insurance_id_ready(data):
    if not isinstance(data, dict):
        return False
    id_type, number = data.get('id_type'), data.get('id_number')
    if insurance_id_type_missing(id_type):
        return infer_insurance_id_type(number) is not None
    return insurance_id_valid(id_type, number)


def identity_version(data):
    return data.get('id_version', 0)


def mask_id_number(value):
    number = normalize_id_number(value)
    return '••••••' + number[-2:] if len(number) > 4 else '••••••' if number else ''


def stored_identity_fields(data):
    return {key: data[key] for key in ('id_type', 'id_number', 'id_version') if key in data}


def identity_changes_locked(member, *, has_deduction):
    return (
        member.insurance_processing_status == 'insured'
        or bool(member.insurance_premium_amount and member.insurance_premium_amount > 0)
        or has_deduction
    )


def inferred_identity_fields_for_save(member, *, cutoff_closed):
    '''Fill document metadata only during an existing, unlocked insurance save.'''
    data = member.insurance_data or {}
    if (cutoff_closed or not insurance_id_type_missing(data.get('id_type'))
            or data.get('insurance_residency') == 'non_resident'):
        return {}
    id_type = infer_insurance_id_type(data.get('id_number'))
    if not id_type or identity_changes_locked(member, has_deduction=identity_deductions(
        member.reservation.group.client_id,
    ).filter(member_record_id=member.pk).exists()):
        return {}
    return {'id_type': id_type, 'id_version': identity_version(data) + 1}


def identity_deductions(tenant_id):
    return InsuranceLedgerEntry.objects.filter(
        account__client_id=tenant_id, kind=InsuranceLedgerEntry.Kind.DEDUCTION,
    )


def masked_correction_reason(reason, *numbers):
    # Redact the prior value even when it was an arbitrary legacy string.
    for number in sorted(filter(None, map(normalize_id_number, numbers)), key=len, reverse=True):
        reason = re.sub(re.escape(number), '••••••', reason, flags=re.IGNORECASE)
    return re.sub(r'\b[A-Z][12A-D89][0-9]{8}\b', '••••••', reason, flags=re.IGNORECASE)
