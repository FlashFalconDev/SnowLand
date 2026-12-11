"""對單工具（檢查哪些訂單還沒建立）— 唯讀 API。測試資料全為假資料。"""

import io
from datetime import date, datetime, time

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import Workbook
from rest_framework.test import APIClient

from Client.models import Client
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseTemplate, CourseType
from Resorts.models import Campus, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup
from booking.order_import.reconcile import name_key, order_key, parse_dates, is_legacy_number, DateProblem

D1, D2, D3 = date(2027, 1, 10), date(2027, 1, 11), date(2027, 1, 12)


def xlsx(rows, *, title='清單'):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    binary = io.BytesIO()
    workbook.save(binary)
    return binary.getvalue()


class ReconcileFixtures:
    url = '/api/admin/snowland/order-import/reconcile/'

    def setUp(self):
        self.tenant = Client.objects.create(name='測試學校', internal_code='snowland')
        self.resort = Resorts.objects.create(client=self.tenant, name='snow', display_name='測試雪場')
        self.campus = Campus.objects.create(client=self.tenant, name='測試校區', code='jp')
        self.campus.resorts.add(self.resort)
        category = CourseCategory.objects.create(client=self.tenant, name='單板')
        self.kind = CourseType.objects.create(category=category, name='私人課')
        self.template = CourseTemplate.objects.create(course_type=self.kind, name='上午', duration_hours=3, max_capacity=6)
        self.hq = self.api_for('reconcile-hq', 'hq_admin')

    def api_for(self, username, role, *, tenant=None, all_campuses=None, grants=None):
        user = User.objects.create_user(username)
        membership = TenantStaffMembership.objects.create(
            user=user, client=tenant or self.tenant, is_manager=True, role=role,
            all_campuses=(role == 'hq_admin') if all_campuses is None else all_campuses, admin_permissions=grants,
        )
        if tenant is None:
            membership.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(user)
        return api

    def order(self, name, days, *, source=None, legacy_number='', cancelled=(), archived=False, tenant=None,
              contact=True, payment_contact=None):
        group = ReservationGroup.objects.create(
            client=tenant or self.tenant, campus=self.campus, name=name, order_number=legacy_number,
            booking_contact={'name': name, 'phone': '0900-000-001', 'email': 'buyer@example.test'} if contact else {},
        )
        for day in days:
            reservation = Reservation.objects.create(
                group=group, resort=self.resort, course_template=self.template, course_type=self.kind,
                number_of_people=1, status='cancelled' if day in cancelled else 'created',
            )
            Booking.objects.create(reservation=reservation, date=day, start_time=time(9), end_time=time(12))
        data = {}
        if source is not None:
            data.update(source_order_number=source, import_source='內部導入')
        if payment_contact:
            data['contact'] = {'name': payment_contact}
        if data:
            Payment.objects.create(reservation_group=group, status='paid', DataJSON=data)
        if archived:
            ReservationGroup.all_objects.filter(pk=group.pk).update(is_deleted=True, deleted_at=timezone.now())
            Payment.all_objects.filter(reservation_group=group).update(is_deleted=True, deleted_at=timezone.now())
        return group

    def check(self, *, text=None, content=None, filename='list.xlsx', api=None, url=None, **options):
        body = {**options}
        if content is not None:
            body['file'] = SimpleUploadedFile(filename, content)
            return (api or self.hq).post(url or self.url, body, format='multipart')
        body['text'] = text
        return (api or self.hq).post(url or self.url, body, format='json')

    def result(self, **kwargs):
        response = self.check(**kwargs)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', response))
        return response.data['data']

    def by_row(self, data):
        return {item['row_number']: item for item in data['results']}


class ReconcileNormalizationTests(TestCase):
    def test_order_key_and_name_normalisation(self):
        self.assertEqual(order_key(260704066.0), '260704066')
        self.assertEqual(order_key(' ＡＢ-12 '), 'AB-12')
        self.assertNotEqual(order_key('ab-12'), order_key('AB-12'))  # 大小寫保留，與 already_imported 一致
        self.assertEqual(name_key(' 王　小・明 '), name_key('王小明'))
        self.assertEqual(name_key('Amy．Chen'), name_key('amy chen'))

    def test_date_formats(self):
        self.assertEqual(parse_dates('2027/01/10'), {D1})
        self.assertEqual(parse_dates('2027-1-11 09:00'), {D2})
        self.assertEqual(parse_dates('2027年1月12日（二）'), {D3})
        self.assertEqual(parse_dates('1/10、1/11', year=2027), {D1, D2})
        self.assertEqual(parse_dates(datetime(2027, 1, 10, 9)), {D1})
        self.assertEqual(parse_dates('46397'), {D1})  # Excel serial
        with self.assertRaisesMessage(DateProblem, 'year_required'):
            parse_dates('1/10')
        with self.assertRaises(DateProblem):
            parse_dates('下週')
        with self.assertRaises(DateProblem):
            parse_dates('2027/02/30')


class ReconcileGradeTests(ReconcileFixtures, TestCase):
    def test_every_grade_from_pasted_text(self):
        confirmed = self.order('甲客人', [D1, D2], source='A-001')
        changed = self.order('乙客人', [D1], source='A-002')
        likely = self.order('丙客人', [D3])
        self.order('丁客人', [D1])
        self.order('丁客人', [D1])
        self.order('戊客人', [date(2027, 2, 1)])
        text = '\n'.join([
            '訂單編號\t訂購人\t上課日期',
            'A-001\t甲 客人\t2027/01/10',
            'A-001\t甲客人\t2027/01/11',
            'A-002\t乙客人\t2027/01/12',
            '\t丙客人\t2027/01/12',
            '\t丁客人\t2027/01/10',
            '\t戊客人\t2027/01/10',
            'Z-999\t己客人\t2027/01/10',
        ])
        data = self.result(text=text)
        rows = self.by_row(data)
        self.assertEqual(rows[2]['grade'], 'confirmed')
        self.assertEqual(rows[2]['row_numbers'], [2, 3])
        self.assertEqual(rows[2]['dates'], ['2027-01-10', '2027-01-11'])
        order = rows[2]['orders'][0]
        self.assertEqual(order['id'], confirmed.pk)
        self.assertEqual(order['display_number'], f'{confirmed.created_at:%Y%m%d}-{confirmed.pk:04d}')
        self.assertEqual(order['order_number'], confirmed.order_number)
        self.assertEqual(order['campus'], '測試校區')
        self.assertEqual(order['source_numbers'], ['A-001'])
        self.assertEqual(rows[4]['grade'], 'key_mismatch')
        self.assertEqual(rows[4]['orders'][0]['id'], changed.pk)
        self.assertIn('2027-01-12', rows[4]['note'])
        self.assertEqual(rows[5]['grade'], 'likely_created')
        self.assertEqual(rows[5]['orders'][0]['id'], likely.pk)
        self.assertEqual(rows[6]['grade'], 'needs_review')
        self.assertEqual(len(rows[6]['orders']), 2)
        self.assertEqual(rows[7]['grade'], 'name_only')
        self.assertEqual(rows[8]['grade'], 'missing')
        self.assertEqual(rows[8]['orders'], [])
        self.assertEqual(data['summary']['grades']['missing'], 1)
        self.assertEqual(data['summary']['orders'], 6)
        self.assertEqual(data['summary']['rows'], 7)
        self.assertEqual(data['used_columns'], {'key': 0, 'name': 1, 'date': 2})

    def test_key_match_with_different_name(self):
        self.order('真名', [D1], source='K-1')
        rows = self.by_row(self.result(text='單號,姓名\nK-1,別名'))
        self.assertEqual(rows[2]['grade'], 'key_mismatch')
        self.assertIn('姓名不同', rows[2]['note'])

    def test_partial_dates_need_review(self):
        self.order('部分客', [D1])
        rows = self.by_row(self.result(text='姓名,日期\n部分客,2027/01/10\n部分客,2027/01/11'))
        self.assertEqual(rows[2]['grade'], 'needs_review')
        self.assertIn('2027-01-11', rows[2]['note'])

    def test_archived_only_and_all_cancelled(self):
        self.order('封存客', [D1], source='OLD-1', archived=True)
        self.order('封存名', [D2], archived=True)
        cancelled = self.order('取消客', [D3], source='C-1', cancelled=[D3])
        cancelled_by_name = self.order('全取消', [D1, D2], cancelled=[D1, D2])
        text = '單號\t姓名\t日期\nOLD-1\t封存客\t2027/01/10\n\t封存名\t2027/01/11\nC-1\t取消客\t2027/01/12\n\t全取消\t2027/01/10'
        rows = self.by_row(self.result(text=text))
        self.assertEqual(rows[2]['grade'], 'archived_only')
        self.assertTrue(rows[2]['orders'][0]['archived'])
        self.assertEqual(rows[3]['grade'], 'archived_only')
        self.assertEqual(rows[4]['grade'], 'confirmed')
        self.assertEqual(rows[4]['flags'], ['cancelled'])
        self.assertEqual(rows[4]['orders'][0]['id'], cancelled.pk)
        self.assertEqual(rows[4]['orders'][0]['status_label'], '已建立（已取消）')
        self.assertEqual(rows[5]['grade'], 'likely_created')
        self.assertEqual(rows[5]['flags'], ['cancelled'])
        self.assertEqual(rows[5]['orders'][0]['id'], cancelled_by_name.pk)

    def test_legacy_order_number_and_payment_contact_name(self):
        legacy = self.order('', [D1], legacy_number='2627-066', contact=False, payment_contact='舊系統客')
        rows = self.by_row(self.result(text='舊單號,訂購人名,課程日期\n2627-066,舊系統客,2027/01/10\n,舊系統客,2027/01/10'))
        self.assertEqual(rows[2]['grade'], 'confirmed')
        self.assertEqual(rows[2]['orders'][0]['id'], legacy.pk)
        # 同一張單已被第 2 列用單號確定，第 3 列只靠姓名對到同一張 → 需人工確認。
        self.assertEqual(rows[3]['grade'], 'needs_review')
        self.assertIn('同時被檔案第 2、3 列對到', rows[3]['note'])

    def test_same_name_order_with_other_old_number_is_not_likely(self):
        # 審查必修 1-1：家長用同一個名字分開下兩張單，只匯入了 A-001。
        self.order('王小明', [D1], source='A-001')
        self.order('李大同', [D1], source='B-001')
        self.order('陳舊單', [D1], legacy_number='2627-100')
        text = '單號,姓名,日期\nA-001,王小明,2027/01/10\nA-002,王小明,2027/01/10\nB-002,李大同,2027/01/10\n2627-101,陳舊單,2027/01/10'
        rows = self.by_row(self.result(text=text))
        self.assertEqual(rows[2]['grade'], 'confirmed')
        self.assertEqual(rows[3]['grade'], 'needs_review')
        # 只有這一筆指到 B-001 的單（沒有被別列確定），仍不可算「可能已建立」。
        self.assertEqual(rows[4]['grade'], 'needs_review')
        self.assertIn('已有別的舊單號（B-001）', rows[4]['note'])
        self.assertEqual(rows[5]['grade'], 'needs_review')
        self.assertIn('已有別的舊單號（2627-100）', rows[5]['note'])

    def test_one_system_order_cannot_cover_two_file_orders_by_name(self):
        # 審查必修 1-2：系統只有一張王小明 1/10，檔案有兩張單。
        only = self.order('王小明', [D1])
        data = self.result(text='單號,姓名,日期\nX-1,王小明,2027/01/10\nX-2,王小明,2027/01/10')
        rows = self.by_row(data)
        for row in (2, 3):
            self.assertEqual(rows[row]['grade'], 'needs_review')
            self.assertEqual(rows[row]['orders'][0]['id'], only.pk)
            self.assertIn('同時被檔案第 2、3 列對到', rows[row]['note'])
        self.assertEqual(data['summary']['grades']['likely_created'], 0)
        self.assertEqual(data['summary']['grades']['needs_review'], 2)

    def test_same_name_same_day_twice_without_old_number(self):
        # 審查必修 1-3：沒有單號欄時，同名同日兩列可能是兩張單，不可併成一筆就判定已建立。
        self.order('王小明', [D1])
        self.order('每日客', [D1, D2])
        text = '姓名,日期\n王小明,2027/01/10\n王小明,2027/01/10\n每日客,2027/01/10\n每日客,2027/01/11'
        rows = self.by_row(self.result(text=text))
        self.assertEqual(rows[2]['grade'], 'needs_review')
        self.assertEqual(rows[2]['row_numbers'], [2, 3])
        self.assertIn('2027-01-10 出現不只一次', rows[2]['note'])
        self.assertEqual(rows[4]['grade'], 'likely_created')  # 每天一列（不同日）仍照常合併判定

    def test_full_width_numbers_saved_in_system(self):
        # 建議 1：匯入時存的是全形單號，對單檔寫半形也要對得到（大小寫仍區分）。
        full = self.order('全形客', [D1], source='Ａ－００１')
        legacy = self.order('全形舊', [D1], legacy_number='ＬＧ－７')
        rows = self.by_row(self.result(text='單號,姓名,日期\nA-001,全形客,2027/01/10\nLG-7,全形舊,2027/01/10\na-001,全形客,2027/01/10'))
        self.assertEqual(rows[2]['grade'], 'confirmed')
        self.assertEqual(rows[2]['orders'][0]['id'], full.pk)
        self.assertEqual(rows[3]['grade'], 'confirmed')
        self.assertEqual(rows[3]['orders'][0]['id'], legacy.pk)
        self.assertNotEqual(rows[4]['grade'], 'confirmed')

    def test_case_sensitive_key_like_import(self):
        self.order('大小寫', [D1], source='ab-1')
        rows = self.by_row(self.result(text='訂單編號\nAB-1\nab-1'))
        self.assertEqual(rows[2]['grade'], 'missing')
        self.assertEqual(rows[3]['grade'], 'confirmed')

    def test_single_pasted_column_is_order_numbers(self):
        self.order('一欄', [D1], source='S-1')
        data = self.result(text='S-1\nS-2\n')
        self.assertEqual([item['grade'] for item in data['results']], ['confirmed', 'missing'])
        self.assertIsNone(data['header_row'])

    def test_system_only_list_within_file_dates(self):
        listed = self.order('列出', [D1], source='L-1')
        unlisted = self.order('漏列', [D2], source='L-2')
        self.order('範圍外', [date(2027, 3, 1)], source='L-3')
        self.order('沒有單號', [D2])
        self.order('封存', [D2], source='L-4', archived=True)
        data = self.result(text='單號,日期\nL-1,2027/01/10\nX-1,2027/01/12')
        self.assertEqual([order['id'] for order in data['system_only']], [unlisted.pk])
        self.assertEqual(data['date_range'], ['2027-01-10', '2027-01-12'])
        self.assertNotIn(listed.pk, [order['id'] for order in data['system_only']])

    def test_system_only_includes_legacy_order_numbers(self):
        # 建議 2：import_snowland_orders 建的單只有 legacy order_number，也要列入「系統有、檔案沒有」。
        legacy = self.order('舊指令單', [D2], legacy_number='2627-070')
        listed_legacy = self.order('舊指令列出', [D1], legacy_number='2627-071')
        self.order('舊範圍外', [date(2027, 3, 1)], legacy_number='2627-072')
        self.order('舊封存', [D2], legacy_number='2627-073', archived=True)
        system = self.order('系統單', [D2])
        self.assertRegex(system.order_number, r'^SL-\d{8}-\d{6}$')
        data = self.result(text='單號,日期\n2627-071,2027/01/10\nX-1,2027/01/12')
        self.assertEqual([order['id'] for order in data['system_only']], [legacy.pk])
        self.assertNotIn(listed_legacy.pk, [order['id'] for order in data['system_only']])

    def test_system_number_with_seven_digit_id_is_not_legacy(self):
        # 審查第 2 輪建議 1：id 超過 999999 時系統單號是 7 位數，不能被當成 legacy 舊單號。
        self.assertFalse(is_legacy_number('SL-20270110-1234567'))
        self.assertFalse(is_legacy_number('SL-20270110-000123'))
        self.assertTrue(is_legacy_number('SL-20270110-12345'))
        big = self.order('大編號系統單', [D2])
        ReservationGroup.objects.filter(pk=big.pk).update(order_number='SL-20270111-1234567')
        legacy = self.order('舊指令單', [D2], legacy_number='2627-080')
        data = self.result(text='單號,日期\nX-1,2027/01/10\nX-2,2027/01/12')
        self.assertEqual([order['id'] for order in data['system_only']], [legacy.pk])

    def test_cross_tenant_orders_are_invisible(self):
        other = Client.objects.create(name='其他學校', internal_code='other')
        self.order('外校客', [D1], source='T-1', tenant=other)
        rows = self.by_row(self.result(text='單號,姓名,日期\nT-1,外校客,2027/01/10'))
        self.assertEqual(rows[2]['grade'], 'missing')
        self.assertEqual(self.result(text='單號,日期\nQ-1,2027/01/10')['system_only'], [])


class ReconcileInputTests(ReconcileFixtures, TestCase):
    def test_xlsx_one_row_per_day_with_template_rows(self):
        group = self.order('檔案客', [D1, D2, D3], source='X-1')
        content = xlsx([
            ['訂單匯入清單'],
            ['是否範例', '匯入訂單編號', '聯絡人姓名', '上課日期'],
            ['說明列'],
            ['範例', 'EX-1', '範例客', datetime(2027, 1, 1)],
            [None, 'X-1', '檔案客', datetime(2027, 1, 10)],
            [None, 'X-1', None, datetime(2027, 1, 11)],
            [],
            [None, 'X-1', None, 46399],
        ])
        data = self.result(content=content)
        self.assertEqual(data['header_row'], 2)
        self.assertEqual(len(data['results']), 1)
        item = data['results'][0]
        self.assertEqual(item['grade'], 'confirmed')
        self.assertEqual(item['row_numbers'], [5, 6, 8])
        self.assertEqual(item['orders'][0]['id'], group.pk)

    def test_csv_upload_and_formula_cells(self):
        self.order('CSV客', [D1], source='C-9')
        data = self.result(content='﻿訂單編號,訂購人姓名,日期\nC-9,CSV客,2027-01-10\n=1+1,公式客,2027-01-10\n'.encode('utf-8'),
                           filename='list.csv')
        rows = self.by_row(data)
        self.assertEqual(rows[2]['grade'], 'confirmed')
        self.assertEqual(rows[3]['grade'], 'invalid')
        content = xlsx([['訂單編號', '姓名'], ['=A1', '公式客']])
        self.assertEqual(self.result(content=content)['results'][0]['grade'], 'invalid')

    def test_cp950_csv(self):
        self.order('舊編碼', [D1], source='B-5')
        data = self.result(content='訂單編號,姓名\r\nB-5,舊編碼\r\n'.encode('cp950'), filename='list.csv')
        self.assertEqual(data['results'][0]['grade'], 'confirmed')

    def test_header_errors_and_column_picker(self):
        response = self.check(text='甲\t乙\nA-1\t某人')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'columns_required')
        self.assertEqual(response.data['columns'], ['第 1 欄', '第 2 欄'])
        response = self.check(text='日期\n2027/01/10')
        self.assertEqual(response.data['code'], 'columns_required')
        self.order('某人', [D1], source='A-1')
        data = self.result(text='甲\t乙\nA-1\t某人', columns={'key': 0, 'name': 1, 'date': None})
        rows = self.by_row(data)
        self.assertEqual(rows[1]['grade'], 'missing')  # 沒有表頭時第一列也是資料
        self.assertEqual(rows[2]['grade'], 'confirmed')
        self.assertEqual(self.check(text='a\nb', columns={'key': 5}).data['code'], 'invalid_columns')
        self.assertEqual(self.check(text='a', columns={'oops': 1}).status_code, 400)
        multipart = self.hq.post(self.url, {'text': '單號\nA-1', 'columns': '{"key": 0}'}, format='multipart')
        self.assertEqual(multipart.status_code, 200, multipart.data)

    def test_year_and_bad_dates(self):
        self.order('短日期', [D1])
        response = self.check(text='姓名,日期\n短日期,1/10')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'year_required')
        self.assertEqual(self.result(text='姓名,日期\n短日期,1/10', year=2027)['results'][0]['grade'], 'likely_created')
        self.assertEqual(self.check(text='姓名\n某', year=1999).status_code, 400)
        rows = self.by_row(self.result(text='姓名,日期\n壞日期,下週'))
        self.assertEqual(rows[2]['grade'], 'invalid')

    def test_input_validation_and_limits(self):
        self.assertEqual(self.check(text='').status_code, 400)
        self.assertEqual(self.hq.post(self.url, {}, format='json').status_code, 400)
        both = self.hq.post(self.url, {'text': 'A', 'file': SimpleUploadedFile('a.csv', b'A')}, format='multipart')
        self.assertEqual(both.status_code, 400)
        self.assertEqual(self.check(content=b'abc', filename='list.txt').data['code'], 'unsupported_file')
        self.assertEqual(self.check(content=b'not a zip', filename='list.xlsx').data['code'], 'invalid_xlsx')
        too_many = '單號\n' + '\n'.join(f'N-{index}' for index in range(5001))
        self.assertEqual(self.check(text=too_many).data['code'], 'too_many_rows')


class ReconcileAccessTests(ReconcileFixtures, TestCase):
    def test_only_headquarters_with_import_permission(self):
        campus = self.api_for('campus-manager', 'campus_manager', all_campuses=False)
        principal = self.api_for('campus-principal', 'campus_principal', all_campuses=False)
        limited = self.api_for('limited-hq', 'hq_admin', all_campuses=False)
        reader = self.api_for('reader-hq', 'hq_admin', grants=['order_view'])
        for api in (campus, principal, limited, reader):
            self.assertEqual(self.check(text='單號\nA-1', api=api).status_code, 403)
        other = Client.objects.create(name='其他學校', internal_code='other')
        outsider = self.api_for('other-hq', 'hq_admin', tenant=other)
        self.assertEqual(self.check(text='單號\nA-1', api=outsider).status_code, 403)
        self.assertEqual(APIClient().post(self.url, {'text': 'A'}, format='json').status_code in (401, 403), True)

    def test_read_only(self):
        self.order('唯讀', [D1], source='R-1')
        counts = (ReservationGroup.all_objects.count(), Payment.all_objects.count(), Booking.all_objects.count())
        with CaptureQueriesContext(connection) as queries:
            self.result(text='單號,姓名,日期\nR-1,唯讀,2027/01/10\n,新客,2027/01/11')
        writes = [query['sql'] for query in queries.captured_queries
                  if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(writes, [])
        self.assertEqual(counts, (ReservationGroup.all_objects.count(), Payment.all_objects.count(), Booking.all_objects.count()))

    def test_query_count_does_not_grow_with_rows(self):
        for index in range(3):
            self.order(f'客{index}', [D1], source=f'P-{index}')

        def count(lines):
            text = '單號,姓名,日期\n' + '\n'.join(lines)
            with CaptureQueriesContext(connection) as queries:
                self.result(text=text)
            return len(queries.captured_queries)

        small = count(['P-0,客0,2027/01/10'])
        large = count([f'P-{index % 3},客{index % 3},2027/01/10' for index in range(3)]
                      + [f'N-{index},新客{index},2027/01/1{index % 3}' for index in range(300)])
        self.assertEqual(small, large)
        self.assertLessEqual(large, 30)
