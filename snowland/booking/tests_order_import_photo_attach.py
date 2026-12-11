"""Photo 掛回 rows may name the main lesson by shooting date (and start time); money and contact cells stay rejected."""

from datetime import time, timedelta

from django.test import TestCase

from booking.models import Booking, ReservationGroup
from booking.order_import.parser import (
    ACTUAL, EXPECTED, MAIN_BOOKING, MAIN_NUMBER, NUMBER_TYPE, PHOTO_DAY, PHOTO_PEOPLE, PHOTO_TEMPLATE, SYSTEM_NUMBER,
)
from booking.order_import.validation import (
    BANK_LAST_FIVE, DAY, EMAIL, END, KEY, METHOD, NAME, ORIGINAL, PAID, PHONE, POSTED, RECEIVED, RESORT, START,
)
from booking.tests_order_import import ImportFixtures


class PhotoAttachByDateTests(ImportFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.commit(self.preview(self.row(**{ORIGINAL: 1000, RECEIVED: 2000}),
                                 self.row(**{DAY: self.day + timedelta(days=1), ORIGINAL: 1000})))
        self.group = ReservationGroup.objects.get()
        self.first, self.second = Booking.objects.order_by('date', 'pk')

    def add_afternoon(self, day):
        return Booking.objects.create(reservation=self.first.reservation, date=day, start_time=time(13), end_time=time(16))

    def result(self, **changes):
        preview = self.preview_photo(self.attachment_row(**changes))
        return preview, preview['order_results'][0]

    def error(self, code, **changes):
        preview, order = self.result(**changes)
        self.assertEqual(preview['summary']['committable'], 0, preview)
        found = [item for item in preview['row_results'] if item['code'] == code]
        self.assertEqual(len(found), 1, preview['row_results'])
        return found[0]

    def test_date_alone_picks_the_only_lesson_that_day_and_commit_shows_it(self):
        preview, order = self.result(**{PHOTO_DAY: self.day + timedelta(days=1)})
        self.assertEqual(preview['summary']['committable'], 1, preview)
        second = self.second
        self.assertEqual(order['booking_id'], second.pk)
        self.assertEqual((order['booking_date'], order['booking_start_time'], order['booking_end_time'], order['booking_resort']),
                         (second.date.isoformat(), '09:00', '12:00', '測試雪場'))
        label = f'{second.date:%Y-%m-%d} 09:00–12:00 測試雪場（主堂 ID {second.pk}）'
        self.assertEqual(order['code'], 'photo_attach_ready')
        self.assertIn(label, order['message_zh'])
        result = self.commit(preview)['commit_results'][0]
        self.assertEqual((result['code'], result['booking_id']), ('photo_attached', second.pk))
        self.assertEqual(result['message_zh'], f'攝影已補記至 {label}，待行政安排。')
        payment = self.group.payments.get()
        self.assertIn('攝影已補記', payment.DataJSON['import_lesson_notes'][str(second.pk)])
        self.assertNotIn(str(self.first.pk), payment.DataJSON['import_lesson_notes'])
        # No booking, reservation or payment was created.
        self.assertEqual((Booking.objects.count(), self.group.payments.count(), ReservationGroup.objects.count()), (2, 1, 1))

    def test_start_time_picks_one_of_several_lessons_on_the_same_day(self):
        afternoon = self.add_afternoon(self.day)
        ambiguous = self.error('ambiguous_main_lesson', **{PHOTO_DAY: self.day})
        self.assertIn(f'在 {self.day:%Y-%m-%d} 有 2 堂課，請補填開始時間或主堂 ID', ambiguous['message_zh'])
        self.assertIn(f'09:00–12:00 測試雪場（主堂 ID {self.first.pk}）', ambiguous['message_zh'])
        self.assertIn(f'13:00–16:00 測試雪場（主堂 ID {afternoon.pk}）', ambiguous['message_zh'])
        self.assertNotIn(f'主堂 ID {self.second.pk}', ambiguous['message_zh'])
        self.assertIn(START, ambiguous['columns'])
        for start, expected in ((time(9), self.first), (time(10, 30), self.first), (time(13), afternoon),
                                ('15:59', afternoon)):
            with self.subTest(start=start):
                preview, order = self.result(**{PHOTO_DAY: self.day, START: start})
                self.assertEqual(preview['summary']['committable'], 1, preview)
                self.assertEqual(order['booking_id'], expected.pk)
        # 12:00 is when the morning lesson ends and before the afternoon one starts.
        conflict = self.error('attach_lesson_conflict', **{PHOTO_DAY: self.day, START: time(12)})
        self.assertIn('當天的課', conflict['message_zh'])

    def test_date_without_lessons_lists_the_order_dates(self):
        missing = self.day + timedelta(days=5)
        error = self.error('attach_no_lesson_on_date', **{PHOTO_DAY: missing})
        self.assertEqual(error['message_zh'], (
            f'主課訂單 0001 在 {missing:%Y-%m-%d} 沒有課程，請確認拍攝日期或改填主堂 ID。'
            f'這張單有課的日期：{self.day:%Y-%m-%d}、{self.day + timedelta(days=1):%Y-%m-%d}。'
        ))
        self.assertEqual(error['columns'], [PHOTO_DAY])

    def test_ambiguous_without_any_selector_lists_lessons(self):
        error = self.error('ambiguous_main_lesson')
        self.assertIn('請填拍攝日期（和開始時間）、雪場或主堂 ID', error['message_zh'])
        self.assertIn(f'主堂 ID {self.first.pk}', error['message_zh'])
        self.assertIn(f'主堂 ID {self.second.pk}', error['message_zh'])

    def test_date_and_main_booking_must_agree(self):
        error = self.error('attach_lesson_conflict', **{PHOTO_DAY: self.day + timedelta(days=1), MAIN_BOOKING: self.first.pk})
        self.assertIn(f'主堂 ID {self.second.pk}', error['message_zh'])
        self.assertEqual(error['columns'], [RESORT, MAIN_BOOKING, PHOTO_DAY, START])
        preview, order = self.result(**{PHOTO_DAY: self.day, MAIN_BOOKING: self.first.pk, RESORT: 'snow'})
        self.assertEqual(order['booking_id'], self.first.pk)
        _, order = self.result(**{MAIN_BOOKING: self.second.pk})
        self.assertEqual(order['booking_id'], self.second.pk)

    def test_single_lesson_order_still_needs_no_selector(self):
        Booking.objects.filter(pk=self.second.pk).delete()
        preview, order = self.result(**{NUMBER_TYPE: SYSTEM_NUMBER, MAIN_NUMBER: self.group.order_number})
        self.assertEqual(preview['summary']['committable'], 1, preview)
        self.assertEqual(order['booking_id'], self.first.pk)

    def test_end_time_is_accepted_but_unused(self):
        preview, order = self.result(**{PHOTO_DAY: self.day, START: time(9), END: time(11)})
        self.assertEqual(preview['summary']['committable'], 1, preview)
        self.assertEqual(order['booking_id'], self.first.pk)
        self.assertEqual(order['code'], 'photo_attach_ready')
        warning, = [item for item in preview['row_results'] if item['code'] == 'attach_end_time_unused']
        self.assertEqual((warning['level'], warning['columns']), ('warning', [END]))
        # An end time past the lesson still picks by date and start time only.
        _, order = self.result(**{PHOTO_DAY: self.day, START: time(9), END: time(18)})
        self.assertEqual(order['booking_id'], self.first.pk)
        self.error('invalid_value', **{PHOTO_DAY: self.day, START: time(10), END: time(9)})

    def test_selector_format_errors(self):
        self.error('attach_start_without_date', **{START: time(9), MAIN_BOOKING: self.first.pk})
        error = self.error('invalid_value', **{PHOTO_DAY: '明天'})
        self.assertEqual(error['columns'], [PHOTO_DAY])
        self.error('invalid_value', **{PHOTO_DAY: self.day, START: '九點'})

    def test_contact_people_money_and_payment_cells_are_still_rejected(self):
        for column, value in ((KEY, 'PHOTO-9'), (PHOTO_PEOPLE, 2), (NAME, '假聯絡人'), (PHONE, '0900-000-001'),
                              (EMAIL, 'photo@example.test'), (EXPECTED, 0), (ACTUAL, '-'), (PAID, '已付款'),
                              (METHOD, '匯款'), (POSTED, self.day), (BANK_LAST_FIVE, '00001')):
            with self.subTest(column=column):
                error = self.error('attach_has_details', **{PHOTO_DAY: self.day, column: value})
                self.assertEqual(error['columns'], [column])
                self.assertIn(f'不需要填{column}（第 3 列）', error['message_zh'])
                self.assertNotIn(PHOTO_DAY + '、', error['message_zh'])
        self.assertFalse(self.group.payments.get().DataJSON.get('import_lesson_notes'))

    def test_standalone_mode_is_unchanged(self):
        template = self.photo_template()
        preview = self.preview_photo(self.photo_row(template))
        self.assertEqual(preview['summary']['committable'], 1, preview)
        self.assertEqual(preview['order_results'][0]['photo_mode'], 'standalone')
        rejected = self.preview_photo(self.photo_row(template, **{PHOTO_DAY: None}))
        self.assertEqual(rejected['summary']['committable'], 0)
        self.assertNotIn(PHOTO_TEMPLATE, [c for item in rejected['row_results'] for c in item['columns']])
