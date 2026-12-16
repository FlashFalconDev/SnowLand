import io
from datetime import date, datetime, time, timedelta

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
from Coursekit.models import CourseCategory, CourseType
from Resorts.models import Campus, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup

from .bank_reconcile import extract_tails, parse_amount, parse_bank_date

URL = '/api/admin/snowland/payments/bank-reconcile/preview/'
BANK_DAY = date(2026, 12, 10)


def csv_file(rows, header=('交易日期', '摘要', '提款', '存入', '餘額', '備註'), name='bank.csv', prefix=()):
    lines = [','.join(f'"{value}"' for value in row) for row in (*prefix, header, *rows)]
    return SimpleUploadedFile(name, ('\n'.join(lines) + '\n').encode('utf-8-sig'), content_type='text/csv')


def xlsx_file(rows, header=('交易日期', '存入金額', '對方帳號')):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(list(header))
    for row in rows:
        sheet.append(list(row))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return SimpleUploadedFile('bank.xlsx', buffer.getvalue(),
                              content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


class BankValueParsingTests(TestCase):
    def test_dates(self):
        cases = [
            ('2026/12/10', BANK_DAY), ('2026-12-10', BANK_DAY), ('115/12/10', BANK_DAY), ('115.12.10', BANK_DAY),
            ('1151210', BANK_DAY), ('20261210', BANK_DAY), ('2026/12/10 13:45:00', BANK_DAY),
            ('２０２６／１２／１０', BANK_DAY), (46366, BANK_DAY), ('46366', BANK_DAY),
            (datetime(2026, 12, 10, 9, 30), BANK_DAY), (BANK_DAY, BANK_DAY),
            ('2026/02/30', None), ('', None), ('abc', None), (12, None),
            # Numeric xlsx cells: YYYYMMDD / ROC YYYMMDD, without clashing with 5-digit Excel serials.
            (20261210, BANK_DAY), (1151210, BANK_DAY), (20261210.0, BANK_DAY), (46366.0, BANK_DAY),
            (12345678, None), (46366.5, BANK_DAY), (123456, None),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(parse_bank_date(value), expected)

    def test_amounts(self):
        cases = [('12,000', 12000), ('NT$12,000', 12000), ('１２，０００', 12000), ('$ 3,500.00', 3500),
                 ('(500)', -500), ('-500', -500), (8800, 8800), (8800.0, 8800), ('', None), ('-', None), ('abc', None)]
        for value, expected in cases:
            with self.subTest(value=value):
                result = parse_amount(value)
                self.assertEqual(result if result is None else int(result), expected)

    def test_tails_only_take_last_five_of_long_digit_runs(self):
        self.assertEqual(extract_tails(['跨行轉入 0001234567890']), ['67890'])
        self.assertEqual(extract_tails(['帳號 82200 0123 王小明', '1234']), ['82200', '00123'])
        self.assertEqual(extract_tails(['＊＊＊９８７６５']), ['98765'])
        self.assertEqual(extract_tails(['abc 1234']), [])

    def test_tails_skip_dates_in_memo(self):
        self.assertEqual(extract_tails(['現金存入 20261210']), [])
        self.assertEqual(extract_tails(['1151210 轉入 0001234567890']), ['67890'])
        self.assertEqual(extract_tails(['存入日 2026-12-10']), [])
        self.assertEqual(extract_tails(['帳號 12345678']), ['45678'], 'not a valid date, still an account run')


class BankReconcileApiTests(TestCase):
    def setUp(self):
        self.tenant = Client.objects.create(name='SnowLand', internal_code='snowland')
        self.other_tenant = Client.objects.create(name='OtherSchool', internal_code='other')
        self.resort = Resorts.objects.create(client=self.tenant, name='resort-test', display_name='測試雪場')
        self.campus = Campus.objects.create(client=self.tenant, name='測試校區', code='testcampus')
        self.campus.resorts.add(self.resort)
        category = CourseCategory.objects.create(client=self.tenant, name='單板')
        self.course_type = CourseType.objects.create(category=category, name='初階')
        self.hq = self.actor('bank-hq', role='hq_admin')

    def actor(self, username, *, role, permissions=None, tenant=None, all_campuses=None):
        user = User.objects.create_user(username, email=f'{username}@example.test')
        membership = TenantStaffMembership.objects.create(
            client=tenant or self.tenant, user=user, is_manager=True, role=role, admin_permissions=permissions,
            all_campuses=(role == 'hq_admin') if all_campuses is None else all_campuses,
        )
        if not membership.all_campuses and (tenant or self.tenant) == self.tenant:
            membership.campuses.add(self.campus)
        api = APIClient()
        api.force_authenticate(user)
        return api

    def order(self, amount, *, tenant=None, tail=None, status='pending', posted=None, created=BANK_DAY,
              lesson=None, method='TT', currency=None, is_test=False):
        tenant = tenant or self.tenant
        group = ReservationGroup.objects.create(
            client=tenant, campus=self.campus if tenant == self.tenant else None,
            booking_contact={'name': '測試客人', 'phone': '0900-000-001', 'email': 'guest@example.test'},
        )
        updates = {'created_at': timezone.make_aware(datetime.combine(created, time(10)))}
        if is_test:
            updates['is_test'] = True
        if currency:
            updates['currency_snapshot'] = {'currency': currency, 'base_currency': 'TWD', 'rate': '4.80000000',
                                            'locked_at': None, 'bank_info': {}}
        ReservationGroup.objects.filter(pk=group.pk).update(**updates)
        group.refresh_from_db()
        reservation = Reservation.objects.create(group=group, resort=self.resort, course_type=self.course_type,
                                                 status='confirmed', number_of_people=1, course_fee=amount)
        Booking.objects.create(reservation=reservation, course_type='單板', course_name='初階',
                               date=lesson or created + timedelta(days=20), start_time=time(9), end_time=time(11))
        payment = Payment.objects.create(reservation_group=group, status=status, payment_method=method,
                                         bank_account=tail, bank_posted_date=posted)
        return group, payment

    def post(self, upload, api=None, **data):
        return (api or self.hq).post(URL, {'file': upload, **data}, format='multipart')

    def preview(self, rows, **kwargs):
        response = self.post(csv_file(rows), **kwargs)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', response.content))
        return response.data['data']

    @staticmethod
    def row(day='2026/12/10', amount='12,000', memo='跨行轉入 00012345678', withdraw=''):
        return (day, memo, withdraw, amount, '999,999', '')

    def by_row(self, data):
        return {row['row_number']: row for row in data['rows']}

    def test_t1_tail_amount_and_blank_date_suggests_paid_and_date(self):
        group, payment = self.order(12000, tail='45678')
        data = self.preview([self.row()])
        row = data['rows'][0]
        self.assertTrue(data['read_only'])
        self.assertEqual((row['tier'], row['row_number'], row['amount'], row['tails']), ('T1', 2, 12000, ['45678']))
        match = row['matches'][0]
        self.assertEqual((match['order_id'], match['payment_id'], match['expected_amount']), (group.pk, payment.pk, 12000))
        self.assertEqual(match['changes'], [
            {'field': 'status', 'old': 'pending', 'new': 'paid'},
            {'field': 'bank_posted_date', 'old': None, 'new': '2026-12-10'},
        ])
        self.assertFalse(match['suggest_only'])
        self.assertEqual(data['summary']['tiers']['T1'], 1)

    def test_transfer_report_still_matches_after_newer_gateway_row(self):
        group, payment = self.order(12000, tail='45678')
        Payment.objects.create(reservation_group=group, status='paid', payment_method='newebpay')
        row = self.preview([self.row()])['rows'][0]
        self.assertEqual(row['tier'], 'T1')
        self.assertEqual(row['matches'][0]['payment_id'], payment.pk)

    def test_t1_same_date_on_paid_order_needs_no_change(self):
        self.order(12000, tail='45678', status='paid', posted=BANK_DAY)
        match = self.preview([self.row()])['rows'][0]['matches'][0]
        self.assertEqual((match['tier'], match['changes'], match['flags']), ('T1', [], []))

    def test_t2_tail_and_amount_with_different_date_suggests_date_correction(self):
        _, payment = self.order(12000, tail='45678', posted=BANK_DAY - timedelta(days=5))
        match = self.preview([self.row()])['rows'][0]['matches'][0]
        self.assertEqual(match['tier'], 'T2')
        self.assertIn({'field': 'bank_posted_date', 'old': '2026-12-05', 'new': '2026-12-10'}, match['changes'])

    def test_paid_with_different_date_is_flagged_and_never_overwritten(self):
        self.order(12000, tail='45678', status='paid', posted=BANK_DAY - timedelta(days=5))
        match = self.preview([self.row()])['rows'][0]['matches'][0]
        self.assertEqual(match['tier'], 'T2')
        self.assertIn('paid_date_differs', match['flags'])
        self.assertTrue(match['suggest_only'])
        self.assertEqual(match['changes'], [])

    def test_t3_amount_and_date_suggests_tail_old_to_new(self):
        self.order(12000, tail='11111', posted=BANK_DAY - timedelta(days=1))
        match = self.preview([self.row()])['rows'][0]['matches'][0]
        self.assertEqual(match['tier'], 'T3')
        self.assertIn({'field': 'bank_account', 'old': '11111', 'new': '45678'}, match['changes'])
        self.assertTrue(match['suggest_only'], 'T3 has only amount + date evidence')

    def test_t4_amount_only_is_suggestion(self):
        self.order(12000, created=BANK_DAY - timedelta(days=2))
        row = self.preview([self.row(memo='現金存入')])['rows'][0]
        self.assertEqual(row['tier'], 'T4')
        self.assertTrue(row['matches'][0]['suggest_only'])

    def test_tolerance_controls_t3(self):
        self.order(12000, tail='11111', posted=BANK_DAY - timedelta(days=5), created=BANK_DAY - timedelta(days=90),
                   lesson=BANK_DAY - timedelta(days=30))
        self.assertEqual(self.preview([self.row()])['rows'][0]['tier'], 'unmatched')
        self.assertEqual(self.preview([self.row()], tolerance_days='5')['rows'][0]['tier'], 'T3')

    def test_unmatched_bank_rows_and_unposted_orders(self):
        _, unpaid = self.order(5000, created=BANK_DAY - timedelta(days=1))
        _, paid_blank = self.order(6000, status='paid', created=BANK_DAY)
        self.order(7000, status='paid', posted=BANK_DAY)
        data = self.preview([self.row(amount='3,210', memo='不明款項')])
        self.assertEqual((data['rows'][0]['tier'], data['rows'][0]['matches']), ('unmatched', []))
        self.assertEqual(data['summary']['tiers']['unmatched'], 1)
        listed = {item['payment_id']: item['reason'] for item in data['unposted']}
        self.assertEqual(set(listed), {unpaid.pk, paid_blank.pk})
        self.assertEqual(listed[paid_blank.pk], '已付款但沒有入帳日')

    def test_withdrawals_fees_and_non_positive_rows_are_skipped_and_counted(self):
        self.order(12000, tail='45678')
        data = self.preview([
            self.row(amount='', withdraw='2,000', memo='提款'),
            self.row(amount='15', memo='跨行手續費'),
            self.row(amount='0'),
            self.row(amount='-300'),
            self.row(day='not-a-date'),
            self.row(),
        ])
        self.assertEqual(data['summary']['bank_rows'], 1)
        skipped = data['summary']['skipped']
        self.assertEqual((skipped['withdrawal'], skipped['fee'], skipped['non_positive'], skipped['invalid_date']),
                         (2, 1, 1, 1))
        self.assertEqual(data['rows'][0]['row_number'], 7)

    def test_single_amount_column_with_direction_column_skips_outgoing(self):
        self.order(12000, tail='45678')
        upload = csv_file([('2026/12/10', '12,000', '借', '轉出 00012345678'),
                           ('2026/12/10', '12,000', '貸', '轉入 00012345678')],
                          header=('交易日期', '金額', '借貸別', '備註'))
        response = self.post(upload)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual((data['summary']['bank_rows'], data['summary']['skipped']['withdrawal']), (1, 1))
        self.assertEqual((data['rows'][0]['row_number'], data['rows'][0]['tier']), (3, 'T1'))

    def test_roc_dates_full_width_amounts_and_title_rows(self):
        self.order(12000, tail='45678', posted=BANK_DAY)
        upload = csv_file([self.row(day='115/12/10', amount='ＮＴ＄１２，０００')],
                          prefix=(('某某銀行 存款往來明細',), ('查詢期間', '115/12/01-115/12/31')))
        response = self.post(upload)
        self.assertEqual(response.status_code, 200, response.data)
        row = response.data['data']['rows'][0]
        self.assertEqual((row['bank_date'], row['amount'], row['tier'], row['row_number']), ('2026-12-10', 12000, 'T1', 4))

    def test_xlsx_excel_serial_and_datetime_cells(self):
        self.order(8800, tail='13579', posted=BANK_DAY)
        upload = xlsx_file([(46366, 8800, '0099913579'), (datetime(2026, 12, 10, 14, 0), '8,800', '0099913579')])
        response = self.post(upload)
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data['data']['rows']
        self.assertEqual([(row['bank_date'], row['tier']) for row in rows], [('2026-12-10', 'T1')] * 2)

    def test_xlsx_numeric_yyyymmdd_and_roc_dates(self):
        self.order(8800, tail='13579', posted=BANK_DAY)
        response = self.post(xlsx_file([(20261210, 8800, '0099913579'), (1151210, 8800, '0099913579')]))
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['summary']['skipped']['invalid_date'], 0)
        self.assertEqual([row['bank_date'] for row in data['rows']], ['2026-12-10'] * 2)
        self.assertEqual(response.data['data']['columns']['memo'], ['對方帳號'])

    def test_one_bank_row_matching_several_orders_is_flagged(self):
        self.order(9000, created=BANK_DAY)
        self.order(9000, created=BANK_DAY - timedelta(days=1))
        row = self.preview([self.row(amount='9,000', memo='現金存入')])['rows'][0]
        self.assertEqual((row['tier'], row['match_total'], len(row['matches'])), ('T4', 2, 2))
        self.assertIn('multi_order', row['flags'])

    def test_t3_with_other_same_amount_orders_keeps_all_and_flags_conflict(self):
        _, paid = self.order(9000, status='paid', posted=BANK_DAY)
        _, pending = self.order(9000, created=BANK_DAY - timedelta(days=1))
        row = self.preview([self.row(amount='9,000', memo='跨行轉入 00000065432')])['rows'][0]
        self.assertEqual(row['tier'], 'T3')
        self.assertEqual([(m['tier'], m['payment_id']) for m in row['matches']], [('T3', paid.pk), ('T4', pending.pk)])
        self.assertEqual(row['match_total'], 2)
        self.assertIn('multi_order', row['flags'])
        self.assertTrue(all(m['suggest_only'] for m in row['matches']))

    def test_date_in_memo_is_not_a_tail_match(self):
        self.order(12000, tail='61210')
        row = self.preview([self.row(memo='現金存入 20261210')])['rows'][0]
        self.assertEqual(row['tails'], [])
        self.assertEqual(row['tier'], 'T4')
        self.assertTrue(row['matches'][0]['suggest_only'])

    def test_several_tail_candidates_make_t1_a_suggestion(self):
        self.order(12000, tail='45678')
        row = self.preview([self.row(memo='轉入 00012345678 代 0000099999')])['rows'][0]
        self.assertEqual((row['tier'], row['tails']), ('T1', ['45678', '99999']))
        self.assertIn('multi_tail', row['flags'])
        self.assertTrue(row['matches'][0]['suggest_only'])

    def test_several_bank_rows_matching_one_order_are_flagged(self):
        self.order(12000, tail='45678')
        data = self.preview([self.row(), self.row(day='2026/12/11')])
        for row in data['rows']:
            self.assertIn('multi_bank', row['matches'][0]['flags'])
            self.assertTrue(row['matches'][0]['suggest_only'])

    def test_tail_with_different_amount_flags_mismatch_without_changes(self):
        self.order(12000, tail='45678')
        match = self.preview([self.row(amount='6,000')])['rows'][0]['matches'][0]
        self.assertEqual((match['tier'], match['changes']), ('T4', []))
        self.assertIn('amount_mismatch', match['flags'])

    def test_refunded_order_is_flagged(self):
        self.order(12000, tail='45678', status='refunded', posted=BANK_DAY)
        match = self.preview([self.row()])['rows'][0]['matches'][0]
        self.assertIn('refunded', match['flags'])
        self.assertEqual(match['changes'], [])

    def test_excludes_other_tenants_test_deleted_foreign_and_card_orders(self):
        self.order(12000, tenant=self.other_tenant, tail='45678')
        self.order(12000, tail='45678', is_test=True)
        self.order(12000, tail='45678', method='newebpay')
        self.order(2500, tail='45678', currency='JPY')
        deleted, _ = self.order(12000, tail='45678')
        ReservationGroup.objects.filter(pk=deleted.pk).update(is_deleted=True)
        data = self.preview([self.row()])
        self.assertEqual((data['rows'][0]['tier'], data['summary']['candidates'], data['unposted']), ('unmatched', 0, []))

    def test_only_latest_live_payment_of_an_order_is_used(self):
        group, old = self.order(12000, tail='45678')
        newer = Payment.objects.create(reservation_group=group, status='pending', payment_method='TT', bank_account='45678')
        match_ids = [m['payment_id'] for m in self.preview([self.row()])['rows'][0]['matches']]
        self.assertEqual(match_ids, [newer.pk])
        self.assertNotIn(old.pk, match_ids)

    def test_column_picker(self):
        self.order(4321, tail='24680', posted=BANK_DAY)
        upload = csv_file([('2026-12-10', '4321', 'X 0000024680')], header=('記帳', '入金', '對象'))
        failed = self.post(upload)
        self.assertEqual((failed.status_code, failed.data['code']), (400, 'missing_column'))
        self.assertEqual(failed.data['headers'], ['記帳', '入金', '對象'], 'headers feed the column picker')
        self.assertEqual(failed['Cache-Control'], 'private, no-store', 'file headers must not be cached')
        upload = csv_file([('2026-12-10', '4321', 'X 0000024680')], header=('記帳', '入金', '對象'))
        response = self.post(upload, date_column='記帳', amount_column='入金', memo_columns='對象')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['rows'][0]['tier'], 'T1')
        missing = self.post(csv_file([('2026-12-10', '1')], header=('記帳', '入金')), date_column='不存在')
        self.assertEqual((missing.status_code, missing.data['code']), (400, 'missing_column'))
        self.assertEqual(missing.data['headers'], ['記帳', '入金'])
        titled = csv_file([('2026-12-10', '4321', 'X 0000024680')], header=('記帳', '入金', '對象'),
                          prefix=(('某某銀行 存款明細',),))
        response = self.post(titled, date_column='記帳', amount_column='入金', memo_columns='對象')
        self.assertEqual(response.status_code, 200, response.data)

    def test_rejects_bad_files_and_tolerance(self):
        bad = SimpleUploadedFile('bank.xls', b'abc')
        self.assertEqual(self.post(bad).data['code'], 'unsupported_file')
        self.assertEqual(self.post(csv_file([self.row()]), tolerance_days='99').status_code, 400)
        self.assertEqual(self.post(csv_file([self.row()]), tolerance_days='-1').status_code, 400)
        self.assertEqual(self.hq.post(URL, {}, format='multipart').status_code, 400)

    def test_permissions(self):
        cases = {
            'no_payments': self.actor('no-pay', role='hq_admin', permissions=['order_view', 'order_edit']),
            'campus_manager': self.actor('campus-mgr', role='campus_manager', permissions=['order_view', 'order_payments']),
            'campus_principal': self.actor('campus-pri', role='campus_principal', permissions=['orders']),
            'campus_scoped_hq': self.actor('scoped-hq', role='hq_admin', all_campuses=False),
            'other_tenant': self.actor('other-hq', role='hq_admin', tenant=self.other_tenant),
        }
        for name, api in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.post(csv_file([self.row()]), api=api).status_code, 403)
        anonymous = APIClient().post(URL, {'file': csv_file([self.row()])}, format='multipart')
        self.assertIn(anonymous.status_code, (401, 403))
        assistant = self.actor('hq-assistant', role='assistant', permissions=['order_view', 'order_payments'],
                               all_campuses=True)
        self.assertEqual(self.post(csv_file([self.row()]), api=assistant).status_code, 200)
        self.assertEqual(self.hq.get(URL).status_code, 405)

    def test_preview_writes_nothing_and_uses_bounded_queries(self):
        payments = [self.order(12000 + index, tail=f'{45670 + index}')[1] for index in range(8)]
        self.order(9000, status='paid', created=BANK_DAY)
        fields = ('status', 'bank_account', 'bank_posted_date', 'DataJSON', 'updated_at', 'is_deleted')
        before = list(Payment.all_objects.order_by('pk').values_list(*fields))
        groups_before = list(ReservationGroup.all_objects.order_by('pk').values_list('created_at', 'currency_snapshot'))
        rows = [self.row(amount=f'{12000 + index}', memo=f'轉入 0000{45670 + index}') for index in range(8)]
        rows += [self.row(amount='9,000', memo='現金'), self.row(amount='1', memo='?')] * 20
        with CaptureQueriesContext(connection) as captured:
            response = self.post(csv_file(rows))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['summary']['tiers']['T1'], 8)
        writes = [q['sql'] for q in captured.captured_queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(writes, [])
        # Permission checks are constant; order data is fetched in one query regardless of row count.
        self.assertLessEqual(len(captured), 16)
        booking_queries = [q for q in captured.captured_queries if 'booking_' in q['sql']]
        self.assertEqual(len(booking_queries), 1)
        self.assertEqual(list(Payment.all_objects.order_by('pk').values_list(*fields)), before)
        self.assertEqual(list(ReservationGroup.all_objects.order_by('pk').values_list('created_at', 'currency_snapshot')),
                         groups_before)
        self.assertEqual(len(payments), 8)
