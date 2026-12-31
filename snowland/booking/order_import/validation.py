"""Validate spreadsheet rows against the import contract and the tenant's catalog."""

import datetime as dt
import re
from dataclasses import dataclass
from functools import cached_property
from unicodedata import normalize
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from Client.models import ClientMemberProfile
from Client.tenant_settings import manual_payment_posting_date_mode
from Coach.employment import is_employed_on, outside_employment_message
from Coach.models import Coach
from Coursekit.models import CourseCategory, CoursePricing, CourseTemplate
from Resorts.models import Campus, Resorts
from booking.capacity import Slot
from booking.models import ABILITY_LEVEL_CHOICES, EQUIPMENT_CHOICES, Booking, Payment, Reservation, ReservationGroup

from booking.order_dates import parse_original_ordered_at

from .parser import ORIGINAL_ORDERED, ACTUAL, EXPECTED, HEADERS, LEGACY_HEADERS, PHOTO_DAY, PHOTO_HEADERS, PHOTO_PEOPLE, PHOTO_TEMPLATE, blank

(
    FLAG, KEY, NAME, PHONE, EMAIL, CAMPUS, RESORT, TEMPLATE, DAY, START, END, PEOPLE, ABILITY, NAMES, LANGUAGE,
    COACH, FEE, PAID, METHOD, POSTED, NOTE, LESSON_NOTE, EQUIPMENT, BANK_LAST_FIVE, ORIGINAL, DISCOUNT,
    DISCOUNT_NOTE, RECEIVED, MARKETING, COACH_FEE, ADDON_FEE, CUSTOMER_COACH, ORIGINAL_ORDERED,
) = HEADERS
ORDER_FIELDS = (NAME, PHONE, EMAIL, CAMPUS, PAID, METHOD, POSTED, BANK_LAST_FIVE, RECEIVED, MARKETING, ORIGINAL_ORDERED)
REQUIRED_ORDER_FIELDS = (NAME, PHONE, EMAIL, CAMPUS, PAID, METHOD)
CONTACT_FIELDS = (NAME, PHONE, EMAIL, MARKETING)
MAX_INT = 2_147_483_647
IMPORT_CURRENCY = 'TWD'
IMPORT_EQUIPMENT_CHOICES = tuple((key, label) for key, label in EQUIPMENT_CHOICES if key != 'purchaseAssistanceTime')
PAID_CHOICES = (('paid', '已付款'),)
METHOD_ALIASES = dict.fromkeys(('轉帳', '匯款轉帳', '銀行轉帳', '轉賬', 'bank transfer'), 'TT')
PAID_ALIASES = dict.fromkeys(('已收清', '已付清', '已全額付款', '全額付清'), 'paid')
LANGUAGE_ALIASES = {
    '國語': 'zh', '華語': 'zh', '普通話': 'zh', '英語': 'en', 'english': 'en', '廣東話': 'yue', '廣東語': 'yue',
}
PAYMENT_TOKENS = {'cash', '現金', *METHOD_ALIASES} | {
    value.casefold() for pair in Payment.PAYMENT_METHOD_CHOICES for value in pair
}
ABILITY_RANK = {key: rank for rank, (key, _) in enumerate(ABILITY_LEVEL_CHOICES)}
ABILITY_ALIASES = {
    alias: key for rank, key in enumerate(ABILITY_RANK)
    for alias in (str(rank), f'等級{rank}', f'level {rank}', f'lv{rank}')
}
ADDON_MARKER = '隨單加購'
ADDON_HINTS = ('攝影', '寫真', '相簿', '加購')
ADDON_RECEIPT_HINT = (
    '同單攝影請將應收費用計入對應主課列的 Y 原價，並在新版範本 AE 填加購金額以拆帳。'
    '攝影已收的部分也要計入同一主課列的 Q 實收，首列 AB 須等於各主課 Q 加總。攝影備註列的金額留空。'
)
TAIPEI = ZoneInfo('Asia/Taipei')
NO_COACH_PREFERENCE = '不指定'
EMAIL_MASK, PHONE_MASK, ID_MASK = '［信箱已遮罩］', '［電話已遮罩］', '［證號已遮罩］'
# The photo template renames some general columns; issues report the photo names.
PHOTO_FIELD_NAMES = {TEMPLATE: PHOTO_TEMPLATE, DAY: PHOTO_DAY, PEOPLE: PHOTO_PEOPLE, FEE: ACTUAL, ORIGINAL: EXPECTED,
                     RECEIVED: ACTUAL}


def redact(value):
    value = re.sub(r'[\w.+-]+@[\w.-]+', EMAIL_MASK, value)
    return re.sub(r'(?<!\w)\+?\d(?:[ -]?\d){6,14}(?!\w)', PHONE_MASK, value)


def phone_digits(value):
    """Comparable phone digits: drop +886 / leading 0 so 0912…, 912… (Excel lost the 0) and +886912… match."""
    if type(value) in (int, float):
        value = str(int(value)) if value == value and abs(value) < 10**16 else ''
    digits = re.sub(r'[^0-9]', '', normalize('NFKC', str(value or '')))
    if digits.startswith('886') and len(digits) >= 11:
        digits = digits[3:]
    return digits.lstrip('0')


# Separators people type inside phone numbers: spaces, any dash, brackets (checked after NFKC).
PHONE_SEPARATOR = r'[\s\-‐‑‒–—−()]'
MOBILE_IN_KEY = re.compile(
    rf'(?<![0-9])(?:\+{PHONE_SEPARATOR}*)?(?:\(?886{PHONE_SEPARATOR}*(?:0{PHONE_SEPARATOR}*)?|\(?0{PHONE_SEPARATOR}*)'
    rf'9(?:{PHONE_SEPARATOR}*[0-9]){{8}}(?![0-9])'
)
ID_IN_KEY = re.compile(r'(?<![A-Z0-9])[A-Z][12ABCD89][0-9]{8}(?![0-9])', re.IGNORECASE)


def order_key_display(key, contact_phones=()):
    """Show an import order number as typed unless it looks like personal data.

    redact() masks any 7-15 digit run, which also hides ordinary order numbers such as 260704066,
    2627-001, 20261210-0814 and SL-20261210-000814, so staff cannot tell which order a row is.
    Order keys therefore use narrower rules, checked after NFKC (full-width digits, dashes and
    letters count as their ASCII forms). Still masked:
      * e-mail addresses anywhere in the key;
      * Taiwan mobile numbers anywhere in the key: 09 + 8 digits, or 886 / +886 with an optional 0
        before the 9, with spaces, any dash or brackets between digits ((0912) 345-678, 09123-45678,
        886 0912-345-678, ０９１２３４５６７８);
      * a whole key shaped like a phone once separators are removed: starting with +, a mobile number
        as above, or a landline 0[2-8] + 7-8 digits (02-2345-6789);
      * national ID / resident certificate numbers (A123456789, AB12345678, ab12345678);
      * a key whose digits equal the order's contact phone (catches 912345678 after Excel dropped the 0).
    Trade-offs: a 10-digit order number starting with 09 cannot be told apart from a mobile number
    and is masked; keys starting with an 8-digit date (20261210-0814) are not affected because the
    mobile must not follow another digit. A long digit key that is really a bank account or a foreign
    phone that is not the contact phone is shown. A key that is not masked is shown exactly as typed;
    a masked key is shown in its NFKC form. Messages and other fields keep using redact().
    """
    if not key:
        return key
    normalized = normalize('NFKC', key)
    value = re.sub(r'[\w.+-]+@[\w.-]+', EMAIL_MASK, normalized)
    value = MOBILE_IN_KEY.sub(PHONE_MASK, value)
    value = ID_IN_KEY.sub(ID_MASK, value)
    compact = re.sub(PHONE_SEPARATOR, '', value)
    digits = phone_digits(compact) if re.fullmatch(r'\+?[0-9]+', compact) else ''
    if (re.fullmatch(r'\+[0-9]{7,15}', compact) or re.fullmatch(r'0[2-8][0-9]{7,8}|\+?(?:09|8860?9)[0-9]{8}', compact)
            or (len(digits) >= 7 and digits in {phone_digits(phone) for phone in contact_phones})):
        return PHONE_MASK
    return key if value == normalized else value


def issue(row, key, level, code, message, *columns):
    return {
        'row_number': row, 'group_key': order_key_display(key), 'level': level, 'code': code,
        'message_zh': message, 'columns': list(columns),
    }


def field_label(field, *, photo=False):
    """Header name for messages, plus its template column letter when the position is fixed.

    Photo headers and the general template's first 21 headers (A-U) are checked to be in fixed
    positions. Optional general columns may be omitted from older files, so their letter is unknown.
    """
    if photo:
        field = PHOTO_FIELD_NAMES.get(field, field)
        headers = PHOTO_HEADERS
    else:
        headers = LEGACY_HEADERS
    if field not in headers:
        return f'「{field}」'
    return f'「{field}」（{chr(ord("A") + headers.index(field))} 欄）'


def text(value, limit):
    if not isinstance(value, str):
        raise ValueError('請以文字填寫')
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f'最多可填 {limit} 字')
    return value


def identifier(value, limit=150):
    if type(value) in (int, float):
        if not 0 <= value < 10**15 or (type(value) is float and not value.is_integer()):
            raise ValueError('請填有效整數編號。超過 15 位或含前導 0 時，請以文字填寫')
        return str(int(value))
    return text(value, limit)


def integer(value, minimum):
    if isinstance(value, str):
        token = normalize('NFKC', value.strip())
        if re.fullmatch(r'[0-9]{1,10}|[0-9]{1,3}(?:,[0-9]{3}){1,3}', token):
            value = int(token.replace(',', ''))
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise ValueError(f'請填 {minimum} 至 {MAX_INT} 的整數')
    return value


def phone(value):
    value = normalize('NFKC', text(value, 40))
    value = re.sub(r'\((\+?[0-9]+)\)', r'\1', value)
    value = re.sub(r'[\s\-‐‑‒–—−]', '', value)
    if not re.fullmatch(r'\+?[0-9]{7,15}', value):
        raise ValueError('請填 7 至 15 碼電話，可使用 + 國碼，請保留前導 0')
    return value


def email(value):
    value = text(value, 254).lower()
    try:
        validate_email(value)
    except ValidationError:
        raise ValueError('請填有效的電子郵件') from None
    return value


def day(value):
    if isinstance(value, dt.datetime) and value.time() == dt.time():
        return value.date()
    if type(value) is dt.date:
        return value
    if isinstance(value, str):
        token = normalize('NFKC', value.strip())
        token = re.sub(r'^([0-9]{4})\s*年\s*([0-9]{1,2})\s*月\s*([0-9]{1,2})\s*日$', r'\1-\2-\3', token)
        match = re.fullmatch(r'([0-9]{4})([-/.])([0-9]{1,2})\2([0-9]{1,2})', token)
        if match:
            try:
                return dt.date(int(match[1]), int(match[3]), int(match[4]))
            except ValueError:
                pass
    raise ValueError('請填有效日期，建議使用 YYYY-MM-DD')


def original_ordered_at(value):
    return parse_original_ordered_at(value)


def minute(value):
    if type(value) is dt.time and not (value.second or value.microsecond):
        return value
    if isinstance(value, str):
        token = normalize('NFKC', value.strip())
        match = re.fullmatch(r'([0-9]{1,2})\s*:\s*([0-9]{2})(?::00)?', token)
        if match:
            try:
                return dt.time(*map(int, match.groups()))
            except ValueError:
                pass
    raise ValueError('請填有效時間，格式為 HH:MM，以整分鐘填寫')


def choice_token(value):
    return ' '.join(normalize('NFKC', value).split()).casefold()


def choice(value, choices, aliases=None, *, label=None, listed=False):
    token = choice_token(text(value, 40))
    if aliases and token in aliases:
        return aliases[token]
    for key, name in choices:
        if token in (choice_token(key), choice_token(name)):
            return key
    if label and listed:
        raise ValueError(f'{label}請填選項中的值：{"、".join(name for _, name in choices)}')
    if label:
        raise ValueError(f'{label}請填有效的代碼或名稱，請對照範本「選項」分頁')
    raise ValueError('請填寫範本「選項」中的有效代碼或名稱')


def bank_last_five(value):
    if type(value) in (int, float):
        token = identifier(value).zfill(5)
    else:
        token = normalize('NFKC', text(value, 100))
    if not re.fullmatch(r'[0-9]{5}', token):
        raise ValueError('請只填匯款帳號的最後五位數字，勿填完整帳號')
    return token


def equipment(value, label=None):
    if isinstance(value, str) and choice_token(value) in ('purchaseassistancetime', '加購協助時間'):
        raise ValueError('加購協助時間請建單後由行政另排')
    return choice(value, IMPORT_EQUIPMENT_CHOICES, label=label)


def marketing_source(value):
    source = text(value, ReservationGroup._meta.get_field('marketing_source').max_length)
    if choice_token(source) in ('不知道', '未知', '不清楚', 'n/a', 'unknown', '?', '-'):
        raise ValueError('請填已知的來源')
    return source


def discount_amount(value):
    if isinstance(value, str):
        value = normalize('NFKC', value.strip()).replace('−', '-').removeprefix('-')
    elif type(value) in (int, float):
        value = abs(value)
    return integer(value, 0)


def base_course_fee(original, coach_fee, addon_fee):
    return original - (coach_fee or 0) - (addon_fee or 0)


def ability(value, people, label=None):
    choices = ABILITY_LEVEL_CHOICES
    token = normalize('NFKC', text(identifier(value), 120))
    if not re.search(r'[:,、;\n]', token):
        return {choice(token, choices, ABILITY_ALIASES, label=label): people}
    counts = {}
    for item in re.split(r'[,、;\n]', token):
        name, separator, count = item.partition(':')
        if not separator:
            raise ValueError('多個程度請填「等級 0:1、等級 1:1」格式')
        level = choice(name, choices, ABILITY_ALIASES, label=label)
        if level in counts:
            raise ValueError('學員程度不得重複')
        counts[level] = integer(count, 1)
    total = sum(counts.values())
    if people is not None and total != people:
        raise ValueError(f'學員人數填了 {people} 人，各程度合計為 {total} 人。請修正這兩欄，讓人數相同')
    return counts


def learner_names(value, people):
    names = tuple(text(name, 120) for name in text(value, 2000).split('、'))
    if not all(names) or (people is not None and len(names) != people):
        raise ValueError('請用「、」分隔每位學員姓名，姓名數量須等於本堂學員人數')
    return names


def same_group(first, second):
    """兩列（學員集合、教練 pk、組別標記）是否算同一組；無法證明不同組就算同組。

    1. 組別標記（堂次備註或備註任一欄）兩列都有且內容不同 → 不同組。只有一列有 → 不算依據。
    2. 兩列學員都有填：名單（不計順序，但人數一併比：同名 1 位與 2 位視為不同）不同 → 不同組，相同 → 同組（教練不同也一樣）。
    3. 任一列學員留空：兩列都指定教練且不同 → 不同組，否則同組。
    """
    (names_a, coach_a, mark_a), (names_b, coach_b, mark_b) = first, second
    if mark_a and mark_b and mark_a != mark_b:
        return False
    if names_a and names_b:
        return names_a == names_b
    return not (coach_a and coach_b and coach_a != coach_b)


def group_rows(rows):
    groups = {}
    issues = []
    for row in rows:
        try:
            if 1 in row.invalid_cells or blank(row.values[1]):
                raise ValueError
            key = identifier(row.values[1])
        except ValueError:
            issues.append(issue(row.number, '', 'error', 'invalid_order_number', '請填有效的匯入訂單編號（最多 150 字）', KEY))
            continue
        groups.setdefault(key, []).append(row)
    return groups, issues


@dataclass(frozen=True)
class Lesson:
    row_number: int
    resort: Resorts
    slot: Slot
    people: int
    abilities: dict
    learner_names: tuple
    language: str
    coach: Coach | None
    fee: int
    original: int
    discount: int
    discount_note: str
    equipment: str | None
    note: str | None
    coach_fee: int | None
    addon_fee: int | None
    designated: bool = False
    equipment_fee: int = 0

    @property
    def course_fee(self):
        return base_course_fee(self.original, self.coach_fee, self.addon_fee) - self.equipment_fee

    @property
    def highest_level(self):
        return max(self.abilities, key=ABILITY_RANK.__getitem__, default=None)


@dataclass(frozen=True)
class Addon:
    row_number: int
    label: str
    note: str
    resort_id: int | None


@dataclass(frozen=True)
class ImportOrder:
    key: str
    first_row: int
    fields: dict
    lessons: list
    user: User | None
    member_code: str
    addons: tuple
    expected_amount: int

    @property
    def amount(self):
        return sum(lesson.fee for lesson in self.lessons)

    @property
    def balance_amount(self):
        return self.expected_amount - self.amount

    @property
    def contact(self):
        return {'name': self.fields[NAME], 'phone': self.fields[PHONE], 'email': self.fields[EMAIL]}


# Wording receipts print after 不指定 that still only means "no coach requested" (compared after NFKC,
# collapsed spaces and casefold). Anything else may name a coach or a customer's condition.
NO_COACH_PREFERENCE_WORDS = frozenset({
    'no instructor preference', 'no coach preference', 'no preference', 'any', 'any coach', 'any instructor',
    'none', 'n/a', '任何教練', '任意教練', '任選', '隨意', '皆可', '都可以',
})
NO_COACH_PREFERENCE_PADDING = r'[\s\-–—/|｜:：,，()（）]+'


def no_coach_preference(token):
    """Whether a coach cell means 不指定 (no coach requested).

    The cell must start with 不指定, optionally followed directly by 教練. After trimming spaces and
    punctuation around the remainder, it must be empty or exactly one of NO_COACH_PREFERENCE_WORDS:
    不指定, 不指定教練, 不指定-, 不指定 No Instructor Preference, 不指定（任何教練）.
    Anything else (不指定 Amy, 不指定-Jack, 不指定 王教練, 不指定（不要王教練）, 不指定教練 A,
    不指定 希望女教練) may name a coach or a condition, so it goes through the normal coach lookup
    and errors when no coach matches.
    """
    token = ' '.join(normalize('NFKC', token).split())
    rest = token.removeprefix(NO_COACH_PREFERENCE)
    if rest == token:
        return False
    rest = rest.removeprefix('教練')
    rest = re.sub(rf'^{NO_COACH_PREFERENCE_PADDING}|{NO_COACH_PREFERENCE_PADDING}$', '', rest)
    return not rest or rest.casefold() in NO_COACH_PREFERENCE_WORDS


class AmbiguousCoachError(ValueError):
    pass


class CourseError(ValueError):
    def __init__(self, code, message, *columns):
        super().__init__(message)
        self.code = code
        self.columns = columns or (TEMPLATE,)


def course_label(template):
    return f'{template.course_type.category.name}／{template.course_type.name}／{template.name}'


def course_token(value):
    return re.sub(r'\s+', '', normalize('NFKC', value)).casefold()


def course_identifier(value):
    token = course_token(identifier(value, 302))
    if re.fullmatch(r'[0-9]+', token):
        return token.lstrip('0') or '0'
    return token


def candidate_hint(token, choices):
    candidates = [
        label for label, aliases in choices
        if len(token) >= 2 and any(token in alias for alias in aliases)
    ]
    if len(candidates) == 1:
        return f' 可核對這個選項並照填「{redact(candidates[0])}」。'
    return ''


def catalog_entry(value, entries, message):
    token = course_token(text(value, 100))
    matches = [entry for entry, aliases in entries if token in aliases]
    if len(matches) == 1:
        return matches[0]
    raise ValueError(message + candidate_hint(token, [
        (str(entry), aliases) for entry, aliases in entries
    ]))


def template_resort_ids(template):
    direct = {resort.pk for resort in template.resorts.all()}
    # Like staff booking links, accept active resort pricing only when there are no explicit bindings.
    return direct or {price.resort_id for price in template.pricing_options.all() if price.is_active}


def in_course_period(template, course_day):
    return (
        (not template.course_start_date or course_day >= template.course_start_date)
        and (not template.course_end_date or course_day <= template.course_end_date)
    )


def active_windows(template):
    return {(session.start_time, session.end_time) for session in template.sessions.all() if session.is_active}


def matching_windows(template, start, end):
    return [
        (left, right) for left, right in active_windows(template)
        if (start is None or start == left) and (end is None or end == right)
    ]


def addon_marked(*notes):
    return any(
        part.strip() == ADDON_MARKER
        for note in notes if note
        for part in re.split(r'[\n、;|,。]', normalize('NFKC', note))
    )


def session_error(templates):
    windows = sorted(set().union(*(active_windows(template) for template in templates)))
    if windows:
        allowed = '、'.join(f'{start:%H:%M}–{end:%H:%M}' for start, end in windows[:8])
        message = f'開始與結束時間不符。這個課程可填的時段有 {allowed}，也可在範本「選項」查詢。'
    else:
        message = '這個課程尚無啟用時段，請由行政確認課程設定。'
        if any(template.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO for template in templates):
            message += '若這筆是同單加購，請依範本「填寫說明」標記並重新預覽。'
    return CourseError('unknown_session', message, START, END)


class Validator:
    def __init__(self, tenant, *, photo=False, campus_ids=None):
        self.tenant = tenant
        self.photo = photo
        self.campus_ids = campus_ids
        self.today = timezone.localdate(timezone=TAIPEI)

    def label(self, field):
        return field_label(field, photo=self.photo)

    @cached_property
    def posting_mode(self):
        return manual_payment_posting_date_mode(self.tenant)

    @cached_property
    def campuses(self):
        campuses = Campus.objects.filter(client=self.tenant, is_active=True)
        if self.campus_ids is not None:
            campuses = campuses.filter(pk__in=self.campus_ids)
        return [
            (campus, {course_token(campus.code), course_token(campus.name)})
            for campus in campuses
        ]

    def campus(self, value):
        return catalog_entry(value, self.campuses, '找不到唯一的啟用校區，請核對「選項」的校區名稱或代碼。')

    @cached_property
    def resorts(self):
        return [
            (resort, {course_token(resort.name), course_token(resort.display_name or resort.name)},
             {campus.pk for campus in resort.campuses.all()})
            for resort in Resorts.objects.filter(client=self.tenant).prefetch_related('campuses')
        ]

    def resort(self, value, campus):
        return catalog_entry(value, [
            (resort, aliases) for resort, aliases, campuses in self.resorts if not campus or campus.pk in campuses
        ], '找不到此校區可使用的唯一雪場，請核對「選項」的雪場名稱。')

    @cached_property
    def templates(self):
        return list(CourseTemplate.objects.filter(course_type__category__client=self.tenant).select_related(
            'course_type__category',
        ).prefetch_related('resorts', 'pricing_options', 'sessions'))

    @cached_property
    def course_index(self):
        index = {}
        for template in self.templates:
            for token in {str(template.pk), course_token(template.name), course_token(course_label(template))}:
                index.setdefault(token, []).append(template)
        return index

    def template(self, token, resort, course_day, start, end):
        templates = self.course_index.get(token, ())
        if self.photo:
            templates = [template for template in templates
                         if template.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO]
            if not templates:
                raise CourseError('photo_template_required', '找不到本學校的攝影項目，請依範本「選項」填寫攝影名稱或 ID。')
        if not templates:
            if any(hint in token for hint in ADDON_HINTS):
                raise CourseError('unmatched_addon', '這一列像加購、攝影或寫真。若是同單加購，請依「填寫說明」標記並重新預覽。'
                                  '若是正式課程，請填「選項」中的課程或課程 ID，並補日期、人數及程度。')
            candidates = [
                (str(template.pk), {course_token(template.name), course_token(course_label(template))})
                for template in self.templates
                if resort and resort.pk in template_resort_ids(template) and template.is_active
                and not template.shared_class_enabled
            ]
            raise CourseError('course_not_found', '找不到這個課程名稱或代碼，請對照範本「選項」或填課程 ID。'
                              + candidate_hint(token, candidates))
        if resort is None:
            return None
        templates = [template for template in templates if resort.pk in template_resort_ids(template)]
        if not templates:
            raise CourseError('course_not_at_resort', '找到這個課程，但這個雪場未開設。請核對雪場與課程。', TEMPLATE, RESORT)
        templates = [template for template in templates if template.is_active]
        if not templates:
            raise CourseError('course_inactive', '這個雪場的課程尚未啟用，請由行政核對。')
        templates = [template for template in templates if not template.shared_class_enabled]
        if not templates:
            raise CourseError('shared_course', '此課程使用跨訂單湊班，請由行政個別處理')
        if len(templates) > 1 and course_day:
            templates = [template for template in templates if in_course_period(template, course_day)]
            if not templates:
                raise CourseError('course_date_range', '上課日期不在此課程開放期間，請核對日期或課程。', DAY)
        if len(templates) > 1 and (start or end) and (not start or not end or start < end):
            matching = [template for template in templates if matching_windows(template, start, end)]
            if not matching:
                raise session_error(templates)
            templates = matching
        if len(templates) > 1:
            raise CourseError('course_ambiguous', '找到多個符合的課程，請填完整課程名稱或「選項」內的課程 ID。')
        template = templates[0]
        if len(template.name) > Booking._meta.get_field('course_name').max_length or len(
            template.course_type.name
        ) > Booking._meta.get_field('course_type').max_length:
            raise CourseError('course_name_too_long', '課程名稱超過可匯入的長度，請由行政個別處理')
        return template

    def coach(self, value, *, allow_missing=False):
        token = identifier(value, 150)
        if no_coach_preference(token):
            return None
        matches = Coach.objects.filter(client=self.tenant)
        matches = matches.filter(pk=integer(token, 1)) if re.fullmatch(r'[0-9]+', token) else matches.filter(name=token)
        matches = list(matches[:2])
        if len(matches) == 1:
            return matches[0]
        message = '找不到此學校的唯一教練，請核對姓名或改填教練 ID。不指定教練可留空或填「不指定」。'
        if matches:
            raise AmbiguousCoachError(message)
        if allow_missing:
            return None
        raise ValueError(message)

    def pick_member(self, address):
        # Login identities are global. Prefer the tenant's school membership,
        # and provision local membership for an existing shared login if needed.
        candidates = list(User.objects.filter(email__iexact=address).order_by('pk')[:2])
        user = candidates[0] if candidates else None
        if len(candidates) > 1 or (user is not None and not user.is_active):
            raise ValueError('此信箱對應多個帳號或帳號已停用，請先由行政核對會員')
        if user and ClientMemberProfile.objects.filter(client=self.tenant, user=user).exists():
            return user, 'existing_member'
        return user, 'new_membership' if user else 'new_account'

    def validate(self, key, rows):
        issues = []
        order_fields = {}
        lessons = []
        fees = {}
        lesson_amounts = []
        explicit_payables = []
        payables = []
        price_gaps = []
        addons = []
        first = rows[0].number
        seen_lessons = {}
        order_normalizers = {
            NAME: lambda v: text(v, 100), PHONE: phone, EMAIL: email, CAMPUS: self.campus,
            PAID: lambda v: choice(v, PAID_CHOICES, PAID_ALIASES, label=self.label(PAID), listed=True),
            METHOD: lambda v: choice(v, Payment.PAYMENT_METHOD_CHOICES, METHOD_ALIASES, label=self.label(METHOD), listed=True),
            POSTED: day, BANK_LAST_FIVE: bank_last_five, RECEIVED: lambda v: integer(v, 0),
            MARKETING: marketing_source, ORIGINAL_ORDERED: original_ordered_at,
        }
        order_aliases = {
            PAID: (PAID_ALIASES, dict(PAID_CHOICES)), METHOD: (METHOD_ALIASES, dict(Payment.PAYMENT_METHOD_CHOICES)),
        }
        for index, row in enumerate(rows):
            values = dict.fromkeys(HEADERS)
            values.update(zip(HEADERS, row.values))
            row_issue = lambda level, code, message, *columns: issue(row.number, key, level, code, message, *columns)
            invalid = {HEADERS[i] for i in row.invalid_cells}
            for field in HEADERS:
                if field in invalid:
                    issues.append(row_issue('error', 'invalid_cell', '請貼上純值並改為一般格式。欄位不可含公式、Excel 錯誤、百分比、控制字元或過長文字。', field))

            if not blank(values[FLAG]) and FLAG not in invalid:
                issues.append(row_issue('error', 'invalid_flag', '正式資料請將「是否範例」留空', FLAG))

            def read(field, normalizer, *, required=False, default=None, warning=None, columns=None):
                if field in invalid:
                    return default
                if blank(values[field]):
                    if required:
                        issues.append(row_issue('error', 'required', f'{self.label(field)}必填', field))
                    return default
                try:
                    return normalizer(values[field])
                except ValueError as exc:
                    if warning:
                        code, message = warning
                        issues.append(row_issue('warning', code, message or f'{exc}。此欄留空待後台補。', field))
                    else:
                        issues.append(row_issue('error', 'invalid_value', str(exc), *(columns or (field,))))
                    return default

            contact_differences = []
            campus_differs = False
            for field in ORDER_FIELDS:
                if index and blank(values[field]):
                    continue
                if index and field in CONTACT_FIELDS:
                    if field not in invalid:
                        try:
                            same = order_normalizers[field](values[field]) == order_fields[field]
                        except ValueError:
                            same = False
                        if not same:
                            contact_differences.append(field)
                    continue
                # 入帳日「必填」只限後台手動改已付款；匯入只提醒匯款單。
                required = not index and field in REQUIRED_ORDER_FIELDS
                normalizer = order_normalizers[field]
                if field == MARKETING and not blank(values[field]):
                    value = read(field, normalizer, default='', warning=(
                        'marketing_pending', '行銷統計不明確或超過欄位長度，已留空。請建單後到訂單後台補填。',
                    ))
                else:
                    value = read(field, normalizer, required=required)
                if field == EMAIL and value and value.endswith('.con'):
                    issues.append(row_issue('warning', 'email_domain_con', '信箱網域以 .con 結尾，請確認。系統會用原信箱登入與綁定。', EMAIL))
                if value and field in order_aliases and isinstance(values[field], str):
                    aliases, labels = order_aliases[field]
                    if choice_token(values[field]) in aliases:
                        issues.append(row_issue('warning', 'choice_normalized', f'已整理為「{labels[value]}」，請核對。', field))
                if (field == POSTED and not index and field not in invalid and blank(values[field])
                        and self.posting_mode == 'required' and order_fields[METHOD] == 'TT'):
                    issues.append(row_issue('warning', 'posting_date_pending', '入帳日未填，之後請補', POSTED))
                if field == ORIGINAL_ORDERED and value is not None and value > timezone.now():
                    issues.append(row_issue('error', 'future_original_ordered_at', '原始訂購日期不可晚於今天', ORIGINAL_ORDERED))
                if field == POSTED and value is not None:
                    if self.posting_mode == 'disabled':
                        issues.append(row_issue('error', 'posting_date_disabled', '此學校已停用手動入帳日，請將此欄留空', POSTED))
                    elif value > self.today:
                        issues.append(row_issue('error', 'future_posting_date', '入帳日不得晚於台北時間今天', POSTED))
                if not index:
                    order_fields[field] = value
                elif field == CAMPUS:
                    campus_differs = value is not None and value != order_fields[CAMPUS]
                    if value is None and field not in invalid:
                        issues.append(row_issue('error', 'order_campus_conflict',
                                                f'無法確認本列與首列（第 {first} 列）屬於同一校區。請核對校區或拆單後重傳。', CAMPUS))
                elif value is not None and value != order_fields[field]:
                    issues.append(row_issue(
                        'error', 'order_field_conflict',
                        f'同一張訂單的{field}要一致。第 {row.number} 列和首列（第 {first} 列）不同，後續列可留空。', field,
                    ))
            if contact_differences and all(order_fields[field] is not None for field in (NAME, PHONE, EMAIL)):
                issues.append(row_issue(
                    'warning', 'use_first_contact',
                    f'本列的{"、".join(contact_differences)}與首列（第 {first} 列）不同或無法辨識，已沿用首列。若應分開記錄，請拆單後重傳。',
                    *contact_differences,
                ))
            if not index and order_fields[BANK_LAST_FIVE] and order_fields[METHOD] not in (None, 'TT'):
                issues.append(row_issue('error', 'bank_last_five_method', '後五碼只用於匯款訂單。請核對付款方式或將後五碼留空。', BANK_LAST_FIVE, METHOD))

            note = read(NOTE, lambda v: text(v, 1000))
            lesson_note = read(LESSON_NOTE, lambda v: text(v, 1000))
            if not index:
                order_fields[NOTE] = note

            token = read(TEMPLATE, course_identifier, required=True)
            templates = self.course_index.get(token, ())
            addon = not self.photo and token and addon_marked(note, lesson_note) and (
                all(t.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO for t in templates)
                if templates else any(hint in token for hint in ADDON_HINTS)
            )
            resort = read(RESORT, lambda v: self.resort(v, order_fields[CAMPUS]), required=not addon)
            if addon:
                scheduling = [field for field in (DAY, START, END, PEOPLE, ABILITY, NAMES, LANGUAGE, COACH, CUSTOMER_COACH, EQUIPMENT)
                              if not blank(values[field])]
                money_fields = [field for field in (FEE, ORIGINAL, DISCOUNT)
                                if not blank(values[field]) and read(field, discount_amount) != 0]
                money_fields.extend(field for field in (COACH_FEE, ADDON_FEE) if not blank(values[field]))
                if not blank(values[DISCOUNT_NOTE]):
                    money_fields.append(DISCOUNT_NOTE)
                if scheduling or money_fields:
                    issues.append(row_issue('error', 'addon_has_details',
                                            '隨單加購列只填項目與備註，排課及金額欄留空。'
                                            + (ADDON_RECEIPT_HINT if money_fields else '')
                                            + '若需獨立預約與收款，請使用雪地攝影範本。',
                                            *scheduling, *money_fields))
                elif campus_differs:
                    issues.append(row_issue('error', 'order_campus_conflict',
                                            f'加購列與首列（第 {first} 列）校區不同，請核對歸屬後重傳。', CAMPUS))
                else:
                    addons.append(Addon(row.number, str(values[TEMPLATE]).strip(), lesson_note or note, resort.pk if resort else None))
                continue

            if index and note and note != order_fields[NOTE] and not lesson_note:
                lesson_note = note
                issues.append(row_issue('warning', 'legacy_lesson_note', '這列的備註已當作堂次備註，整單備註沿用首列。', NOTE, LESSON_NOTE))

            course_day = read(DAY, day)
            start = read(START, minute)
            end = read(END, minute)
            for field, value, canonical in ((DAY, course_day, '%Y-%m-%d'), (START, start, '%H:%M'), (END, end, '%H:%M')):
                if value is not None and isinstance(values[field], str) and values[field].strip() != value.strftime(canonical):
                    issues.append(row_issue('warning', 'time_format_normalized', f'已整理為 {value.strftime(canonical)}，請核對。', field))
            people = read(PEOPLE, lambda v: integer(v, 1))
            abilities = {} if self.photo else read(ABILITY, lambda v: ability(v, people, self.label(ABILITY)), columns=(ABILITY, PEOPLE))
            names = read(NAMES, lambda v: learner_names(v, people), default=())
            language = read(LANGUAGE, lambda v: choice(v, Reservation.SINGLE_LANGUAGE_CHOICES, LANGUAGE_ALIASES,
                                                       label=self.label(LANGUAGE), listed=True), default='zh')
            if LANGUAGE not in invalid and isinstance(values[LANGUAGE], str) and choice_token(values[LANGUAGE]) in LANGUAGE_ALIASES:
                issues.append(row_issue('warning', 'choice_normalized',
                                        f'已整理為「{dict(Reservation.SINGLE_LANGUAGE_CHOICES)[language]}」，請核對。', LANGUAGE))
            specified_coach = read(CUSTOMER_COACH, self.coach)
            coach = specified_coach
            if not specified_coach and COACH not in invalid and not blank(values[COACH]):
                value = values[COACH]
                payment_token = isinstance(value, str) and choice_token(value) in PAYMENT_TOKENS
                try:
                    coach = self.coach(value, allow_missing=payment_token)
                except AmbiguousCoachError:
                    issues.append(row_issue('error', 'coach_ambiguous', '本學校有多位同名教練，請改填教練 ID。', COACH))
                except ValueError as exc:
                    issues.append(row_issue('error', 'invalid_value', str(exc), COACH))
                else:
                    if coach is None and payment_token:
                        issues.append(row_issue('warning', 'coach_pending',
                                                '教練欄填了付款方式，已視為不指定。符合條件的課程會在匯入時自動排課。', COACH))
            if coach and course_day and not is_employed_on(coach, course_day):
                issues.append(row_issue('error', 'outside_employment', outside_employment_message(coach, [course_day]),
                                        CUSTOMER_COACH if specified_coach else COACH, DAY))
            fee = read(FEE, lambda v: integer(v, 0), required=True)
            fees[row.number] = fee
            split_entered = any(not blank(values[field]) or field in invalid for field in (COACH_FEE, ADDON_FEE))
            original_required = self.photo or split_entered
            original = read(ORIGINAL, lambda v: integer(v, 0), required=original_required)
            coach_fee = read(COACH_FEE, lambda v: integer(v, 0))
            addon_fee = read(ADDON_FEE, lambda v: integer(v, 0))
            breakdown_valid = all(field not in invalid and (blank(values[field]) or parsed is not None)
                                  for field, parsed in ((COACH_FEE, coach_fee), (ADDON_FEE, addon_fee)))
            discount = 0 if blank(values[DISCOUNT]) and DISCOUNT not in invalid else read(DISCOUNT, discount_amount)
            discount_note = read(DISCOUNT_NOTE, lambda v: text(v, 255), default='')
            equipment_option = read(EQUIPMENT, lambda v: equipment(v, self.label(EQUIPMENT)), warning=('equipment_pending', None))
            if not self.photo and isinstance(values[EQUIPMENT], str) and choice_token(values[EQUIPMENT]) in (
                'purchaseassistancetime', '加購協助時間',
            ):
                equipment_option = 'purchaseAssistanceTime'
            payable = None
            if discount is not None:
                if not original_required and original is None and blank(values[ORIGINAL]) and ORIGINAL not in invalid and fee is not None:
                    original = fee + discount
                    if original > MAX_INT:
                        issues.append(row_issue('error', 'lesson_price_conflict', '推算原價超過整數上限，請核對本堂已付金額與折扣。', ORIGINAL, DISCOUNT, FEE))
                if original is not None:
                    if discount > original:
                        issues.append(row_issue('error', 'lesson_price_conflict', '本堂折扣不得超過原價，請核對這兩欄。', ORIGINAL, DISCOUNT))
                    elif original <= MAX_INT:
                        payable = original - discount
                        if fee is not None and payable != fee:
                            price_gaps.append((row.number, payable, fee))
            payables.append(payable)
            course_fee = None
            if original is not None and original <= MAX_INT and breakdown_valid:
                course_fee = base_course_fee(original, coach_fee, addon_fee)
                if course_fee < 0:
                    issues.append(row_issue('error', 'fee_split_exceeds_original', '指定費與加購合計不得超過原價。',
                                            COACH_FEE, ADDON_FEE, ORIGINAL))
                    course_fee = None
            lesson_amounts.append({
                'row_number': row.number, 'amount': fee, 'expected_amount': payable,
                'balance_amount': payable - fee if payable is not None and fee is not None else None,
                'course_fee': course_fee, 'coach_fee': coach_fee, 'addon_fee': addon_fee,
            })
            if not blank(values[ORIGINAL]):
                explicit_payables.append(payable)

            template = None
            unmatched_addon = False
            if token:
                try:
                    template = self.template(token, resort, course_day, start, end)
                except CourseError as exc:
                    unmatched_addon = exc.code == 'unmatched_addon'
                    issues.append(row_issue('error', exc.code, str(exc), *exc.columns))
            if campus_differs:
                if template and resort and order_fields[CAMPUS]:
                    issues.append(row_issue('warning', 'use_first_campus',
                                            f'本列校區與首列（第 {first} 列）不同。雪場與課程適用首列校區，已沿用首列。若應分開排課，請拆單後重傳。', CAMPUS))
                else:
                    issues.append(row_issue('error', 'order_campus_conflict',
                                            f'本列校區與首列（第 {first} 列）不同，雪場或課程無法依首列校區建單。請核對校區或拆單後重傳。',
                                            CAMPUS, RESORT, TEMPLATE))
            for field in (START, END):
                if field in invalid or not blank(values[field]):
                    continue
                windows = matching_windows(template, start, end) if template and (start or end) else []
                if len(windows) == 1:
                    start, end = windows[0]
                    time = start if field == START else end
                    issues.append(row_issue('warning', 'session_time_completed',
                                            f'依唯一啟用時段補上 {time:%H:%M}，請核對開始與結束時間。', field))
                else:
                    issues.append(row_issue('error', 'required', f'{self.label(field)}必填，請對照範本「選項」的啟用時段。', field))
            required_lesson_fields = (DAY, PEOPLE) if self.photo else (DAY, PEOPLE, ABILITY)
            missing = [field for field in required_lesson_fields if field not in invalid and blank(values[field])]
            if missing and not unmatched_addon:
                if not self.photo and template and template.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO:
                    issues.append(row_issue('error', 'photo_fields_required', f'這堂攝影課還需填寫{"、".join(missing)}。', *missing))
                else:
                    for field in missing:
                        label = {DAY: '拍攝日期', PEOPLE: '拍攝人數'}.get(field, field) if self.photo else field
                        issues.append(row_issue('error', 'required', f'請填寫本堂的{label}。', field))

            if template:
                issues.extend(self.validate_lesson(template, resort, course_day, start, end, people, abilities, row_issue))
                if not self.photo and not missing and template.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO:
                    issues.append(row_issue('error', 'standalone_photo',
                                            '獨立攝影請切換至「雪地攝影」，並使用專用範本。'
                                            f'若是跟滑雪課同一張單的加購，請在這列「堂次備註」整格只寫「{ADDON_MARKER}」，'
                                            '並把日期、時間、人數、程度、金額留空。', TEMPLATE))
            elif start is not None and end is not None and start >= end:
                issues.append(row_issue('error', 'invalid_time_range', '結束時間須晚於開始時間', START, END))

            if not any(value is None for value in (resort, template, course_day, start, end, people, abilities, fee)):
                slot = Slot(template, course_day, start, end)
                # 同組判準（對齊 PR #246 代客連結：同課程模板＋日期＋時段算同堂）：
                # 同雪場同堂次的兩列，只有「能證明是不同組」才放行——兩列都標了不同組別（堂次備註或備註任一欄）、
                # 兩列學員都填且名單不同（不論順序），或任一列學員留空但兩列都指定了不同教練。其餘一律視為同組重複。
                mine = (tuple(sorted(names)), coach.pk if coach else None, lesson_note or note)
                earlier_rows = seen_lessons.setdefault((resort.pk, slot), [])
                duplicate_of = next((number for number, other in earlier_rows if same_group(mine, other)), None)
                earlier_rows.append((row.number, mine))
                if duplicate_of is not None:
                    issues.append(row_issue(
                        'error', 'duplicate_lesson',
                        f'第 {duplicate_of} 列與第 {row.number} 列重複：同一張訂單、同一組學員在 {course_day:%Y-%m-%d}（週{"一二三四五六日"[course_day.weekday()]}）'
                        f'{start:%H:%M}–{end:%H:%M} 有相同的「{course_label(template)}」。'
                        '系統不會自動刪除或合併。若是重複列，請刪除其中一列後重傳；'
                        '若是不同組，請在兩列的「堂次備註」填不同組別，或改填各組自己的學員姓名。',
                        RESORT, TEMPLATE, DAY, START, END, COACH, LESSON_NOTE,
                    ))
                lessons.append(Lesson(
                    row.number, resort, slot, people, abilities, names, language, coach, fee, original, discount,
                    discount_note, equipment_option, lesson_note, coach_fee, addon_fee, designated=bool(specified_coach),
                ))

        amount = None if not fees or None in fees.values() else sum(fees.values())
        expected_amount = None if not payables or None in payables else sum(payables)
        reported = order_fields[RECEIVED]
        for addon in addons:
            addon_issue = lambda level, code, message, *columns: issue(addon.row_number, key, level, code, message, *columns)
            if not lessons or (addon.resort_id and not any(lesson.resort.pk == addon.resort_id for lesson in lessons)):
                issues.append(addon_issue('error', 'addon_no_main', '找不到可對應的同單主課。請核對單號與雪場後重傳。', KEY, RESORT, TEMPLATE))
            elif reported is None or amount is None or reported != amount:
                issues.append(addon_issue('error', 'addon_total_unverified',
                                          f'請核對首列 AB（第 {first} 列）與各主課 Q 加總。' + ADDON_RECEIPT_HINT,
                                          RECEIVED, FEE, ORIGINAL))
            elif not any(item['level'] == 'error' for item in issues):
                issues.append(addon_issue('warning', 'addon_pending',
                                          '加購項目會保留在堂次與訂單備註，金額採主課列的「加購金額（台幣）」。',
                                          TEMPLATE, LESSON_NOTE))

        totals = {
            'amount': amount, 'reported_amount': reported,
            'amount_difference': amount - reported if amount is not None and reported is not None else None,
            'lesson_amounts': lesson_amounts,
            'expected_amount': expected_amount,
            'balance_amount': expected_amount - amount if expected_amount is not None and amount is not None else None,
        }
        ab_cell = f'首列 AB（第 {first} 列）'
        q_cells = '、'.join(f'第 {number} 列 Q 欄' for number in fees)
        if len(fees) > 1 and reported is None:
            issues.append(issue(first, key, 'error', 'multi_lesson_receipt_required',
                                f'{ab_cell}必須填整單實收，以核對各堂 Q 欄加總。', RECEIVED))
        if amount is not None:
            if not 0 < amount <= MAX_INT:
                issues.append(issue(first, key, 'error', 'invalid_total', '整單實收須大於 0 且在可記錄的整數範圍內', FEE))
            if reported is not None and reported != amount:
                addon_hint = (
                    ADDON_RECEIPT_HINT
                    if not addons and (any(lesson['addon_fee'] for lesson in lesson_amounts)
                                       or reported > amount and expected_amount == reported)
                    else ''
                )
                issues.append(issue(
                    first, key, 'error', 'received_total_mismatch',
                    f'{q_cells}加總為 {amount:,} 元，與{ab_cell}的 {reported:,} 元不同。請核對這些儲存格，按實際收款分攤到各堂。'
                    + (f'若差額來自同單攝影，{addon_hint}' if addon_hint else ''), RECEIVED, FEE,
                ))
            if len(fees) > 1 and amount > 0 and len(set(fees.values())) == 1:
                lesson_fee = next(iter(fees.values()))
                unverified = len(explicit_payables) != len(fees) or None in explicit_payables
                matches_order_due = not unverified and sum(explicit_payables) == lesson_fee
                if reported in (None, lesson_fee) or (reported == amount and (unverified or matches_order_due)):
                    issues.append(issue(
                        first, key, 'error', 'repeated_lesson_amount',
                        f'{q_cells}都填了 {lesson_fee:,} 元。系統會加總每堂 Q，若每堂都填整單實收，合計會變成 {len(fees)} 倍。'
                        f'請在 Q 分填每堂實收，在{ab_cell}填整單實收。若各堂確實同價，請逐堂填 Y 原價與適用的 Z 折扣供核對。', FEE, RECEIVED,
                    ))
        if price_gaps:
            for number, payable, fee in price_gaps:
                direction = '少收' if payable > fee else '多收'
                issues.append(issue(
                    number, key, 'warning', 'lesson_price_gap',
                    f'第 {number} 列 Y−Z 應收 {payable:,} 元，Q 實收 {fee:,} 元，{direction} {abs(payable - fee):,} 元。'
                    '整單有差額時，匯入會建立待後台結清的紀錄。', ORIGINAL, DISCOUNT, FEE,
                ))
            if reported is None:
                issues.append(issue(first, key, 'error', 'price_gap_receipt_required',
                                    f'本單有堂次差額，請在{ab_cell}填整單實收，須等於{q_cells}加總。', RECEIVED, FEE))
            if expected_amount is not None and not 0 <= expected_amount <= MAX_INT:
                issues.append(issue(first, key, 'error', 'invalid_expected_total',
                                    '整單應收超過可記錄的整數範圍，請核對各堂原價與折扣。', ORIGINAL, DISCOUNT))
            if expected_amount is not None and amount is not None:
                balance = expected_amount - amount
                totals['price_gap'] = {'expected_amount': expected_amount, 'balance_amount': balance}
                if reported == amount and not any(item['level'] == 'error' for item in issues):
                    direction = f'待補款 {balance:,} 元' if balance > 0 else f'待退款 {-balance:,} 元'
                    message = f'{direction}，匯入後請到後台結清。' if balance else '各堂差額互抵，整單差額 0 元，匯入後無待收退差額。'
                    issues.append(issue(
                        first, key, 'warning', 'order_price_gap',
                        f'整單應收 {expected_amount:,} 元，實收 {amount:,} 元。{message}', ORIGINAL, DISCOUNT, FEE, RECEIVED,
                    ))
        if any(item['level'] == 'error' for item in issues):
            return None, issues, totals
        try:
            user, member_code = self.pick_member(order_fields[EMAIL])
        except ValueError as exc:
            issues.append(issue(first, key, 'error', 'member_conflict', str(exc), EMAIL))
            return None, issues, totals
        return ImportOrder(key, first, order_fields, lessons, user, member_code, tuple(addons), expected_amount), issues, totals

    def validate_lesson(self, template, resort, course_day, start, end, people, abilities, row_issue):
        if course_day and not in_course_period(template, course_day):
            yield row_issue('error', 'course_date_range', '上課日期不在此課程開放期間，請核對日期或課程。', DAY)
        if (
            (template.booking_open_date and self.today < template.booking_open_date)
            or (template.booking_close_date and self.today > template.booking_close_date)
        ):
            yield row_issue('warning', 'booking_window', '目前不在這個課程開放報名的期間。若是補登已付款的訂單，可以繼續匯入。', TEMPLATE, DAY)
        if start is not None and end is not None:
            if start >= end:
                yield row_issue('error', 'invalid_time_range', '結束時間須晚於開始時間', START, END)
            elif (start, end) not in active_windows(template):
                error = session_error([template])
                yield row_issue('error', error.code, str(error), *error.columns)
        if people is not None:
            price = CoursePricing.objects.filter(templates=template, resort=resort, is_active=True).first()
            maximum = price.max_capacity if price else template.max_capacity or 6
            if not template.minimum_group_size <= people <= maximum:
                yield row_issue('error', 'people_limit', f'此堂人數須介於 {template.minimum_group_size} 至 {maximum} 人', PEOPLE)
        minimum = ABILITY_RANK.get(template.minimum_student_level, 0)
        if abilities and any(ABILITY_RANK[level] < minimum for level in abilities):
            yield row_issue('error', 'ability_limit', '有學員程度低於此模板的最低等級', ABILITY)
