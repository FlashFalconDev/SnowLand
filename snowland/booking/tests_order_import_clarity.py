"""Import clarity: field names in messages, unmasked order keys, split reasons and source-number lookup."""

from collections import defaultdict
from datetime import date, time, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from booking.models import Booking, Payment, Reservation, ReservationGroup
from booking.order_import.parser import ACTUAL, CUSTOMER_COACH, PHOTO_DAY, PHOTO_PEOPLE
from booking.order_import.photography import STANDALONE_COLUMNS
from booking.order_import.service import lesson_units, split_reason_issues
from booking.order_import.validation import (
    COACH, DAY, DISCOUNT_NOTE, EMAIL, END, KEY, LANGUAGE, METHOD, NAME, ORIGINAL, PAID, PHONE, RECEIVED, START, field_label,
    no_coach_preference, order_key_display, redact,
)
from booking.tests_order_import import ImportFixtures
from Client.models import Client


def reference_lesson_units(lessons, assignments):
    """Independent reference for lesson_units(): groups by course type (not template), so full-day and half-day lessons of one order can combine."""
    if assignments is None:
        return [[lesson] for lesson in lessons]
    grouped = defaultdict(list)
    for lesson in lessons:
        template = lesson.slot.template
        coach = assignments.get(lesson.row_number)
        identity = (
            lesson.resort.pk, template.course_type_id, lesson.people, tuple(sorted(lesson.abilities.items())),
            lesson.learner_names, lesson.language, coach.pk if coach else None,
            lesson.designated, getattr(lesson.coach, 'pk', None),
            lesson.equipment, lesson.discount_note,
        )
        units = grouped[identity]
        unit = next((unit for unit in units if all(other.slot.date != lesson.slot.date for other in unit)), None)
        if unit is None:
            units.append([lesson])
        else:
            unit.append(lesson)
    return sorted((unit for units in grouped.values() for unit in units), key=lambda unit: unit[0].row_number)


RESORT = SimpleNamespace(pk=1)
TEMPLATE = SimpleNamespace(pk=7, course_type_id=3)
HALF_TEMPLATE = SimpleNamespace(pk=8, course_type_id=3)
OTHER_TYPE_TEMPLATE = SimpleNamespace(pk=9, course_type_id=4)
COACH_A = SimpleNamespace(pk=11, name='Coach A')
COACH_B = SimpleNamespace(pk=12, name='Coach B')


def lesson(row, day, **changes):
    values = dict(
        row_number=row, resort=RESORT, slot=SimpleNamespace(template=TEMPLATE, date=day, start_time=time(9)),
        people=2, abilities={'no_exp': 2}, learner_names=('測試甲', '測試乙'), language='zh', designated=False,
        coach=None, equipment=None, discount_note='',
    )
    values.update(changes)
    return SimpleNamespace(**values)


class OrderKeyDisplayTests(SimpleTestCase):
    def test_order_numbers_are_shown_as_typed(self):
        for key in ('260704066', '20261210-0814', '2627-001', 'SL-20261210-000814', '3123456789', 'EXT-0001',
                    '20260912-3456', '202609123456789', 'SL12345678', '２６２７－００１'):
            with self.subTest(key=key):
                self.assertEqual(order_key_display(key), key)
                self.assertEqual(order_key_display(key, ['0912-345-678']), key)

    def test_phone_id_and_email_shaped_keys_stay_masked(self):
        for key in ('0912-345-678', '0912345678', '+886912345678', '+886 912 345 678', '02-2345-6789',
                    '+81 90 1234 5678', 'A123456789', 'AB12345678', 'buyer@example.com'):
            with self.subTest(key=key):
                self.assertNotIn(key, order_key_display(key))
                self.assertIn('遮罩', order_key_display(key))
        self.assertEqual(order_key_display('訂單0912-345-678'), '訂單［電話已遮罩］')

    def test_mobile_numbers_with_any_separator_or_width_are_masked(self):
        for key in ('(0912) 345-678', '0912–345–678', '0912—345—678', '0912−345−678', '09123-45678',
                    '0912 345 678', '886 0912-345-678', '886912345678', '8860912345678', '+886 (0)912-345-678',
                    '＋８８６９１２３４５６７８', '０９１２３４５６７８', '０９１２－３４５－６７８'):
            with self.subTest(key=key):
                self.assertEqual(order_key_display(key), '［電話已遮罩］')
        self.assertEqual(order_key_display('訂單 (0912) 345-678'), '訂單 ［電話已遮罩］')
        # Accepted trade-off: a 10-digit key starting with 09 looks exactly like a mobile number.
        self.assertEqual(order_key_display('0987654321'), '［電話已遮罩］')

    def test_id_numbers_are_masked_in_any_case_and_width(self):
        for key in ('A123456789', 'a123456789', 'AB12345678', 'ab12345678', 'Ａ１２３４５６７８９', 'ａｂ１２３４５６７８',
                    'A812345678'):
            with self.subTest(key=key):
                self.assertEqual(order_key_display(key), '［證號已遮罩］')
        self.assertEqual(order_key_display('單號 ab12345678'), '單號 ［證號已遮罩］')

    def test_key_equal_to_contact_phone_is_masked(self):
        # Excel drops the leading 0 of a mobile number typed as a number.
        self.assertEqual(order_key_display('912345678'), '912345678')
        self.assertEqual(order_key_display('912345678', ['0912-345-678']), '［電話已遮罩］')
        self.assertEqual(order_key_display('912345678', [912345678.0]), '［電話已遮罩］')
        self.assertEqual(order_key_display('260704066', ['0912-345-678']), '260704066')
        self.assertEqual(order_key_display('912-345-678', ['０９１２３４５６７８']), '［電話已遮罩］')
        self.assertEqual(order_key_display('２２３４５６７８', ['02-2345-678']), '［電話已遮罩］')

    def test_redact_for_messages_and_other_fields_is_unchanged(self):
        self.assertEqual(redact('260704066'), '［電話已遮罩］')
        self.assertEqual(redact('請回電 0912-345-678'), '請回電 ［電話已遮罩］')
        self.assertEqual(redact('buyer@example.com'), '［信箱已遮罩］')


class ImportTextTests(SimpleTestCase):
    def test_field_labels_use_fixed_template_letters(self):
        self.assertEqual(field_label(PAID), '「付款狀態」（R 欄）')
        self.assertEqual(field_label(EMAIL), '「聯絡信箱」（E 欄）')
        self.assertEqual(field_label(LANGUAGE), '「上課語言」（O 欄）')
        # Optional general columns may be missing from older files, so no letter is guessed.
        self.assertEqual(field_label(CUSTOMER_COACH), '「客人指定教練」')
        self.assertEqual(field_label(DAY, photo=True), f'「{PHOTO_DAY}」（K 欄）')

    def test_no_coach_preference_accepts_only_harmless_suffixes(self):
        for value in ('不指定', '不指定 No Instructor Preference', '不指定　No Instructor Preference', '不指定-',
                      '不指定（任何教練）', '不指定(any)', '不指定／隨意', '不指定/any', '不指定教練', '不指定No preference',
                      '不指定 NO  COACH  PREFERENCE', '不指定 - Any Instructor', '不指定：皆可', '不指定 N/A', '不指定（none）',
                      '不指定教練（任選）', '不指定｜都可以', '不指定 , 任意教練', '不指定 – no preference'):
            with self.subTest(value=value):
                self.assertTrue(no_coach_preference(value))
        for value in ('指定', '不指定教練 A', '不指定王教練', '王不指定', 'Coach 不指定', '', '不 指定',
                      '不指定 Amy', '不指定-Jack', '不指定/Leo', '不指定 王教練', '不指定（不要王教練）', '不指定 希望女教練',
                      '不指定 any coach but Amy', '不指定 Cash'):
            with self.subTest(value=value):
                self.assertFalse(no_coach_preference(value))


class SplitReasonTests(SimpleTestCase):
    def assert_grouping_unchanged(self, lessons, assignments):
        self.assertEqual(
            [[item.row_number for item in unit] for unit in lesson_units(lessons, assignments)],
            [[item.row_number for item in unit] for unit in reference_lesson_units(lessons, assignments)],
        )

    def test_coach_difference_names_rows_and_coaches(self):
        days = [date(2027, 1, 26) + timedelta(days=offset) for offset in range(3)]
        lessons = [lesson(10, days[0]), lesson(11, days[1]), lesson(12, days[2])]
        assignments = {11: COACH_A, 12: COACH_A}
        self.assert_grouping_unchanged(lessons, assignments)
        issues = split_reason_issues('260704066', lessons, assignments)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]['level'], 'warning')
        self.assertEqual(issues[0]['group_key'], '260704066')
        self.assertEqual(issues[0]['message_zh'],
                         '第 10 列與第 11–12 列未合併為同一組：教練不同（第 10 列：待人工安排；第 11–12 列：Coach A）。')
        self.assertEqual(issues[0]['columns'], [COACH])

    def test_discount_and_equipment_differences(self):
        days = [date(2027, 1, 26) + timedelta(days=offset) for offset in range(3)]
        cases = (
            ({'discount_note': '早鳥'}, '扣內容不同', DISCOUNT_NOTE),
            ({'equipment': 'assistDuringCourse'}, '協助狀況不同', '協助狀況'),
            ({'learner_names': ('測試丙', '測試丁')}, '學員姓名不同', '學員姓名'),
        )
        for changes, reason, column in cases:
            with self.subTest(reason=reason):
                lessons = [lesson(3, days[0], **changes), lesson(4, days[1]), lesson(5, days[2])]
                assignments = {3: COACH_B, 4: COACH_B, 5: COACH_B}
                self.assert_grouping_unchanged(lessons, assignments)
                issues = split_reason_issues('2627-001', lessons, assignments)
                self.assertEqual([item['message_zh'] for item in issues], [f'第 3 列與第 4–5 列未合併為同一組：{reason}。'])
                self.assertEqual(issues[0]['columns'], [column])
                self.assertNotIn('測試', issues[0]['message_zh'])

    def test_interleaved_dates_give_one_warning(self):
        days = [date(2027, 1, 26) + timedelta(days=offset) for offset in range(3)]
        lessons = [lesson(3, days[0]), lesson(4, days[1]), lesson(5, days[2])]
        assignments = {3: COACH_A, 4: COACH_B, 5: COACH_A}
        self.assert_grouping_unchanged(lessons, assignments)
        self.assertEqual([[item.row_number for item in unit] for unit in lesson_units(lessons, assignments)], [[3, 5], [4]])
        issues = split_reason_issues('K', lessons, assignments)
        self.assertEqual([item['message_zh'] for item in issues], [
            '第 3、5 列與第 4 列未合併為同一組：教練不同（第 3、5 列：Coach A；第 4 列：Coach B）。',
        ])

    def test_full_and_half_day_on_different_days_form_one_unit(self):
        days = [date(2027, 1, 26) + timedelta(days=offset) for offset in range(3)]
        lessons = [
            lesson(3, days[0]), lesson(4, days[1], slot=SimpleNamespace(template=HALF_TEMPLATE, date=days[1], start_time=time(9))),
            lesson(5, days[2]),
        ]
        self.assertEqual([[item.row_number for item in unit] for unit in lesson_units(lessons, {})], [[3, 4, 5]])
        self.assertEqual(split_reason_issues('K', lessons, {}), [])

    def test_full_and_half_day_on_same_day_stay_separate(self):
        day = date(2027, 1, 26)
        lessons = [lesson(3, day), lesson(4, day, slot=SimpleNamespace(template=HALF_TEMPLATE, date=day, start_time=time(13)))]
        self.assertEqual([[item.row_number for item in unit] for unit in lesson_units(lessons, {})], [[3], [4]])

    def test_different_course_type_still_splits_and_is_reported(self):
        days = [date(2027, 1, 26), date(2027, 1, 27)]
        lessons = [lesson(3, days[0]), lesson(4, days[1], slot=SimpleNamespace(template=OTHER_TYPE_TEMPLATE, date=days[1], start_time=time(9)))]
        self.assertEqual([[item.row_number for item in unit] for unit in lesson_units(lessons, {})], [[3], [4]])
        self.assertEqual([item['message_zh'] for item in split_reason_issues('K', lessons, {})], [
            '第 3 列與第 4 列未合併為同一組：課程類型不同。',
        ])

    def test_resort_and_people_differences_still_split(self):
        days = [date(2027, 1, 26), date(2027, 1, 27)]
        for changes in ({'resort': SimpleNamespace(pk=2)}, {'people': 3, 'abilities': {'no_exp': 3}}):
            with self.subTest(changes=changes):
                lessons = [lesson(3, days[0]), lesson(4, days[1], **changes)]
                self.assertEqual(len(lesson_units(lessons, {})), 2)

    def test_assigned_coach_without_name_is_shown_by_id(self):
        days = [date(2027, 1, 26) + timedelta(days=offset) for offset in range(2)]
        lessons = [lesson(3, days[0]), lesson(4, days[1])]
        issues = split_reason_issues('K', lessons, {4: SimpleNamespace(pk=13, name='')})
        self.assertEqual([item['message_zh'] for item in issues], [
            '第 3 列與第 4 列未合併為同一組：教練不同（第 3 列：待人工安排；第 4 列：教練 #13）。',
        ])

    def test_no_reason_when_lessons_are_combined_or_on_one_day(self):
        days = [date(2027, 1, 26) + timedelta(days=offset) for offset in range(3)]
        together = [lesson(3, days[0]), lesson(4, days[1]), lesson(5, days[2])]
        self.assert_grouping_unchanged(together, {})
        self.assertEqual(split_reason_issues('K', together, {}), [])
        same_day = [lesson(3, days[0]), lesson(4, days[0], discount_note='團體')]
        self.assert_grouping_unchanged(same_day, {})
        self.assertEqual(split_reason_issues('K', same_day, {}), [])
        self.assertEqual(split_reason_issues('K', together, None), [])


class ImportClarityPreviewTests(ImportFixtures, TestCase):
    def issues(self, preview, code):
        return [item for item in preview['row_results'] if item['code'] == code]

    def test_messages_name_the_column_and_allowed_values(self):
        preview = self.preview(self.row(**{PAID: '已付訂金', METHOD: '玉山銀行', EMAIL: None, LANGUAGE: '日語'}))
        messages = {tuple(item['columns']): item['message_zh'] for item in preview['row_results']}
        self.assertEqual(messages[(PAID,)], '「付款狀態」（R 欄）請填選項中的值：已付款')
        self.assertEqual(messages[(METHOD,)], '「付款方式」（S 欄）請填選項中的值：藍新支付、匯款、信用卡、Apple Pay、Google Pay')
        self.assertEqual(messages[(EMAIL,)], '「聯絡信箱」（E 欄）必填')
        self.assertEqual(messages[(LANGUAGE,)], '「上課語言」（O 欄）請填選項中的值：中文、英文、粵語')
        cards = {item['row_number']: item for item in preview['order_results']}
        self.assertIn(PAID, [column for item in cards[3]['issues'] for column in item['columns']])

    def test_order_key_is_shown_unless_it_repeats_the_contact_phone(self):
        preview = self.preview(self.row(**{KEY: '260704066'}), self.row(**{KEY: 912345678, PHONE: '0912-345-678'}))
        keys = {item['row_number']: item['group_key'] for item in preview['order_results']}
        self.assertEqual(keys, {3: '260704066', 4: '［電話已遮罩］'})
        rows = {item['row_number']: item['group_key'] for item in preview['row_results']}
        self.assertEqual(rows, {3: '260704066', 4: '［電話已遮罩］'})

    def test_no_preference_suffix_is_treated_as_no_coach(self):
        for column in (COACH, CUSTOMER_COACH):
            with self.subTest(column=column):
                preview = self.preview(self.row(**{column: '不指定 No Instructor Preference'}))
                self.assertFalse([item for item in preview['row_results'] if item['level'] == 'error'], preview['row_results'])
                for value in ('不指定教練 A', '不指定 Amy', '不指定（不要王教練）'):
                    bad = self.preview(self.row(**{column: value}))
                    errors = [item for item in bad['row_results'] if item['level'] == 'error']
                    self.assertEqual([(item['code'], item['columns']) for item in errors], [('invalid_value', [column])])

    def test_split_reason_is_a_warning_and_keeps_grouping(self):
        def rows(note):
            return [self.row(**{DAY: self.day + timedelta(days=offset), RECEIVED: 3000, ORIGINAL: 1000,
                                DISCOUNT_NOTE: note if offset == 0 else None}) for offset in range(3)]

        together = self.preview(*rows(None))
        split = self.preview(*rows('早鳥'))
        self.assertEqual(self.issues(together, 'split_reason'), [])
        reason, = self.issues(split, 'split_reason')
        self.assertEqual((reason['level'], reason['row_number']), ('warning', 4))
        self.assertEqual(reason['message_zh'], '第 3 列與第 4–5 列未合併為同一組：扣內容不同。')
        baseline, = together['order_results']
        order, = split['order_results']
        self.assertEqual((order['status'], order['review_required']), (baseline['status'], baseline['review_required']))
        result = self.commit(split)
        self.assertEqual(result['commit_results'][0]['status'], 'created')
        self.assertIn('split_reason', [item['code'] for item in result['commit_results'][0]['issues']])
        units = sorted(sorted(Booking.objects.filter(reservation=reservation).values_list('date', flat=True))
                       for reservation in Reservation.objects.all())
        self.assertEqual(units, [[self.day], [self.day + timedelta(days=1), self.day + timedelta(days=2)]])


class PhotoAttachMessageTests(ImportFixtures, TestCase):
    def test_message_lists_filled_columns_and_rule_is_unchanged(self):
        preview = self.preview_photo(self.attachment_row(**{NAME: '假聯絡人', PHONE: '0900-000-001', PHOTO_PEOPLE: 2}))
        error, = [item for item in preview['row_results'] if item['code'] == 'attach_has_details']
        self.assertEqual(error['columns'], [PHOTO_PEOPLE, NAME, PHONE])
        self.assertEqual(error['message_zh'], (
            '「掛回」只是在已付費的主課上補記攝影，不需要填拍攝人數、聯絡人姓名、聯絡電話（第 3 列）。'
            '請把這些欄位清空；如果這張單要另外排攝影並另外收款，請把「攝影模式」改成「獨立」。'
            '要指定是哪一天那堂主課，可以填「拍攝日期」（和「開始時間」）或「主堂 ID」，也可以填「雪場」。'
        ))
        for value in (0, '-'):
            with self.subTest(value=value):
                preview = self.preview_photo(self.attachment_row(**{ACTUAL: value}))
                error, = [item for item in preview['row_results'] if item['code'] == 'attach_has_details']
                self.assertEqual(error['columns'], [ACTUAL])
                self.assertIn(f'不需要填{ACTUAL}（第 3 列）', error['message_zh'])
        blank = self.preview_photo(self.attachment_row())
        self.assertNotIn('attach_has_details', [item['code'] for item in blank['row_results']])
        self.assertEqual(STANDALONE_COLUMNS[0], KEY)


class SourceOrderNumberTests(ImportFixtures, TestCase):
    list_url = '/api/admin/snowland/orders/'

    def order(self, source, **data):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, name='測試訂購人')
        Payment.objects.create(reservation_group=group, status='paid', expires_at=None,
                               DataJSON={'source_order_number': source, **data} if source else data)
        return group

    def search(self, term, api=None):
        response = (api or self.hq).get(self.list_url, {'search': term})
        self.assertEqual(response.status_code, 200, response.data)
        return [item['id'] for item in response.data['data']['list']]

    def test_search_and_detail_show_the_import_order_number(self):
        imported = self.order('260704066')
        other = self.order('2627-001')
        plain = self.order(None)
        self.assertEqual(self.search('260704066'), [imported.pk])
        self.assertEqual(self.search(' 2627-001 '), [other.pk])
        self.assertEqual(self.search('26070'), [])  # exact match only
        self.assertEqual(self.search('999999999'), [])
        self.assertEqual(self.search(imported.order_number), [imported.pk])
        self.assertCountEqual(self.search('測試訂購人'), [plain.pk, other.pk, imported.pk])
        detail = self.hq.get(f'{self.list_url}{imported.pk}/').data['data']
        self.assertEqual(detail['source_order_number'], '260704066')
        self.assertEqual(self.hq.get(f'{self.list_url}{plain.pk}/').data['data']['source_order_number'], '')

    def test_short_search_does_not_match_source_numbers(self):
        self.order('AB')
        self.assertEqual(self.search('AB'), [])

    def test_campus_staff_cannot_search_source_numbers(self):
        # Campus managers only see orders with lessons in the next 10 days, so import a real order.
        preview = self.preview(self.row(**{KEY: '0912345678', DAY: date.today() + timedelta(days=3)}))
        self.assertEqual(self.commit(preview)['commit_results'][0]['status'], 'created')
        imported = ReservationGroup.objects.get(payments__DataJSON__source_order_number='0912345678')
        for role in ('campus_manager', 'campus_principal'):
            with self.subTest(role=role):
                _, api = self.client_for(f'source-{role}', role, grants=['orders'])
                self.assertEqual(self.search(imported.order_number, api), [imported.pk])  # the order is visible
                self.assertEqual(self.search('0912345678', api), [])
        self.assertEqual(self.search('0912345678'), [imported.pk])

    def test_deleted_payments_and_other_tenants_are_not_searched(self):
        archived = self.order('260704066')
        Payment.objects.filter(reservation_group=archived).update(is_deleted=True)
        self.assertEqual(self.search('260704066'), [])
        other = Client.objects.create(name='其他學校', internal_code='other-school')
        group = ReservationGroup.objects.create(client=other, name='其他訂購人')
        Payment.objects.create(reservation_group=group, status='paid', expires_at=None,
                               DataJSON={'source_order_number': '2627-001'})
        self.assertEqual(self.search('2627-001'), [])
