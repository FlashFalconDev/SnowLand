"""Validate standalone photo orders and attach photo notes to paid ski orders."""

import hashlib
import re
from dataclasses import dataclass

from Coursekit.models import CourseCategory
from booking.models import Booking, Payment, ReservationGroup
from booking.operations import record_order_revision

from .parser import (
    ADDON_ID, ATTACH, HEADERS, MAIN_BOOKING, MAIN_NUMBER, NUMBER_TYPE, PHOTO_DAY, PHOTO_HEADERS, PHOTO_MODE, PHOTO_TEMPLATE,
    SOURCE_NUMBER, STANDALONE, SYSTEM_NUMBER, InputRow, blank,
)
from .validation import (
    CAMPUS, END, FLAG, KEY, NOTE, PHOTO_FIELD_NAMES, RESORT, START, course_identifier, day, identifier, integer, issue,
    minute, order_key_display, text,
)

PHOTO_NOTES = 'import_photo_addons'
ATTACH_ONLY = (NUMBER_TYPE, MAIN_NUMBER, MAIN_BOOKING, ADDON_ID)
STANDALONE_COLUMNS = PHOTO_HEADERS[PHOTO_HEADERS.index(KEY):PHOTO_HEADERS.index(NOTE)]
# 掛回 may name the main lesson by its date and start time; the end time is accepted but not used.
ATTACH_SELECTORS = (PHOTO_DAY, START, END)
ATTACH_FORBIDDEN = tuple(column for column in STANDALONE_COLUMNS if column not in ATTACH_SELECTORS)
MAX_LISTED_LESSONS = 8
PHOTO_FIELDS = PHOTO_FIELD_NAMES


@dataclass(frozen=True)
class PhotoAttachment:
    group: ReservationGroup
    payment: Payment
    booking: Booking
    item: str
    note: str
    identity: str
    addon_id: str
    row_number: int

    @property
    def main_addon_fee(self):
        return (self.booking.fee_snapshot or {}).get('addon')

    @property
    def target(self):
        booking = self.booking
        return [self.group.pk, self.payment.pk, booking.pk, booking.reservation_id,
                booking.date.isoformat(), booking.start_time.isoformat(), booking.end_time.isoformat(), self.main_addon_fee]

    @property
    def fingerprint(self):
        return hashlib.sha256(repr((self.booking.pk, course_identifier(self.item), self.note)).encode()).hexdigest()

    def details(self):
        booking = self.booking
        return {'photo_mode': 'attach', 'order_id': self.group.pk, 'order_number': self.group.order_number,
                'booking_id': booking.pk, 'main_addon_fee': self.main_addon_fee,
                'booking_date': booking.date.isoformat(), 'booking_start_time': f'{booking.start_time:%H:%M}',
                'booking_end_time': f'{booking.end_time:%H:%M}', 'booking_resort': resort_name(booking)}


def photo_mode(row):
    value = row.values[PHOTO_HEADERS.index(PHOTO_MODE)]
    return value.strip() if isinstance(value, str) else None


def group_photo_rows(rows):
    groups = {}
    issues = []
    for row in rows:
        mode = photo_mode(row)
        if mode not in (ATTACH, STANDALONE) or PHOTO_HEADERS.index(PHOTO_MODE) in row.invalid_cells:
            issues.append(issue(row.number, '', 'error', 'invalid_photo_mode',
                                '請在「攝影模式」明確填寫「掛回」或「獨立」。', PHOTO_MODE))
            continue
        column = MAIN_NUMBER if mode == ATTACH else KEY
        try:
            index = PHOTO_HEADERS.index(column)
            if index in row.invalid_cells or blank(row.values[index]):
                raise ValueError
            key = identifier(row.values[index])
        except ValueError:
            issues.append(issue(row.number, '', 'error', 'invalid_order_number', f'請填有效的{column}（最多 150 字）。', column))
            continue
        group_key = (key, row.number if mode == ATTACH else None)
        groups.setdefault(group_key, []).append(row)
    return groups, issues


def standalone_order(validator, key, rows):
    row = rows[0]
    if len(rows) != 1:
        return None, [issue(current.number, key, 'error', 'duplicate_photo_order_number',
                            '獨立攝影每列建立一張訂單，請為每列填寫不同的匯入訂單編號。', KEY)
                      for current in rows], {'lesson_amounts': []}
    values = dict(zip(PHOTO_HEADERS, row.values))
    unexpected = [column for column in ATTACH_ONLY if not blank(values[column])]
    if unexpected:
        return None, [issue(row.number, key, 'error', 'standalone_has_main_order',
                            '獨立攝影請將主課單號、單號類型、主堂 ID 與加購識別留空。', *unexpected)], {'lesson_amounts': []}
    mapped = {field: values[PHOTO_FIELDS.get(field, field)] for field in HEADERS if PHOTO_FIELDS.get(field, field) in values}
    invalid = {PHOTO_HEADERS[index] for index in row.invalid_cells}
    canonical = InputRow(row.number, tuple(mapped.get(field) for field in HEADERS),
                         tuple(index for index, field in enumerate(HEADERS) if PHOTO_FIELDS.get(field, field) in invalid))
    order, issues, totals = validator.validate(key, [canonical])
    for item in issues:
        item['columns'] = list(dict.fromkeys(PHOTO_FIELDS.get(column, column) for column in item['columns']))
    return order, issues, totals


def photo_identity(validator, item):
    token = course_identifier(item)
    photo = [template for template in validator.course_index.get(token, ())
             if template.course_type.category.service_type == CourseCategory.SERVICE_TYPE_PHOTO]
    return str(photo[0].pk) if len(photo) == 1 else token


def target_order(validator, campus, number_type, number, *, lock):
    groups = ReservationGroup.objects.live().filter(client=validator.tenant, campus=campus)
    if number_type == SYSTEM_NUMBER:
        group_ids = [pk for pk, stored in groups.filter(order_number=number).values_list('pk', 'order_number')
                     if stored == number]
    else:
        candidates = Payment.objects.live().filter(
            reservation_group__in=groups, status='paid', DataJSON__source_order_number=number,
        ).values_list('reservation_group_id', 'DataJSON')
        group_ids = {pk for pk, data in candidates if data.get('source_order_number') == number}
    if not group_ids:
        if number_type == SYSTEM_NUMBER:
            raise ValueError('在這一列的校區找不到符合的系統訂單編號。請從主課訂單詳情複製系統訂單編號，'
                             '勿填列表上的 YYYYMMDD-NNNN，並核對校區。')
        raise ValueError('在這一列的校區找不到使用此原匯入訂單編號的已付款主課。請核對原始匯入檔及校區。')
    if len(group_ids) > 1:
        raise ValueError(f'在這一列的校區找到多筆符合此{number_type}的主課訂單。請核對單號或改填其他可唯一識別的單號。')

    if lock:
        groups = groups.select_for_update()
    group = groups.filter(pk=next(iter(group_ids))).first()
    if group is None or (number_type == SYSTEM_NUMBER and group.order_number != number):
        raise ValueError('主課訂單已變更或封存，請重新預覽。')
    payments = group.payments.live().order_by('-created_at', '-pk')
    if lock:
        payments = payments.select_for_update()
    latest = payments.first()
    if not latest or latest.status != 'paid':
        raise ValueError('主課訂單的最新有效付款須為已付款。請先核對主課付款狀態。')
    original = [
        payment for payment in payments.filter(status='paid', DataJSON__has_key='source_order_number')
        if number_type == SYSTEM_NUMBER or payment.DataJSON.get('source_order_number') == number
    ]
    if len(original) > 1 or (number_type == SOURCE_NUMBER and not original):
        raise ValueError('無法唯一核對主課的原匯入付款。請先核對主課付款紀錄。')
    return group, original[0] if original else latest


def attach_details_message(row_number, columns):
    # Only the wording names the filled cells; which cells are rejected is unchanged.
    return (f'「{ATTACH}」只是在已付費的主課上補記攝影，不需要填{"、".join(columns)}（第 {row_number} 列）。'
            f'請把這些欄位清空；如果這張單要另外排攝影並另外收款，請把「{PHOTO_MODE}」改成「{STANDALONE}」。'
            f'要指定是哪一天那堂主課，可以填「{PHOTO_DAY}」（和「{START}」）或「{MAIN_BOOKING}」，也可以填「雪場」。')


def resort_name(booking):
    resort = booking.reservation.resort
    return (resort.display_name or resort.name) if resort else ''


def lesson_label(booking):
    resort = resort_name(booking)
    return (f'{booking.date:%Y-%m-%d} {booking.start_time:%H:%M}–{booking.end_time:%H:%M}'
            f'{" " + resort if resort else ""}（主堂 ID {booking.pk}）')


def lesson_list(bookings):
    labels = [lesson_label(booking) for booking in bookings[:MAX_LISTED_LESSONS]]
    if len(bookings) > MAX_LISTED_LESSONS:
        labels.append(f'等共 {len(bookings)} 堂')
    return '；'.join(labels)


def starts_within(booking, start):
    # The shooting time picks the lesson whose time range contains it (start inclusive, end exclusive).
    return booking.start_time == start or booking.start_time <= start < booking.end_time


def choose_lesson(key, lessons, *, resort, booking_id, shoot_day, start):
    """Pick exactly one main lesson; all filled selectors must hold together."""
    order = order_key_display(key)
    matches = [
        booking for booking in lessons
        if (resort is None or booking.reservation.resort_id == resort.pk)
        and (booking_id is None or booking.pk == booking_id)
        and (shoot_day is None or booking.date == shoot_day)
        and (start is None or starts_within(booking, start))
    ]
    if len(matches) == 1:
        return matches[0], None
    selectors = (RESORT, MAIN_BOOKING, PHOTO_DAY, START)
    if not matches:
        if not lessons:
            return None, ('missing_main_lesson', '找不到有效的滑雪堂次。請核對主課訂單是否已取消。', (MAIN_NUMBER,))
        if shoot_day is not None:
            on_day = [booking for booking in lessons if booking.date == shoot_day]
            if not on_day:
                days = '、'.join(dict.fromkeys(f'{booking.date:%Y-%m-%d}' for booking in lessons))
                return None, ('attach_no_lesson_on_date',
                              f'主課訂單 {order} 在 {shoot_day:%Y-%m-%d} 沒有課程，請確認拍攝日期或改填主堂 ID。'
                              f'這張單有課的日期：{days}。', (PHOTO_DAY,))
            return None, ('attach_lesson_conflict',
                          f'主課訂單 {order} 在 {shoot_day:%Y-%m-%d} 有課，但和這一列填的開始時間、雪場或主堂 ID 對不上。'
                          f'當天的課：{lesson_list(on_day)}。請改成其中一堂的開始時間或主堂 ID，或清空不確定的欄位。',
                          selectors)
        return None, ('missing_main_lesson',
                      f'主課訂單 {order} 找不到符合雪場或主堂 ID 的滑雪堂次。這張單的課：{lesson_list(lessons)}。',
                      (RESORT, MAIN_BOOKING))
    if shoot_day is not None:
        hint = '請補填開始時間或主堂 ID' if start is None else '請改填主堂 ID'
        message = f'主課訂單 {order} 在 {shoot_day:%Y-%m-%d} 有 {len(matches)} 堂課，{hint}：{lesson_list(matches)}。'
    else:
        message = (f'主課訂單 {order} 有 {len(matches)} 堂滑雪課，請填拍攝日期（和開始時間）、雪場或主堂 ID 指定是哪一堂：'
                   f'{lesson_list(matches)}。')
    return None, ('ambiguous_main_lesson', message, selectors)


def validate_attachment(validator, key, row, *, lock=False):
    values = dict(zip(PHOTO_HEADERS, row.values))

    def row_issue(level, code, message, *columns):
        return issue(row.number, key, level, code, message, *columns)

    if row.invalid_cells:
        return None, [row_issue('error', 'invalid_cell', '請貼上純值並改為一般格式，欄位不可含公式或 Excel 錯誤。',
                                *(PHOTO_HEADERS[index] for index in row.invalid_cells))]
    if not blank(values[FLAG]):
        return None, [row_issue('error', 'invalid_flag', '正式資料請將「是否範例」留空。', FLAG)]
    unexpected = [column for column in ATTACH_FORBIDDEN if not blank(values[column])]
    if unexpected:
        return None, [row_issue('error', 'attach_has_details', attach_details_message(row.number, unexpected), *unexpected)]
    try:
        number_type = '' if blank(values[NUMBER_TYPE]) else text(values[NUMBER_TYPE], 40)
        if number_type not in (SYSTEM_NUMBER, SOURCE_NUMBER):
            raise ValueError(f'單號類型請填「{SYSTEM_NUMBER}」或「{SOURCE_NUMBER}」。')
        if blank(values[CAMPUS]):
            return None, [row_issue('error', 'invalid_photo_attachment', '請填主課的校區代碼或名稱。選「全部校區」也須逐列填寫。', CAMPUS)]
        if blank(values[PHOTO_TEMPLATE]):
            return None, [row_issue('error', 'invalid_photo_attachment', '請填攝影項目。', PHOTO_TEMPLATE)]
        campus = validator.campus(values[CAMPUS])
        label = identifier(values[PHOTO_TEMPLATE], 302)
        note = '' if blank(values[NOTE]) else text(values[NOTE], 1000)
        addon_id = '' if blank(values[ADDON_ID]) else identifier(values[ADDON_ID])
        resort = None if blank(values[RESORT]) else validator.resort(values[RESORT], campus)
        booking_id = None if blank(values[MAIN_BOOKING]) else integer(values[MAIN_BOOKING], 1)
    except ValueError as exc:
        return None, [row_issue('error', 'invalid_photo_attachment', str(exc))]
    selectors = {}
    for column, parse in ((PHOTO_DAY, day), (START, minute), (END, minute)):
        try:
            selectors[column] = None if blank(values[column]) else parse(values[column])
        except ValueError as exc:
            return None, [row_issue('error', 'invalid_value', f'{column}：{exc}。', column)]
    shoot_day, start, end = selectors[PHOTO_DAY], selectors[START], selectors[END]
    if start is not None and shoot_day is None:
        return None, [row_issue('error', 'attach_start_without_date',
                                '填了開始時間就要一起填拍攝日期，系統才知道是哪一天的課。', PHOTO_DAY, START)]
    if end is not None and start is not None and end < start:
        return None, [row_issue('error', 'invalid_value', '結束時間不可早於開始時間。', START, END)]
    try:
        group, payment = target_order(validator, campus, number_type, key, lock=lock)
    except ValueError as exc:
        return None, [row_issue('error', 'invalid_photo_attachment', str(exc))]

    lessons = list(Booking.objects.live().filter(
        reservation__group=group, reservation__course_type__category__client=validator.tenant,
        reservation__course_type__category__service_type=CourseCategory.SERVICE_TYPE_SKI,
    ).exclude(reservation__status__in=['cancelled', 'deleted'])
        .select_related('reservation__resort').order_by('date', 'start_time', 'pk'))
    booking, problem = choose_lesson(key, lessons, resort=resort, booking_id=booking_id, shoot_day=shoot_day, start=start)
    if problem:
        code, message, columns = problem
        return None, [row_issue('error', code, message, *columns)]
    issues = []
    if end is not None:
        issues.append(row_issue('warning', 'attach_end_time_unused',
                                '「掛回」只用拍攝日期和開始時間挑主課，結束時間不使用，可以留空。', END))
    return PhotoAttachment(group, payment, booking, label, note, photo_identity(validator, label), addon_id, row.number), issues


def attachment_duplicate(validator, attachment, key):
    for entry in attachment.payment.DataJSON.get(PHOTO_NOTES, []):
        if attachment.addon_id and entry.get('addon_id') == attachment.addon_id:
            if entry['fingerprint'] != attachment.fingerprint:
                return issue(attachment.row_number, key, 'error', 'photo_addon_conflict',
                             '此加購識別已有不同內容或主堂，請核對原補記。', ADDON_ID)
            return issue(attachment.row_number, key, 'ok', 'photo_addon_already_recorded', '此加購識別已補記，本次跳過。', ADDON_ID)
    if addon_recorded(validator, attachment.payment, attachment.identity, booking_id=attachment.booking.pk,
                      addon_id=attachment.addon_id):
        return issue(attachment.row_number, key, 'ok', 'photo_addon_already_recorded',
                     '主單已有相同攝影項目的留痕，本次跳過。', PHOTO_TEMPLATE)
    return None


def addon_recorded(validator, payment, identity, *, booking_id=None, addon_id=''):
    data = payment.DataJSON
    if any(
        entry['identity'] == identity
        and (booking_id is None or entry['booking_id'] == booking_id)
        and (not addon_id or not entry['addon_id'] or entry['addon_id'] == addon_id)
        for entry in data.get(PHOTO_NOTES, [])
    ):
        return True
    # Mixed imports stored a human-readable line without a stable add-on identifier.
    return any(
        photo_identity(validator, label) == identity
        for notes in data.get('import_lesson_notes', {}).values()
        if isinstance(notes, str)
        for label in re.findall(r'^第 \d+ 列隨單加購，待後台補記（(.+?)）(?:。[^\n]*)?$', notes, re.MULTILINE)
        if len(label) <= 302
    )


def record_attachment(attachment, actor, batch):
    payment, booking, group = attachment.payment, attachment.booking, attachment.group
    note = f'攝影已補記，待行政安排（{attachment.item}）'
    if attachment.note:
        note += f'。{attachment.note}'
    notes = payment.DataJSON.setdefault('import_lesson_notes', {})
    previous = notes.get(str(booking.pk))
    notes[str(booking.pk)] = f'{previous}\n{note}' if previous else note
    entry = {'booking_id': booking.pk, 'identity': attachment.identity, 'addon_id': attachment.addon_id,
             'fingerprint': attachment.fingerprint, 'import_batch_id': batch.pk}
    payment.DataJSON.setdefault(PHOTO_NOTES, []).append(entry)
    payment.save(update_fields=['DataJSON'])
    payable = sum(group.reservations.live().exclude(status__in=['cancelled', 'deleted']).values_list('payment_amount', flat=True))
    record_order_revision(group, user=actor, reason=note, previous_total=payable, import_metadata={'photo_addon': entry})


def attachment_preview_message(attachment):
    return (f'將補記至主課 {order_key_display(attachment.group.order_number)} 的 {lesson_label(attachment.booking)}，'
            f'待行政安排。')


def attachment_committed_message(attachment):
    return f'攝影已補記至 {lesson_label(attachment.booking)}，待行政安排。'
