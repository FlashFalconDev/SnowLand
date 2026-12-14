import csv
import datetime as dt
import io

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from API import tests_operations as fixtures
from booking.models import Payment, Reservation, ReservationGroup
from booking.order_dates import BUSINESS_TZ, effective_date_range, parse_original_ordered_at

TZ = BUSINESS_TZ


def taipei(year, month, day, hour=12):
    return dt.datetime(year, month, day, hour, tzinfo=TZ)


def xlsx_file(rows, name='dates.xlsx'):
    book = Workbook()
    sheet = book.active
    for row in rows:
        sheet.append(row)
    stream = io.BytesIO()
    book.save(stream)
    return SimpleUploadedFile(name, stream.getvalue())


def csv_file(rows, name='dates.csv'):
    stream = io.StringIO()
    csv.writer(stream).writerows(rows)
    return SimpleUploadedFile(name, stream.getvalue().encode('utf-8-sig'))


class OriginalOrderDateBase(TestCase):
    def setUp(self):
        fixtures.OperationsTests.setUp(self)
        self.admin = APIClient()
        self.superuser = User.objects.create_superuser('original-date', 'admin@example.test')
        self.admin.force_authenticate(self.superuser)
        self.base = '/api/admin/snowland'
        # 三張訂單：建單時間都是「匯入當天」，補日期後落在不同月份。
        self.group.order_number = 'SL-A'
        self.group.save(update_fields=['order_number'])
        self.orders = {'SL-A': self.group}
        for number in ('SL-B', 'SL-C'):
            group = ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus, name=number, order_number=number)
            Reservation.objects.create(group=group, resort=self.resort, course_type=self.course_type, number_of_people=1,
                                       course_fee=5000, status='confirmed')
            self.orders[number] = group
        for group in self.orders.values():
            ReservationGroup.objects.filter(pk=group.pk).update(created_at=taipei(2026, 12, 14))


class BackfillTests(OriginalOrderDateBase):
    def preview(self, upload, client=None):
        return (client or self.admin).post(f'{self.base}/order-date-backfill/preview/', {'file': upload}, format='multipart')

    def apply(self, upload, **extra):
        return self.admin.post(f'{self.base}/order-date-backfill/apply/', {'file': upload, 'confirm': 'true', **extra}, format='multipart')

    def test_parse_accepts_dash_slash_and_optional_time(self):
        self.assertEqual(parse_original_ordered_at('2026-03-05'), taipei(2026, 3, 5, 0))
        self.assertEqual(parse_original_ordered_at('2026/3/5 14:30'), dt.datetime(2026, 3, 5, 14, 30, tzinfo=TZ))
        self.assertEqual(parse_original_ordered_at(dt.datetime(2026, 3, 5, 9, 0)), taipei(2026, 3, 5, 9))
        for bad in ('2026-13-01', '03/05/2026', 'abc', 20260305, '2026-02-30'):
            with self.assertRaises(ValueError):
                parse_original_ordered_at(bad)

    def test_preview_reports_mappable_missing_bad_and_duplicate_rows(self):
        ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus, order_number='SL-D')
        response = self.preview(xlsx_file([
            ['訂單編號', '原始訂購日期'],
            ['SL-A', '2026-03-05'], ['SL-B', '2026/04/06 10:30'], ['SL-NOPE', '2026-03-05'],
            ['SL-C', '昨天'], ['SL-A', '2026-03-06'], ['', '2026-03-05'], ['SL-D', ''],
        ]))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        rows = {row['row_number']: row for row in data['rows']}
        self.assertEqual([rows[2]['status'], rows[3]['status']], ['ok', 'ok'])
        self.assertEqual(rows[3]['new_value'], '2026-04-06 10:30')
        self.assertEqual(rows[4]['code'], 'not_found')
        self.assertIn('找不到', rows[4]['message_zh'])
        self.assertEqual(rows[5]['code'], 'bad_date')
        self.assertIn('日期格式錯誤', rows[5]['message_zh'])
        self.assertEqual(rows[6]['code'], 'duplicate')
        self.assertEqual(rows[7]['code'], 'missing_order')
        self.assertEqual(rows[8]['code'], 'missing_date')
        self.assertEqual(data['summary']['mappable'], 2)
        self.assertEqual(data['summary']['not_found'], 1)
        # 預覽不寫入。
        self.assertFalse(ReservationGroup.objects.filter(original_ordered_at__isnull=False).exists())

    def test_preview_flags_overwrite_and_unchanged(self):
        ReservationGroup.objects.filter(order_number='SL-A').update(original_ordered_at=taipei(2026, 1, 1, 0))
        ReservationGroup.objects.filter(order_number='SL-B').update(original_ordered_at=taipei(2026, 2, 2, 0))
        data = self.preview(csv_file([['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05'], ['SL-B', '2026-02-02']])).json()['data']
        self.assertEqual([row['status'] for row in data['rows']], ['overwrite', 'unchanged'])
        self.assertIn('覆蓋', data['rows'][0]['message_zh'])
        self.assertEqual(data['summary']['overwrite'], 1)

    def test_apply_sets_original_date_and_keeps_created_at_and_order_number(self):
        before = ReservationGroup.objects.get(order_number='SL-A')
        response = self.apply(xlsx_file([['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05'], ['SL-B', '2026/04/06 10:30']]))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['applied'], 2)
        after = ReservationGroup.objects.get(order_number='SL-A')
        self.assertEqual(after.original_ordered_at, taipei(2026, 3, 5, 0))
        self.assertEqual((after.created_at, after.order_number), (before.created_at, before.order_number))
        self.assertEqual(ReservationGroup.objects.get(order_number='SL-B').original_ordered_at,
                         dt.datetime(2026, 4, 6, 10, 30, tzinfo=TZ))
        self.assertIsNone(ReservationGroup.objects.get(order_number='SL-C').original_ordered_at)
        self.assertEqual(LogEntry.objects.filter(change_message__contains='批次補原始訂購日期').count(), 2)

    def test_apply_is_all_or_nothing_when_any_row_is_bad(self):
        response = self.apply(xlsx_file([['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05'], ['SL-NOPE', '2026-03-05']]))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(ReservationGroup.objects.filter(original_ordered_at__isnull=False).exists())

    def test_apply_rolls_back_when_a_write_fails_midway(self):
        from unittest import mock
        calls = {'n': 0}
        original_update = type(ReservationGroup.objects.all()).update

        def flaky(queryset, **kwargs):
            if 'original_ordered_at' in kwargs:
                calls['n'] += 1
                if calls['n'] == 2:
                    raise RuntimeError('boom')
            return original_update(queryset, **kwargs)

        with mock.patch.object(type(ReservationGroup.objects.all()), 'update', flaky):
            with self.assertRaises(RuntimeError):
                self.apply(xlsx_file([['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05'], ['SL-B', '2026-03-06']]))
        self.assertFalse(ReservationGroup.objects.filter(original_ordered_at__isnull=False).exists())
        self.assertEqual(LogEntry.objects.filter(change_message__contains='批次補原始訂購日期').count(), 0)

    def test_apply_requires_overwrite_confirmation(self):
        ReservationGroup.objects.filter(order_number='SL-A').update(original_ordered_at=taipei(2026, 1, 1, 0))
        rows = [['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05']]
        self.assertEqual(self.apply(csv_file(rows)).status_code, 409)
        self.assertEqual(ReservationGroup.objects.get(order_number='SL-A').original_ordered_at, taipei(2026, 1, 1, 0))
        self.assertEqual(self.apply(csv_file(rows), confirm_overwrite='true').status_code, 200)
        self.assertEqual(ReservationGroup.objects.get(order_number='SL-A').original_ordered_at, taipei(2026, 3, 5, 0))

    def test_apply_needs_explicit_confirm_flag(self):
        response = self.admin.post(f'{self.base}/order-date-backfill/apply/',
                                   {'file': csv_file([['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05']])}, format='multipart')
        self.assertEqual(response.status_code, 400)

    def test_future_date_and_missing_header_and_bad_file(self):
        future = (dt.date.today() + dt.timedelta(days=30)).isoformat()
        rows = self.preview(csv_file([['訂單編號', '原始訂購日期'], ['SL-A', future]])).json()['data']['rows']
        self.assertEqual(rows[0]['code'], 'future_date')
        response = self.preview(csv_file([['單號', '日期'], ['SL-A', '2026-03-05']]))
        self.assertEqual(response.status_code, 400)
        self.assertIn('訂單編號', response.json()['detail'])
        self.assertEqual(self.preview(SimpleUploadedFile('x.txt', b'abc')).status_code, 400)

    def test_tenant_isolation(self):
        from Client.models import Client
        other = Client.objects.create(name='Other', internal_code='elsewhere')
        foreign = ReservationGroup.objects.create(client=other, order_number='SL-FOREIGN')
        data = self.preview(csv_file([['訂單編號', '原始訂購日期'], ['SL-FOREIGN', '2026-03-05']])).json()['data']
        self.assertEqual(data['rows'][0]['code'], 'not_found')
        self.assertEqual(self.apply(csv_file([['訂單編號', '原始訂購日期'], ['SL-FOREIGN', '2026-03-05']])).status_code, 409)
        foreign.refresh_from_db()
        self.assertIsNone(foreign.original_ordered_at)
        # 同編號在兩個租戶：只動本租戶那張。
        twin = ReservationGroup.objects.create(client=other, order_number='SL-A')
        self.assertEqual(self.apply(csv_file([['訂單編號', '原始訂購日期'], ['SL-A', '2026-03-05']])).status_code, 200)
        twin.refresh_from_db()
        self.assertIsNone(twin.original_ordered_at)
        self.assertIsNotNone(ReservationGroup.objects.get(client=self.client_tenant, order_number='SL-A').original_ordered_at)

    def test_deleted_orders_are_not_found(self):
        ReservationGroup.all_objects.filter(order_number='SL-B').update(is_deleted=True)
        data = self.preview(csv_file([['訂單編號', '原始訂購日期'], ['SL-B', '2026-03-05']])).json()['data']
        self.assertEqual(data['rows'][0]['code'], 'not_found')

    def test_permissions(self):
        url = f'{self.base}/order-date-backfill/'
        member = APIClient()
        member.force_authenticate(self.user)
        for client in (member, APIClient()):
            self.assertIn(self.preview(csv_file([['訂單編號', '原始訂購日期']]), client).status_code, (401, 403))
            self.assertIn(client.get(url + 'template/').status_code, (401, 403))
        self.assertEqual(self.admin.get(url + 'template/').status_code, 200)
        # 租戶停用訂單匯入時，補日期入口一併關閉。
        from unittest import mock
        with mock.patch('API.order_date_backfill.order_import_enabled', return_value=False):
            self.assertEqual(self.preview(csv_file([['訂單編號', '原始訂購日期']])).status_code, 403)

    def test_template_download_is_a_valid_workbook(self):
        response = self.admin.get(f'{self.base}/order-date-backfill/template/')
        content = b''.join(response.streaming_content)
        sheet = load_workbook(io.BytesIO(content))['補原始訂購日期']
        self.assertEqual([cell.value for cell in sheet[1]], ['訂單編號', '原始訂購日期'])


class EffectiveDateTests(OriginalOrderDateBase):
    def test_effective_date_prefers_original_then_created(self):
        self.assertEqual(self.group.effective_ordered_at, self.group.created_at)
        self.group.original_ordered_at = taipei(2026, 3, 5)
        self.assertEqual(self.group.effective_ordered_at, taipei(2026, 3, 5))

    def test_range_filter_uses_coalesce_and_taipei_day_boundary(self):
        ReservationGroup.objects.filter(order_number='SL-A').update(original_ordered_at=dt.datetime(2026, 3, 31, 23, 59, tzinfo=TZ))
        ReservationGroup.objects.filter(order_number='SL-B').update(original_ordered_at=dt.datetime(2026, 4, 1, 0, 0, tzinfo=TZ))
        names = lambda a, b: set(effective_date_range(ReservationGroup.objects.all(), a, b).values_list('order_number', flat=True))
        self.assertEqual(names(dt.date(2026, 3, 31), dt.date(2026, 3, 31)), {'SL-A'})
        self.assertEqual(names(dt.date(2026, 4, 1), dt.date(2026, 4, 1)), {'SL-B'})
        # 沒補日期的 SL-C 仍以 created_at（2026-12-14）計。
        self.assertEqual(names(dt.date(2026, 12, 14), dt.date(2026, 12, 14)), {'SL-C'})

    def test_order_list_created_filter_uses_effective_date(self):
        ReservationGroup.objects.filter(order_number='SL-A').update(original_ordered_at=taipei(2026, 3, 5))
        response = self.admin.get(f'{self.base}/orders/', {'date_basis': 'created', 'start': '2026-03-01', 'end': '2026-03-31', 'page_size': 50})
        self.assertEqual(response.status_code, 200, response.content)
        numbers = [row['order_number'] for row in response.json()['data']['list']]
        self.assertEqual(numbers, ['SL-A'])

    def test_order_detail_shows_original_ordered_at(self):
        ReservationGroup.objects.filter(order_number='SL-A').update(original_ordered_at=taipei(2026, 3, 5))
        data = self.admin.get(f'{self.base}/orders/{self.group.pk}/').json()['data']
        self.assertTrue(data['original_ordered_at'].startswith('2026-03-05'))
        other = self.admin.get(f'{self.base}/orders/{self.orders["SL-B"].pk}/').json()['data']
        self.assertIsNone(other['original_ordered_at'])


class ReportTests(OriginalOrderDateBase):
    def setUp(self):
        super().setUp()
        ReservationGroup.objects.filter(order_number='SL-A').update(original_ordered_at=taipei(2026, 3, 5))  # 10000 元 2 人
        ReservationGroup.objects.filter(order_number='SL-B').update(original_ordered_at=taipei(2026, 3, 20))  # 5000 元 1 人
        # SL-C 沒補日期 → created_at 2026-12-14

    def monthly(self, **params):
        return self.admin.get(f'{self.base}/orders/monthly-report/', {'start': '2026-01-01', 'end': '2026-12-31', **params})

    def test_monthly_groups_by_effective_month_with_zero_months(self):
        response = self.monthly()
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        rows = {row['label']: row for row in data['rows']}
        self.assertEqual(len(rows), 12)
        self.assertEqual((rows['2026-03']['orders'], rows['2026-03']['participants'], rows['2026-03']['amount']), (2, 3, 15000))
        self.assertEqual((rows['2026-12']['orders'], rows['2026-12']['amount']), (1, 5000))
        self.assertEqual((rows['2026-04']['orders'], rows['2026-04']['amount']), (0, 0))
        self.assertEqual(data['totals'], {'orders': 3, 'participants': 4, 'amount': 20000})

    def test_daily_grouping_and_range_limits(self):
        data = self.monthly(granularity='day', start='2026-03-01', end='2026-03-31').json()['data']
        self.assertEqual(len(data['rows']), 31)
        by_day = {row['label']: row['orders'] for row in data['rows']}
        self.assertEqual((by_day['2026-03-05'], by_day['2026-03-20'], by_day['2026-03-06']), (1, 1, 0))
        self.assertEqual(self.monthly(granularity='day', start='2026-01-01', end='2027-06-01').status_code, 400)
        self.assertEqual(self.monthly(granularity='week').status_code, 400)
        self.assertEqual(self.monthly(start='2026-05-01', end='2026-04-01').status_code, 400)

    def test_cancelled_reservations_and_test_orders_are_excluded(self):
        Reservation.objects.filter(group__order_number='SL-B').update(status='cancelled')
        ReservationGroup.objects.filter(order_number='SL-C').update(is_test=True)
        data = self.monthly().json()['data']
        self.assertEqual(data['totals'], {'orders': 1, 'participants': 2, 'amount': 10000})
        with_test = self.monthly(include_test='1').json()['data']
        self.assertEqual(with_test['totals']['orders'], 2)

    def test_tenant_isolation_and_permission(self):
        from Client.models import Client
        other = Client.objects.create(name='Other', internal_code='elsewhere')
        foreign = ReservationGroup.objects.create(client=other, order_number='F')
        Reservation.objects.create(group=foreign, number_of_people=9, course_fee=99999, status='confirmed')
        self.assertEqual(self.monthly().json()['data']['totals']['amount'], 20000)
        member = APIClient()
        member.force_authenticate(self.user)
        self.assertEqual(member.get(f'{self.base}/orders/monthly-report/', {'start': '2026-01-01', 'end': '2026-12-31'}).status_code, 403)

    def test_monthly_xlsx_download(self):
        response = self.monthly(export='xlsx')
        self.assertEqual(response.status_code, 200)
        self.assertIn('spreadsheetml', response['Content-Type'])
        rows = list(load_workbook(io.BytesIO(response.content)).active.values)
        self.assertEqual(rows[0], ('月份', '訂單數', '訂課人數', '訂單金額'))
        self.assertIn(('2026-03', 2, 3, 15000), rows)
        self.assertEqual(rows[-1], ('合計', 3, 4, 20000))

    def test_report_query_count_does_not_grow_with_orders(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as small:
            self.monthly()
        for index in range(30):
            group = ReservationGroup.objects.create(client=self.client_tenant, order_number=f'X{index}')
            Reservation.objects.create(group=group, number_of_people=1, course_fee=100, status='confirmed')
        with CaptureQueriesContext(connection) as large:
            self.monthly()
        self.assertEqual(len(small), len(large))

    def export(self, **params):
        return self.admin.get(f'{self.base}/orders/export/', {'start': '2026-03-01', 'end': '2026-03-31', 'date_basis': 'created', **params})

    def test_export_created_basis_uses_effective_date_and_adds_amount_and_status(self):
        Payment.objects.create(reservation_group=self.orders['SL-A'], status='paid')
        response = self.export()
        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual(rows[0][-2:], ['訂單金額', '付款狀態'])
        self.assertTrue(rows[1][1].startswith('2026-03-05'))
        self.assertEqual({row[0] for row in rows[1:]}, {'SL-A', 'SL-B'})  # SL-C 補日期前後都不在 3 月
        self.assertEqual(rows[1][-2:], ['10000', '已付款'])

    def test_export_xlsx_format(self):
        response = self.export(export='xlsx')
        self.assertEqual(response.status_code, 200)
        self.assertIn('spreadsheetml', response['Content-Type'])
        sheet = load_workbook(io.BytesIO(response.content)).active
        header = [cell.value for cell in sheet[1]]
        self.assertEqual(header[-2:], ['訂單金額', '付款狀態'])
        self.assertEqual(self.export(export='pdf').status_code, 400)
