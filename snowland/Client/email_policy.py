"""租戶信件政策：忘記密碼信文字覆寫、副本（BCC）收件人、多個訂單管理通知信箱。"""
import re

from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator
from django.db import transaction

from .models import ClientEmailPolicy

CONTROL_CHARACTER = re.compile(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]')
URL_LIKE = re.compile(r'(?:https?:|www\.|//|[a-z0-9-]+\.(?:com|net|org|tw|jp|io|co|me|cc|app|link|xyz|info)\b)', re.I)
MAX_ADDRESSES = 3
ORDER_MANAGEMENT_MAX_LENGTH = 200  # Client.order_management_email 欄位長度

# 忘記密碼信可覆寫的 6 句；default 與原本寫死的字串完全相同。
RESET_TEXT_FIELDS = {
    'subject': {'label': '信件標題', 'max': 80, 'default': '{brand} 會員密碼重設'},
    'intro': {'label': '開頭說明', 'max': 300,
              'default': '我們收到有人為此電子郵件申請重設「{brand}」會員密碼。請按下方按鈕設定新的密碼。'},
    'button': {'label': '按鈕文字', 'max': 20, 'default': '重設密碼'},
    'fallback_hint': {'label': '連結備用說明', 'max': 300, 'default': '若按鈕無法開啟，請複製以下完整連結到瀏覽器：'},
    'validity_line': {'label': '有效期限說明', 'max': 300, 'default': '此連結自寄出起 {validity}內有效，逾期請重新申請。'},
    'footer': {'label': '結尾提醒', 'max': 300, 'default': '如果不是您本人申請，請忽略這封信，您的密碼不會被更改。'},
}
# 純文字版沿用原本的分行寫法，只在被覆寫時才用同一句取代。
COPY_EVENTS = {
    'order_created': '訂單成立',
    'payment_confirmed': '付款完成',
    'amendment_notice': '改單／補款／退款回執',
}
_email_validator = EmailValidator()


class PolicyError(Exception):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.message = message
        self.field = field


def validate_reset_text(key, value):
    """回傳修剪後的字串；空白回傳 ''（= 預設）。無效則拋 PolicyError。"""
    spec = RESET_TEXT_FIELDS[key]
    if value is None:
        return ''
    if not isinstance(value, str):
        raise PolicyError('格式不正確', key)
    value = value.strip()
    if not value:
        return ''
    label = spec['label']
    if len(value) > spec['max']:
        raise PolicyError(f'{label}最多 {spec["max"]} 字', key)
    if CONTROL_CHARACTER.search(value):
        raise PolicyError(f'{label}不可含換行或控制字元', key)
    if '<' in value or '>' in value:
        raise PolicyError(f'{label}不可含 < 或 >', key)
    if URL_LIKE.search(value):
        raise PolicyError(f'{label}不可含網址或連結', key)
    if key == 'validity_line' and '{validity}' not in value:
        raise PolicyError('有效期限說明必須保留 {validity}', key)
    return value


def clean_reset_texts(data):
    if not isinstance(data, dict):
        raise PolicyError('格式不正確', 'texts')
    unknown = set(data) - set(RESET_TEXT_FIELDS)
    if unknown:
        raise PolicyError('不支援的欄位', sorted(unknown)[0])
    return {key: text for key, text in ((k, validate_reset_text(k, v)) for k, v in data.items()) if text}


def reset_texts_for(client_id):
    """寄信時使用：任何儲存值不合法就靜默回預設，忘記密碼絕不因此失敗。"""
    stored = {}
    try:
        row = ClientEmailPolicy.objects.filter(client_id=client_id).only('texts').first() if client_id else None
        if row and isinstance(row.texts, dict):
            stored = row.texts
    except Exception:
        stored = {}
    result = {}
    for key, spec in RESET_TEXT_FIELDS.items():
        try:
            value = validate_reset_text(key, stored.get(key))
        except (PolicyError, Exception):
            value = ''
        result[key] = value or spec['default']
    return result


def fill_variables(text, brand, validity):
    return text.replace('{brand}', brand).replace('{validity}', validity)


def split_addresses(raw):
    if isinstance(raw, str):
        raw = raw.replace('，', ',').replace(';', ',').replace('\n', ',').split(',')
    return raw


def clean_addresses(raw, field, *, limit=MAX_ADDRESSES):
    """trim、轉小寫、去重、驗證格式、最多 limit 個。拒絕逗號與換行（清單內單一元素）。"""
    if raw in (None, ''):
        return []
    if not isinstance(raw, (list, tuple)):
        raise PolicyError('格式不正確', field)
    result = []
    for item in raw:
        if not isinstance(item, str):
            raise PolicyError('格式不正確', field)
        value = item.strip().lower()
        if not value:
            continue
        if ',' in value or '，' in value or ';' in value or CONTROL_CHARACTER.search(value) or ' ' in value:
            raise PolicyError(f'信箱格式不正確：{value[:60]}', field)
        try:
            _email_validator(value)
        except ValidationError:
            raise PolicyError(f'信箱格式不正確：{value[:60]}', field) from None
        if '.' not in value.rpartition('@')[2] or not value.isascii():
            raise PolicyError(f'信箱格式不正確：{value[:60]}', field)
        if value not in result:
            result.append(value)
    if len(result) > limit:
        raise PolicyError(f'最多 {limit} 個信箱', field)
    return result


def clean_copy_events(data):
    if data is None:
        data = {}
    if not isinstance(data, dict) or set(data) - set(COPY_EVENTS):
        raise PolicyError('格式不正確', 'copy_events')
    if any(type(v) is not bool for v in data.values()):
        raise PolicyError('格式不正確', 'copy_events')
    return {key: data.get(key, True) for key in COPY_EVENTS}


def policy_payload(client):
    row = ClientEmailPolicy.objects.filter(client=client).first()
    stored = row.texts if row and isinstance(row.texts, dict) else {}
    events = row.copy_events if row and isinstance(row.copy_events, dict) else {}
    return {
        'texts': {key: (stored.get(key) if isinstance(stored.get(key), str) else '') for key in RESET_TEXT_FIELDS},
        'defaults': {key: spec['default'] for key, spec in RESET_TEXT_FIELDS.items()},
        'limits': {key: spec['max'] for key, spec in RESET_TEXT_FIELDS.items()},
        'labels': {key: spec['label'] for key, spec in RESET_TEXT_FIELDS.items()},
        'copy_emails': list(row.copy_emails) if row and isinstance(row.copy_emails, list) else [],
        'copy_events': {key: events.get(key, True) is not False for key in COPY_EVENTS},
        'copy_event_labels': dict(COPY_EVENTS),
        'max_copy_emails': MAX_ADDRESSES,
        'updated_at': row.updated_at.isoformat() if row else None,
    }


def save_policy(client, user, data):
    """data 可含 texts / copy_emails / copy_events；只更新有送的鍵。回傳最新 payload。"""
    # 先全部驗證，通過才建立／更新資料列，避免 400 還留下空列。
    cleaned = {}
    if 'texts' in data:
        cleaned['texts'] = clean_reset_texts(data['texts'])
    if 'copy_emails' in data:
        cleaned['copy_emails'] = clean_addresses(data['copy_emails'], 'copy_emails')
    if 'copy_events' in data:
        cleaned['copy_events'] = clean_copy_events(data['copy_events'])
    with transaction.atomic():
        row, _ = ClientEmailPolicy.objects.get_or_create(client=client)
        for field, value in cleaned.items():
            setattr(row, field, value)
        row.updated_by = user if getattr(user, 'pk', None) else None
        row.save()
    return policy_payload(client)


def restore_defaults(client, user, key=None):
    if key is not None and key not in RESET_TEXT_FIELDS:
        raise PolicyError('不支援的欄位', key)
    with transaction.atomic():
        row, _ = ClientEmailPolicy.objects.get_or_create(client=client)
        texts = dict(row.texts) if isinstance(row.texts, dict) else {}
        if key is None:
            texts = {}
        else:
            texts.pop(key, None)
        row.texts = texts
        row.updated_by = user if getattr(user, 'pk', None) else None
        row.save()
    return policy_payload(client)


def bcc_for(client_id, event, to_email=''):
    """副本（BCC）清單。只對 COPY_EVENTS 內的事件有效；排除與收件人相同的地址。
    忘記密碼等其他信件不會呼叫此函式，也沒有對應事件。事件關閉、無設定或讀取失敗都回空清單。"""
    if event not in COPY_EVENTS or not client_id:
        return []
    try:
        row = ClientEmailPolicy.objects.filter(client_id=client_id).first()
        return bcc_from_policy(row, event, to_email)
    except Exception:
        return []


def bcc_from_policy(row, event, to_email):
    if not row or not isinstance(row.copy_emails, list):
        return []
    events = row.copy_events if isinstance(row.copy_events, dict) else {}
    if events.get(event, True) is False:
        return []
    recipients = {str(a).strip().lower() for a in (to_email if isinstance(to_email, (list, tuple)) else [to_email])}
    result = []
    for item in row.copy_emails[:MAX_ADDRESSES]:
        try:
            addresses = clean_addresses([item], 'copy_emails')
        except PolicyError:
            continue
        for address in addresses:
            if address not in recipients and address not in result:
                result.append(address)
    return result


def parse_management_emails(value):
    """Client.order_management_email 可存多個以逗號分隔的地址；單一舊值照舊可用。壞地址略過。"""
    result = []
    for part in split_addresses(str(value or '')):
        part = part.strip().lower()
        if not part:
            continue
        try:
            addresses = clean_addresses([part], 'order_management_email')
        except PolicyError:
            continue
        for address in addresses:
            if address not in result:
                result.append(address)
    return result[:MAX_ADDRESSES]


def clean_management_emails(raw):
    """儲存用：字串（逗號／換行分隔）或清單，回傳逗號串；最多 3 個、總長不超過欄位長度。"""
    items = split_addresses(raw) if isinstance(raw, str) else raw
    if items in (None, ''):
        return ''
    addresses = clean_addresses(items, 'order_management_email')
    joined = ','.join(addresses)
    if len(joined) > ORDER_MANAGEMENT_MAX_LENGTH:
        raise PolicyError(f'信箱合計最多 {ORDER_MANAGEMENT_MAX_LENGTH} 字', 'order_management_email')
    return joined
