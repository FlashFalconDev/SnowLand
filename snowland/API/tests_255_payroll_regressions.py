"""Card 255 payroll regressions. All rows are synthetic; production code stays untouched."""

from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from Client.models import Client
from Coach.models import Coach, CoachPayRule, PayrollLine, PayrollStatement
from Coach.payroll import add_payroll_adjustment, calculate_payroll_statement
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseType
from Resorts.models import Campus, EquipmentAssistanceTimeSlot, Resorts
from booking.models import Booking, Payment, Reservation, ReservationGroup
from booking.currency import settlement_summary
from booking.order_dates import parse_original_ordered_at


TAIPEI = ZoneInfo('Asia/Taipei')
START = date(2032, 4, 1)
END = date(2032, 4, 30)
BASE = '/api/admin/snowland/'
PAYROLL = BASE + 'payroll-statements/'
BATCH = PAYROLL + 'batch-calculate/'
EXACT_NOTICE = '這個帳號沒有開『教練現金介紹費』權限，請到 設定 → 員工與權限 → 職位設定 開啟'
MONEY_FIELDS = (
    'course_pay', 'specified_fees', 'referral_commission', 'assistance_pay',
    'supervisor_allowance', 'adjustment', 'total_amount',
)


class Payroll255Fixture:
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='合成租戶甲', internal_code='snowland')
        cls.foreign = Client.objects.create(name='合成租戶乙', internal_code='qa-foreign')
        cls.campus = Campus.objects.create(client=cls.tenant, name='合成校區甲', code='qa-main')
        cls.other = Campus.objects.create(client=cls.tenant, name='合成校區乙', code='qa-other')
        cls.foreign_campus = Campus.objects.create(client=cls.foreign, name='合成外校', code='qa-foreign')
        cls.north = Resorts.objects.create(client=cls.tenant, name='qa-north', display_name='合成雪場北')
        cls.south = Resorts.objects.create(client=cls.tenant, name='qa-south', display_name='合成雪場南')
        cls.campus.resorts.add(cls.north, cls.south)
        category = CourseCategory.objects.create(client=cls.tenant, name='單板')
        cls.course_type = CourseType.objects.create(category=category, name='合成課程')

    def setUp(self):
        self.api, self.actor = self.staff('qa-finance', ['payroll_statements', 'order_view', 'referral_fees'])
        self.primary = self.coach('qa-primary')
        self.primary_group, self.primary_booking = self.lesson(self.primary, day=START)

    def staff(self, username, permissions, *, role='hq_admin', campus=None):
        campus = campus or self.campus
        user = User.objects.create_user(username)
        membership = TenantStaffMembership.objects.create(
            user=user, client=campus.client, role=role, is_manager=True,
            admin_permissions=permissions, all_campuses=False,
        )
        membership.campuses.add(campus)
        api = APIClient()
        api.force_authenticate(user)
        return api, user

    def coach(self, username, *, campus=None, rule=True):
        campus = campus or self.campus
        coach = Coach.objects.create(
            client=campus.client, user=User.objects.create_user(username), name='合成教練 ' + username,
        )
        coach.campuses.add(campus)
        if rule:
            CoachPayRule.objects.create(
                coach=coach, discipline='snowboard', hourly_rate=1000, specified_fee=120,
                referral_percent=10, assistance_hour_factor='0.50',
            )
        return coach

    def lesson(self, coach, *, day, campus=None, resort=None, group=None, slot=None, status='completed'):
        campus = campus or self.campus
        if group is None:
            group = ReservationGroup.objects.create(
                client=campus.client, campus=campus, name='合成訂單',
                order_number=f'QA-ORDER-{ReservationGroup.all_objects.count() + 1}',
            )
            Payment.objects.create(reservation_group=group, status='paid')
        reservation = Reservation.objects.create(
            group=group, preferred_coach=coach, course_type=self.course_type, status=status,
            resort=resort or self.north, equipment_assistance_time_slot=slot, course_fee=8000,
        )
        booking = Booking.objects.create(
            reservation=reservation, date=day, start_time=time(9), end_time=time(11),
            course_type='單板', course_name='合成課程', is_scheduled=True,
        )
        return group, booking

    def params(self, *, campus=None, start=START, end=END):
        return {'campus': (campus or self.campus).pk, 'period_start': start.isoformat(), 'period_end': end.isoformat()}

    def native_response(self, coach, **window):
        return self.api.post(PAYROLL + 'calculate/', {'coach': coach.pk, **self.params(**window)}, format='json')

    def native(self, coach, **window):
        response = self.native_response(coach, **window)
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.data['data']

    def batch_response(self, mode, **params):
        return self.api.post(BATCH, {'mode': mode, **params}, format='json')

    def result_rows(self, response):
        self.assertEqual(response.status_code, 200, '缺少可執行的批次計薪入口或批次未回逐筆結果')
        return response.data['data']['results']

    def statement(self, coach, *, status='draft', start=START, end=END):
        statement = PayrollStatement.objects.create(
            coach=coach, campus=self.campus, period_start=start, period_end=end,
            status=status, course_pay=4321, total_amount=4321,
        )
        PayrollLine.objects.create(
            statement=statement, line_type='course', description='合成既有項目',
            total_amount=4321, metadata={'qa_marker': 'keep'},
        )
        return statement

    def snapshot(self, *statements):
        ids = [statement.pk for statement in statements]
        return (
            list(PayrollStatement.all_objects.filter(pk__in=ids).order_by('pk').values()),
            list(PayrollLine.all_objects.filter(statement_id__in=ids).order_by('pk').values()),
        )

    def detail(self, statement):
        response = self.api.get(f'{PAYROLL}{statement.pk}/')
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.data

    def line(self, statement, kind, booking=None, *, metadata=None, amount=100):
        return PayrollLine.objects.create(
            statement=statement, booking=booking, line_type=kind, description='合成 ' + kind,
            quantity=1, unit_amount=amount, total_amount=amount, metadata=metadata or {},
        )

    def projection(self, detail, line):
        saved = next(row for row in detail['lines'] if row['id'] == line.pk)
        self.assertTrue('display_context' in saved, f'計薪行未回來源展示欄位：{line.line_type}')
        return saved['display_context']


class Payroll255BatchTests(Payroll255Fixture, TestCase):
    def test_native_single_calculates_same_fixture_before_batch(self):
        first = self.native(self.primary)
        statement = PayrollStatement.objects.get(pk=first['id'])
        manual = add_payroll_adjustment(statement=statement, description='合成調整', amount=123)
        again = self.native(self.primary)
        self.assertEqual(again['id'], first['id'])
        self.assertEqual((again['course_pay'], again['adjustment'], again['total_amount']), (2000, 123, 2123))
        self.assertTrue(statement.lines.filter(pk=manual.pk, total_amount=123).exists())
        self.assertEqual(self.native_response(self.primary, end=END + timedelta(days=1)).status_code, 400)
        self.assertEqual(PayrollStatement.objects.filter(coach=self.primary, campus=self.campus).count(), 1)

    def test_selected_coaches_keep_first_draft_when_second_fails(self):
        initial = self.native(self.primary)
        first_statement = PayrollStatement.objects.get(pk=initial['id'])
        manual = add_payroll_adjustment(statement=first_statement, description='合成保留項', amount=150)
        self.lesson(self.primary, day=START + timedelta(days=1))
        broken = self.coach('qa-fault')
        self.lesson(broken, day=START)
        missing = self.coach('qa-missing-rule', rule=False)
        self.lesson(missing, day=START)
        other = self.coach('qa-other-campus', campus=self.other)
        foreign = self.coach('qa-foreign-tenant', campus=self.foreign_campus)
        visits = []

        def one_calculation(**kwargs):
            coach = kwargs['coach']
            visits.append(coach.pk)
            if coach.pk == broken.pk:
                first_statement.refresh_from_db()
                self.assertEqual(first_statement.total_amount, 4150)
                raise RuntimeError('合成第二位暫時失敗')
            return calculate_payroll_statement(**kwargs)

        ids = [coach.pk for coach in (self.primary, broken, missing, other, foreign)]
        with patch('Coach.payroll.calculate_payroll_statement', side_effect=one_calculation):
            rows = self.result_rows(self.batch_response('coaches', coach_ids=ids, **self.params()))
        by_coach = {row['coach_id']: row for row in rows}
        self.assertEqual(len(rows), len(ids))
        self.assertEqual(set(by_coach), set(ids))
        for coach, outcome in (
            (self.primary, 'calculated'), (broken, 'failed'), (missing, 'missing_rule'),
            (other, 'not_accessible'), (foreign, 'not_accessible'),
        ):
            self.assertEqual(by_coach[coach.pk]['status'], outcome)
        self.assertEqual(by_coach[self.primary.pk]['statement_id'], first_statement.pk)
        self.assertEqual(by_coach[self.primary.pk]['coach_name'], self.primary.name)
        self.assertNotIn(other.name, str(by_coach[other.pk]))
        self.assertNotIn(foreign.name, str(by_coach[foreign.pk]))
        self.assertEqual(visits, [self.primary.pk, broken.pk, missing.pk])
        self.assertTrue(first_statement.lines.filter(pk=manual.pk, total_amount=150).exists())
        first_statement.refresh_from_db()
        self.assertEqual(first_statement.total_amount, 4150)
        self.assertFalse(PayrollStatement.all_objects.filter(coach__in=(broken, missing, other, foreign)).exists())

    def test_current_campus_all_returns_calculated_locked_and_missing_rule(self):
        initial = self.native(self.primary)
        locked_coach = self.coach('qa-locked')
        self.lesson(locked_coach, day=START)
        locked = self.statement(locked_coach, status='paid')
        lock_before = self.snapshot(locked)
        missing = self.coach('qa-without-rate', rule=False)
        self.lesson(missing, day=START)
        other = self.coach('qa-campus-outside', campus=self.other)
        foreign = self.coach('qa-tenant-outside', campus=self.foreign_campus)
        response = self.batch_response('campus', **self.params())
        rows = self.result_rows(response)
        by_coach = {row['coach_id']: row for row in rows}
        self.assertEqual(len(rows), 3)
        self.assertEqual(set(by_coach), {self.primary.pk, locked_coach.pk, missing.pk})
        self.assertEqual(by_coach[self.primary.pk]['statement_id'], initial['id'])
        self.assertEqual(by_coach[self.primary.pk]['status'], 'calculated')
        self.assertEqual(by_coach[locked_coach.pk]['status'], 'skipped_locked')
        self.assertEqual(by_coach[locked_coach.pk]['statement_id'], locked.pk)
        self.assertEqual(by_coach[missing.pk]['status'], 'missing_rule')
        self.assertEqual(self.snapshot(locked), lock_before)
        self.assertFalse(PayrollStatement.all_objects.filter(coach__in=(other, foreign)).exists())
        for campus in (self.other, self.foreign_campus):
            denied = self.batch_response('campus', **self.params(campus=campus))
            self.assertIn(denied.status_code, (403, 404), denied.content[:300])

    def test_selected_drafts_reuse_total_and_preserve_locked_lines(self):
        initial = self.native(self.primary)
        draft = PayrollStatement.objects.get(pk=initial['id'])
        manual = add_payroll_adjustment(statement=draft, description='合成手動金額', amount=177)
        self.lesson(self.primary, day=START + timedelta(days=2))
        native_total = self.native(self.primary)['total_amount']
        self.assertEqual(native_total, 4177)
        locked = [self.statement(self.coach(f'qa-{status}'), status=status)
                  for status in ('review', 'confirmed', 'paid')]
        lock_before = self.snapshot(*locked)
        far = self.statement(self.primary, start=END + timedelta(days=1), end=END + timedelta(days=5))
        far_before = self.snapshot(far)
        self.assertEqual(self.native_response(self.primary, end=END + timedelta(days=1)).status_code, 400)
        selected = [draft.pk, *(row.pk for row in locked)]
        with patch('Coach.payroll.calculate_payroll_statement', wraps=calculate_payroll_statement) as native:
            rows = self.result_rows(self.batch_response('drafts', statement_ids=selected, campus=self.campus.pk))
        self.assertEqual(native.call_count, 1)
        self.assertEqual(native.call_args.kwargs['coach'].pk, self.primary.pk)
        self.assertEqual((native.call_args.kwargs['period_start'], native.call_args.kwargs['period_end']), (START, END))
        by_statement = {row['statement_id']: row for row in rows}
        self.assertEqual(len(rows), len(selected))
        self.assertEqual(set(by_statement), set(selected))
        self.assertEqual(by_statement[draft.pk]['status'], 'calculated')
        self.assertEqual(by_statement[draft.pk]['coach_name'], self.primary.name)
        self.assertEqual(self.detail(draft)['total_amount'], native_total)
        for row in locked:
            self.assertEqual(by_statement[row.pk]['status'], 'skipped_locked')
            self.assertEqual(by_statement[row.pk]['coach_name'], row.coach.name)
        self.assertEqual(self.snapshot(*locked), lock_before)
        self.assertEqual(self.snapshot(far), far_before)
        self.assertTrue(draft.lines.filter(pk=manual.pk, total_amount=177).exists())


class Payroll255DurableBatchTests(Payroll255Fixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_failed_sql_rolls_back_one_coach_after_first_commit_and_keeps_equal_totals(self):
        self.assertFalse(connection.in_atomic_block)
        broken = self.coach('qa-db-failure')
        third = self.coach('qa-after-failure')
        self.lesson(broken, day=START)
        slot = EquipmentAssistanceTimeSlot.objects.create(resort=self.north, label='合成裝備')
        group, lesson = self.lesson(third, day=START, slot=slot)
        group.referral_user = third.user
        group.save(update_fields=['referral_user'])
        lesson.reservation.coach_fee = 100
        lesson.reservation.save()
        group.payments.update(DataJSON={'settlement': {
            **settlement_summary(group), 'confirmed_at': '2027-01-01T00:00:00Z',
        }})
        coaches = (self.primary, broken, third)
        originals = [PayrollStatement.objects.get(pk=self.native(coach)['id']) for coach in coaches]
        self.assertEqual((originals[2].specified_fees, originals[2].assistance_pay, originals[2].referral_commission),
                         (120, 500, 800))
        manuals = [add_payroll_adjustment(statement=row, description='合成手動項', amount=13) for row in originals]
        baseline = {row.pk: self.detail(row) for row in originals}
        locked = self.statement(self.coach('qa-batch-locked'), status='paid')
        protected = self.snapshot(originals[1], locked)
        callbacks = []
        sql_failures = []
        original_insert = PayrollLine.objects.create

        def insert_or_fail(**values):
            saved = original_insert(**values)
            coach_id = values['statement'].coach_id
            if coach_id == self.primary.pk and values['line_type'] == 'course':
                transaction.on_commit(lambda: callbacks.append('first committed'))
            if coach_id == broken.pk:
                self.assertEqual(callbacks, ['first committed'])
                transaction.on_commit(lambda: callbacks.append('second committed'))
                try:
                    original_insert(**{**values, 'total_amount': None})
                except IntegrityError:
                    sql_failures.append('NOT NULL')
                    raise
            return saved

        ids = [row.pk for row in (*coaches, locked.coach)]
        with patch.object(PayrollLine.objects, 'create', side_effect=insert_or_fail):
            result = self.batch_response('coaches', coach_ids=ids, **self.params())
        rows = {row['coach_id']: row for row in self.result_rows(result)}
        self.assertEqual(callbacks, ['first committed'])
        self.assertEqual(sql_failures, ['NOT NULL'])
        self.assertEqual([rows[pk]['status'] for pk in ids], ['calculated', 'failed', 'calculated', 'skipped_locked'])
        self.assertEqual(self.snapshot(originals[1], locked), protected)
        updated = {row['id']: row for row in result.data['data']['statements']}
        self.assertEqual(set(updated), {originals[0].pk, originals[2].pk})
        for statement in (originals[0], originals[2]):
            old, new = baseline[statement.pk], self.detail(statement)
            self.assertEqual([old[key] for key in MONEY_FIELDS], [new[key] for key in MONEY_FIELDS])
            self.assertCountEqual(
                [(row['booking'], row['line_type'], row['quantity'], row['unit_amount'], row['total_amount'], row['metadata'])
                 for row in old['lines']],
                [(row['booking'], row['line_type'], row['quantity'], row['unit_amount'], row['total_amount'], row['metadata'])
                 for row in new['lines']],
            )
        self.assertEqual(sum(updated[pk]['total_amount'] for pk in updated),
                         sum(baseline[pk]['total_amount'] for pk in updated))
        for manual in manuals:
            self.assertTrue(PayrollLine.objects.filter(pk=manual.pk, total_amount=13).exists())
        print(f'PAYROLL 255 synthetic committed before actual SQLite NOT NULL failure; parity total={sum(updated[pk]["total_amount"] for pk in updated)}')


class Payroll255DisplayTests(Payroll255Fixture, TestCase):
    def list_with_query_count(self):
        with CaptureQueriesContext(connection) as capture:
            response = self.api.get(PAYROLL)
            self.assertEqual(response.status_code, 200, response.content[:300])
            rows = response.json()['data']['list']
        return rows, len(capture)

    def test_resort_summary_dedupes_and_does_not_scale_queries_or_write(self):
        draft = self.statement(self.primary)
        north_1 = self.line(draft, 'course', self.primary_booking, amount=731)
        _, north_booking = self.lesson(self.primary, group=self.primary_group, day=START + timedelta(days=1))
        north_2 = self.line(draft, 'course', north_booking, amount=830)
        _, south_booking = self.lesson(self.primary, group=self.primary_group, day=START + timedelta(days=2), resort=self.south)
        south = self.line(draft, 'course', south_booking, amount=941)
        no_source = self.line(draft, 'course', amount=71)
        before = self.snapshot(draft)
        rows_small, small_count = self.list_with_query_count()
        self.assertEqual(len(rows_small), 1)
        self.assertEqual(self.snapshot(draft), before)
        extras = []
        for index in range(4):
            coach = self.coach(f'qa-projection-{index}')
            statement = self.statement(coach, status='paid')
            extras.append(statement)
            for day in range(7):
                resort = self.north if day % 2 else self.south
                _, booking = self.lesson(coach, day=START + timedelta(days=day), resort=resort)
                self.line(statement, 'course', booking, metadata={'source': f'qa-{day}'}, amount=day + 101)
                self.line(statement, 'specified', booking, amount=day + 33)
        ledger_before = self.snapshot(draft, *extras)
        rows_large, large_count = self.list_with_query_count()
        self.assertEqual(len(rows_large), 5)
        self.assertEqual(sum(len(row['lines']) for row in rows_large), 65)
        self.assertLessEqual(large_count, small_count + 1, (small_count, large_count))
        self.assertLessEqual(large_count, 12, (small_count, large_count))
        print(f'PAYROLL 255 synthetic listing SQL: {small_count} for 1/5, {large_count} for 5/65')
        self.assertEqual(self.snapshot(draft, *extras), ledger_before)
        old = rows_small[0]
        row = next(row for row in rows_large if row['id'] == draft.pk)
        self.assertEqual({key: row[key] for key in MONEY_FIELDS}, {key: old[key] for key in MONEY_FIELDS})
        self.assertEqual({line['id']: (line['total_amount'], line['metadata']) for line in row['lines']},
                         {line['id']: (line['total_amount'], line['metadata']) for line in old['lines']})
        self.assertTrue('resort_summary' in row, f'薪資列表未顯示本單涵蓋雪場，總 SQL {small_count} → {large_count}')
        self.assertCountEqual(row['resort_summary'], [self.north.display_name, self.south.display_name])
        for line, name in [(north_1, self.north.display_name), (north_2, self.north.display_name),
                           (south, self.south.display_name), (no_source, None)]:
            self.assertEqual(self.projection(row, line)['resort_name'], name)

    def test_referral_projection_separates_order_number_order_time_and_lesson(self):
        statement = self.statement(self.primary, status='paid')
        timed = datetime(2032, 3, 31, 23, 54, 5, tzinfo=TAIPEI)
        ReservationGroup.objects.filter(pk=self.primary_group.pk).update(
            order_number='QA-PUBLIC-TIME', created_at=timed,
        )
        full = self.line(statement, 'referral', self.primary_booking,
                         metadata={'referral_completion_date': '2032-05-04'})
        other_group, lesson = self.lesson(self.primary, day=END)
        self.assertNotEqual(other_group.order_number, str(other_group.pk))
        other_group.original_ordered_at = parse_original_ordered_at('2032-03-01')
        other_group.save(update_fields=['original_ordered_at'])
        payment = other_group.payments.live().first()
        payment.DataJSON = {'import_source': 'qa-only', 'source_order_number': 'QA-IMPORT-ALIAS'}
        payment.save(update_fields=['DataJSON'])
        day_only = self.line(statement, 'referral', lesson, metadata={'referral_completion_date': '2032-05-11'})
        original_group, original_lesson = self.lesson(self.primary, day=START + timedelta(days=3))
        original_group.original_ordered_at = parse_original_ordered_at('2032-03-02 14:35')
        original_group.save(update_fields=['original_ordered_at'])
        timed_payment = original_group.payments.live().first()
        timed_payment.DataJSON = {'import_source': 'qa-only'}
        timed_payment.save(update_fields=['DataJSON'])
        original = self.line(statement, 'referral', original_lesson)
        no_link = self.line(statement, 'referral', metadata={'referral_completion_date': '2032-06-03'})
        before = self.snapshot(statement)
        detail = self.detail(statement)
        self.assertEqual(self.snapshot(statement), before)
        payload = self.projection(detail, full)
        self.assertEqual(payload['order_number'], 'QA-PUBLIC-TIME')
        self.assertEqual(payload['ordered_at'], '2032-03-31T23:54:05+08:00')
        self.assertEqual(payload['ordered_date'], '2032-03-31')
        self.assertEqual(payload['lesson_date'], START.isoformat())
        imported = self.projection(detail, day_only)
        self.assertEqual(imported['order_number'], other_group.order_number)
        self.assertEqual(imported['ordered_date'], '2032-03-01')
        self.assertIsNone(imported['ordered_at'])
        self.assertEqual(imported['lesson_date'], END.isoformat())
        self.assertEqual(self.projection(detail, original)['ordered_at'], '2032-03-02T14:35:00+08:00')
        self.assertEqual({key: self.projection(detail, no_link)[key] for key in
                          ('order_number', 'ordered_at', 'ordered_date', 'lesson_date')},
                         dict.fromkeys(('order_number', 'ordered_at', 'ordered_date', 'lesson_date')))

    def test_fee_projection_uses_linked_lesson_and_equipment_day_only(self):
        statement = self.statement(self.primary, status='confirmed')
        prior = EquipmentAssistanceTimeSlot.objects.create(
            resort=self.north, day_type='previous_day', label='合成前日協助',
        )
        same = EquipmentAssistanceTimeSlot.objects.create(
            resort=self.north, day_type='same_day', label='合成當日協助',
        )
        # The whole order's earliest lesson differs from the booked fee line after splitting.
        _, moved = self.lesson(self.primary, day=END, group=self.primary_group, slot=prior)
        _, same_day = self.lesson(self.primary, day=date(2032, 5, 1), group=self.primary_group, slot=same)
        spec_source = {'charge_key': f'{self.primary_group.pk}:specified:{self.primary_booking.reservation_id}',
                       'charge_order_id': self.primary_group.pk}
        assist_source = {'charge_key': f'{self.primary_group.pk}:assistance:{self.primary_booking.reservation_id}',
                         'charge_order_id': self.primary_group.pk}
        specified = self.line(statement, 'specified', moved, metadata=spec_source)
        _, previous_day = self.lesson(self.primary, day=date(2032, 5, 1), group=self.primary_group, slot=prior)
        previous = self.line(statement, 'assistance', previous_day, metadata=assist_source)
        if hasattr(Booking, 'one_time_charge_allocations'):
            # PR 324 stores verified identities on the moved source lesson.
            from booking.one_time_charges import equipment_fields
            original = self.primary_booking.reservation_id
            moved.one_time_charge_allocations = [dict(
                kind='specified', key=spec_source['charge_key'], origin=original, rank=0, amount=120,
            )]
            previous_day.one_time_charge_allocations = [dict(
                kind='assistance', key=assist_source['charge_key'], origin=original, rank=0, amount=0,
                service=equipment_fields(previous_day.reservation),
            )]
            for source in (moved, previous_day):
                source.save(update_fields=['one_time_charge_allocations'])
        same_date = self.line(statement, 'assistance', same_day)
        unknown_specified = self.line(statement, 'specified', metadata=spec_source)
        unknown_assistance = self.line(statement, 'assistance', self.primary_booking, metadata=assist_source)
        before = self.snapshot(statement)
        booking_ids = (moved.pk, previous_day.pk, same_day.pk)
        original_bookings = list(Booking.objects.filter(pk__in=booking_ids).order_by('pk').values())
        detail = self.detail(statement)
        self.assertEqual(self.snapshot(statement), before)
        self.assertEqual(list(Booking.objects.filter(pk__in=booking_ids).order_by('pk').values()), original_bookings)
        for line, day in (
            (specified, '2032-04-30'), (previous, '2032-04-30'), (same_date, '2032-05-01'),
            (unknown_specified, None), (unknown_assistance, None),
        ):
            self.assertEqual(self.projection(detail, line)['service_date'], day)
        self.assertEqual(self.projection(detail, previous)['lesson_date'], '2032-05-01')


class Payroll255ReferralNoticeTests(Payroll255Fixture, TestCase):
    def order_url(self, group):
        return f'{BASE}orders/{group.pk}/'

    def test_scoped_viewer_sees_exact_notice_without_exposing_referral(self):
        api, _ = self.staff('qa-hq-no-referral', ['order_view'])
        url = self.order_url(self.primary_group)
        available = api.get(url)
        self.assertEqual(available.status_code, 200, available.content[:300])
        self.assertNotIn('referral', available.data['data'])
        self.assertEqual(api.get(url + 'referral/').status_code, 403)
        self.assertEqual(available.data['data'].get('referral_access_notice'), EXACT_NOTICE)

    def test_authorized_coach_campus_and_out_of_scope_do_not_leak_notice(self):
        url = self.order_url(self.primary_group)
        granted = self.api.get(url)
        self.assertEqual(granted.status_code, 200, granted.content[:300])
        self.assertNotIn('referral_access_notice', granted.data['data'])
        self.assertEqual(granted.data['data']['referral']['blocked_reason'], '')
        eligible = self.api.get(url + 'referral/')
        self.assertEqual(eligible.status_code, 200, eligible.content[:300])
        self.assertIn(self.primary.user_id, [row['id'] for row in eligible.data['data']['candidates']])

        changed = self.api.put(url + 'referral/', {'referral_user_id': self.primary.user_id, 'reason': '合成測試'},
                               format='json')
        self.assertEqual(changed.status_code, 200, changed.content[:300])
        self.statement(self.primary, status='confirmed')
        locked = self.api.get(url)
        self.assertIn('已確認', locked.data['data']['referral']['blocked_reason'])
        self.assertNotIn('referral_access_notice', locked.data['data'])
        clear = self.api.put(url + 'referral/', {'referral_user_id': None, 'reason': '合成撤銷'}, format='json')
        self.assertEqual(clear.status_code, 409, clear.content[:300])

        coach_api = APIClient()
        coach_api.force_authenticate(self.primary.user)
        campus_api, _ = self.staff('qa-campus-view', ['order_view'], role='campus_manager')
        other_api, _ = self.staff('qa-outside-campus', ['order_view'], campus=self.other)
        foreign_api, _ = self.staff('qa-outside-tenant', ['order_view'], campus=self.foreign_campus)
        no_order_api, _ = self.staff('qa-no-order', ['payroll_statements'])
        # Campus managers only see nearby lessons. Use a separate future group to keep the
        # snapshot/lock fixtures deterministic without changing their dates.
        from django.utils import timezone
        local_group, _ = self.lesson(self.primary, day=timezone.localdate())
        manager_response = campus_api.get(self.order_url(local_group))
        self.assertEqual(manager_response.status_code, 200, manager_response.content[:300])
        self.assertNotIn('referral', manager_response.data['data'])
        self.assertNotIn('referral_access_notice', manager_response.data['data'])
        for denied_api in (coach_api, other_api, foreign_api, no_order_api):
            denied = denied_api.get(url)
            self.assertIn(denied.status_code, (403, 404), denied.content[:300])
            self.assertNotIn('referral_access_notice', denied.content.decode())
            self.assertNotIn(EXACT_NOTICE, denied.content.decode())
