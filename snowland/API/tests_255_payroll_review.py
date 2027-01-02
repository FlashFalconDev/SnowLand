"""Second review of #331 using only the original synthetic payroll fixtures."""
import re
from datetime import date, datetime, time, timedelta

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from Coach.models import CoachPayRule, PayrollLine, PayrollStatement
from Coach.payroll import add_payroll_adjustment, coach_referral_orders
from Control.tenant_memberships import staff_profile
from Coursekit.models import CourseTemplate
from booking.models import Booking, Reservation, ReservationGroup, SharedCourseClass

from .tests_255_payroll_regressions import (
    BASE, END, EXACT_NOTICE, MONEY_FIELDS, PAYROLL, START, TAIPEI, Payroll255Fixture,
)

NO_WORK = '本期沒有可結算項目'
PRIVATE_FIELDS = {'order_number', 'ordered_at', 'ordered_date'}


def response_keys(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from response_keys(child)
    if isinstance(value, list):
        for child in value:
            yield from response_keys(child)


class Payroll255ReviewCandidates(Payroll255Fixture, TestCase):
    def test_period_union_three_sources_each_and_deduped_in_every_entry(self):
        moved = self.coach('qa-review-moved')
        self.lesson(moved, day=START + timedelta(days=1))
        with transaction.atomic():
            self.assertEqual(self.native(moved)['course_pay'], 2000)
            transaction.set_rollback(True)
        self.assertFalse(PayrollStatement.all_objects.filter(coach=moved).exists())
        moved.campuses.set([self.other])

        inactive = self.coach('qa-review-inactive')
        self.lesson(inactive, day=END)
        inactive.user.is_active = False
        inactive.user.save(update_fields=['is_active'])
        inactive.campuses.set([self.other])

        referrer = self.coach('qa-review-cross-campus-referrer', campus=self.other)
        ref_group, _ = self.lesson(self.primary, day=START)
        ref_group.referral_user = referrer.user
        ref_group.save(update_fields=['referral_user'])
        self.assertEqual(list(coach_referral_orders(referrer, self.campus, START, END)), [ref_group])

        ghost = self.coach('qa-review-draft-only', campus=self.other)
        draft = self.statement(ghost)
        manual = add_payroll_adjustment(statement=draft, description='合成保留項', amount=17)

        both = self.coach('qa-review-union-once', campus=self.other)
        both_group, _ = self.lesson(both, day=START)
        both_group.referral_user = both.user
        both_group.save(update_fields=['referral_user'])
        both_draft = self.statement(both)
        outside = self.coach('qa-review-other-campus-only', campus=self.other)
        self.lesson(outside, day=START, campus=self.other)
        old_period = self.coach('qa-review-before-period', campus=self.other)
        self.lesson(old_period, day=START - timedelta(days=1))
        foreign = self.coach('qa-review-other-tenant', campus=self.foreign_campus)
        rules = list(CoachPayRule.objects.order_by('pk').values())

        expected = {moved.pk: 2000, inactive.pk: 2000, referrer.pk: 800, ghost.pk: 17, both.pk: 2800}
        targets = [moved, inactive, referrer, ghost, both]
        # Roll back each entry's writes so it cannot make the next entry eligible.
        for mode in ('campus', 'coaches', 'single'):
            with transaction.atomic():
                if mode == 'single':
                    for coach in targets:
                        with self.subTest(mode=mode, coach=coach.name):
                            result = self.native_response(coach)
                            self.assertEqual(result.status_code, 200, '單人應沿相同本期校區來源準入')
                            self.assertEqual(result.data['data']['total_amount'], expected[coach.pk])
                else:
                    selection = self.params()
                    if mode == 'coaches':
                        selection['coach_ids'] = [*(c.pk for c in targets), both.pk, outside.pk, foreign.pk]
                    response = self.batch_response(mode, **selection)
                    rows = self.result_rows(response)
                    by_pk = {row['id']: row for row in response.data['data']['statements']}
                    for coach in targets:
                        with self.subTest(mode=mode, coach=coach.name):
                            hits = [row for row in rows if row.get('coach_id') == coach.pk]
                            self.assertEqual(len(hits), 1, '本期、校區及三種有效來源須去重列入')
                            self.assertEqual(hits[0]['status'], 'calculated')
                            self.assertEqual(by_pk[hits[0]['statement_id']]['total_amount'], expected[coach.pk])
                    self.assertFalse({outside.pk, foreign.pk, old_period.pk} & {row['coach'] for row in by_pk.values()})
                    self.assertNotIn(outside.name, str(rows))
                    self.assertNotIn(foreign.name, str(rows))
                self.assertTrue(PayrollLine.objects.live().filter(pk=manual.pk, statement=draft).exists())
                self.assertTrue(PayrollStatement.objects.live().filter(pk=both_draft.pk, coach=both).exists())
                self.assertEqual(list(CoachPayRule.objects.order_by('pk').values()), rules)
                transaction.set_rollback(True)

    def test_read_only_candidate_preview_matches_period_union_and_campus_scope(self):
        moved = self.coach('qa-preview-transferred')
        self.lesson(moved, day=END)
        moved.campuses.set([self.other])
        unassigned_draft = self.coach('qa-preview-draft-only', campus=self.other)
        self.statement(unassigned_draft)
        self.coach('qa-preview-roster-only')
        referrer = self.coach('qa-preview-referrer', campus=self.other)
        self.primary_group.referral_user = referrer.user
        self.primary_group.save(update_fields=['referral_user'])
        request = PAYROLL + 'batch-candidates/'
        before = list(PayrollStatement.all_objects.values())
        response = self.api.get(request, self.params())
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual([row['id'] for row in response.data['data']['list']],
                              [self.primary.pk, moved.pk, unassigned_draft.pk, referrer.pk])
        self.assertEqual(list(PayrollStatement.all_objects.values()), before)
        self.assertIn(self.api.get(request, self.params(campus=self.foreign_campus)).status_code, (403, 404))
        self.assertIn(self.api.get(request, self.params(), HTTP_X_CAMPUS_ID=self.other.pk).status_code, (403, 404))

    def test_single_explicit_empty_draft_preserves_scope_and_batch_intent(self):
        empty = self.coach('qa-r3-single-empty')
        url = PAYROLL + 'calculate/'
        selection = {'coach': empty.pk, **self.params()}
        without_confirmation = self.api.post(url, selection, format='json')
        self.assertEqual(without_confirmation.status_code, 400)
        self.assertEqual(without_confirmation.data['msg'], NO_WORK)
        self.assertEqual(self.api.post(url, {**selection, 'allow_empty_draft': 'true'}, format='json').status_code, 400)
        for mode, extra in (
            ('coaches', {'coach_ids': [empty.pk], **self.params()}),
            ('campus', self.params()),
            ('drafts', {'statement_ids': [99999999], 'campus': self.campus.pk}),
        ):
            batch = {'mode': mode, **extra}
            self.assertEqual(self.api.post(PAYROLL + 'batch-calculate/',
                                          {**batch, 'allow_empty_draft': True}, format='json').status_code, 400)
            rows = self.result_rows(self.batch_response(mode, **extra))
            self.assertNotIn(empty.pk, [row.get('coach_id') for row in rows if row['status'] == 'calculated'])
        self.assertFalse(PayrollStatement.all_objects.filter(coach=empty).exists())

        outsider = self.coach('qa-r3-single-foreign', campus=self.foreign_campus)
        for coach, campus in ((outsider, self.campus), (empty, self.other), (empty, self.foreign_campus)):
            denied = self.api.post(url, {'coach': coach.pk, **self.params(campus=campus), 'allow_empty_draft': True},
                                   format='json')
            self.assertIn(denied.status_code, (400, 403, 404))
        self.assertFalse(PayrollStatement.all_objects.filter(coach__in=(empty, outsider)).exists())

        confirmed = self.api.post(url, {**selection, 'allow_empty_draft': True}, format='json')
        self.assertEqual(confirmed.status_code, 200)
        result = confirmed.data['data']
        self.assertEqual((result['status'], result['total_amount'], result['lines']), ('draft', 0, []))
        draft = PayrollStatement.objects.get(pk=result['id'])
        manual = add_payroll_adjustment(statement=draft, description='合成補發', amount=137)
        after_adjustment = self.snapshot(draft)
        retried = self.api.post(url, {**selection, 'allow_empty_draft': True}, format='json')
        self.assertEqual((retried.status_code, retried.data['data']['id']), (200, draft.pk))
        self.assertEqual(self.snapshot(draft), after_adjustment)
        repeated = self.native(empty)
        self.assertEqual((repeated['id'], repeated['total_amount']), (draft.pk, 137))
        self.assertTrue(PayrollLine.objects.live().filter(pk=manual.pk, statement=draft).exists())

        locked = self.statement(self.coach('qa-r3-single-locked'), status='paid')
        original = self.snapshot(locked)
        self.assertEqual(self.api.post(url, {
            'coach': locked.coach_id, **self.params(), 'allow_empty_draft': True,
        }, format='json').status_code, 400)
        self.assertEqual(self.snapshot(locked), original)

        # A lesson finishing between the preview and opt-in must go through normal confirmation.
        finished = self.coach('qa-r3-finished-after-preview')
        self.lesson(finished, day=END)
        response = self.api.post(url, {'coach': finished.pk, **self.params(), 'allow_empty_draft': True}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PayrollStatement.all_objects.filter(coach=finished).exists())
        self.assertEqual(self.native(finished)['total_amount'], 2000)

    def test_paid_preview_and_skip_apply_only_to_the_same_campus_and_period(self):
        paid = self.statement(self.coach('qa-candidate-paid'), status='paid')
        review = self.statement(self.coach('qa-candidate-review'), status='review')
        other_period = self.statement(self.coach('qa-candidate-other-window'), status='paid', start=END)
        other_campus = PayrollStatement.objects.create(
            coach=self.coach('qa-candidate-other-campus', campus=self.other), campus=self.other,
            period_start=START, period_end=END, status='paid',
        )
        foreign = PayrollStatement.objects.create(
            coach=self.coach('qa-candidate-other-tenant', campus=self.foreign_campus), campus=self.foreign_campus,
            period_start=START, period_end=END, status='paid',
        )
        originals = self.snapshot(paid, review, other_period, other_campus, foreign)

        preview_path = PAYROLL + 'batch-candidates/'
        result = self.api.get(preview_path, self.params())
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data['data']['paid_coach_ids'], [paid.coach_id])
        self.assertCountEqual(result.data['data']['locked_coach_ids'], (paid.coach_id, review.coach_id))
        for campus in (self.other, self.foreign_campus):
            self.assertIn(self.api.get(preview_path, self.params(campus=campus)).status_code, (403, 404))

        response = self.batch_response('coaches', coach_ids=[paid.coach_id], **self.params())
        row, = self.result_rows(response)
        self.assertEqual((row['status'], row['statement_status'], row['statement_id']),
                         ('skipped_locked', 'paid', paid.pk))
        self.assertEqual(response.data['data']['statements'], [])
        self.assertEqual(self.snapshot(paid, review, other_period, other_campus, foreign), originals)

    def test_preview_separates_unfinished_only_across_years_without_creating_drafts(self):
        start, end = date(2031, 12, 29), date(2032, 1, 3)
        dec, jan = date(2031, 12, 31), date(2032, 1, 1)
        unfinished = self.coach('qa-r3-unfinished')
        _, shared_a = self.lesson(unfinished, day=dec, status='manually_assigned')
        _, shared_b = self.lesson(unfinished, day=dec, status='manually_assigned')
        self.lesson(unfinished, day=jan, status='manually_assigned')
        template = CourseTemplate.objects.create(course_type=self.course_type, duration_hours=2, name='合成跨年共用課')
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus, resort=self.north, template=template,
            date=dec, start_time=time(9), end_time=time(11), status='ready',
        )
        Reservation.objects.filter(pk__in=(shared_a.reservation_id, shared_b.reservation_id)).update(shared_course_class=shared)
        unfinished.campuses.set([self.other])

        self.lesson(self.primary, day=dec)
        self.lesson(self.primary, day=jan, status='manually_assigned')
        referrer = self.coach('qa-r3-commission')
        group, _ = self.lesson(self.primary, day=jan)
        group.referral_user = referrer.user
        group.save(update_fields=['referral_user'])
        self.lesson(referrer, day=jan, status='manually_assigned')
        for status in ('draft', 'paid'):
            coach = self.coach(f'qa-r3-preview-{status}')
            self.statement(coach, status=status, start=start, end=end)
            self.lesson(coach, day=jan, status='manually_assigned')
        outside = self.coach('qa-r3-outside', campus=self.other)
        self.lesson(outside, campus=self.other, day=jan, status='manually_assigned')
        foreign = self.coach('qa-r3-foreign', campus=self.foreign_campus)
        self.lesson(foreign, campus=self.foreign_campus, day=jan, status='manually_assigned')
        # A malformed cross-tenant assignment must not expose the coach under this tenant either.
        self.lesson(foreign, day=jan, status='manually_assigned')
        invalid = self.coach('qa-r3-invalid')
        self.lesson(invalid, day=jan, status='cancelled')
        self.lesson(invalid, day=start - timedelta(days=1), status='manually_assigned')
        test_order, _ = self.lesson(invalid, day=dec, status='manually_assigned')
        ReservationGroup.objects.filter(pk=test_order.pk).update(is_test=True)

        before = list(PayrollStatement.all_objects.values())
        result = self.api.get(PAYROLL + 'batch-candidates/', self.params(start=start, end=end))
        self.assertEqual(result.status_code, 200)
        preview = result.data['data']
        eligible = {coach['id'] for coach in preview['list']}
        self.assertTrue({self.primary.pk, referrer.pk}.issubset(eligible))
        self.assertEqual(preview.get('unfinished'), [{'id': unfinished.pk, 'name': unfinished.name, 'count': 2}])
        self.assertEqual(list(PayrollStatement.all_objects.values()), before)
        batch = self.result_rows(self.batch_response('campus', **self.params(start=start, end=end)))
        self.assertNotIn(unfinished.pk, [row.get('coach_id') for row in batch])
        self.assertFalse(PayrollStatement.all_objects.filter(coach=unfinished).exists())

    def test_batch_and_single_cannot_expand_staff_campus_or_tenant(self):
        self.assertEqual(self.native(self.primary)['total_amount'], 2000)
        staff, _ = self.staff('qa-review-scoped', ['payroll_statements'], campus=self.other)
        foreign, _ = self.staff('qa-review-scoped-foreign', ['payroll_statements'], campus=self.foreign_campus)
        snapshot = list(PayrollStatement.all_objects.values())
        for client in (staff, foreign):
            body = {'mode': 'campus', **self.params()}
            self.assertIn(client.post(PAYROLL + 'batch-calculate/', body, format='json').status_code, (403, 404))
            single = {'coach': self.primary.pk, **self.params()}
            self.assertIn(client.post(PAYROLL + 'calculate/', single, format='json').status_code, (400, 403, 404))
            listing = client.get(PAYROLL)
            if listing.status_code == 200:
                self.assertTrue(all(row['campus'] != self.campus.pk for row in listing.data['data']['list']))
            else:
                self.assertIn(listing.status_code, (403, 404))
        self.assertEqual(list(PayrollStatement.all_objects.values()), snapshot)

    def test_empty_new_single_and_selected_report_no_work_without_payroll_writes(self):
        self.assertEqual(self.native(self.primary)['total_amount'], 2000)
        for mode in ('single', 'coaches'):
            empty = self.coach('qa-review-empty-' + mode)
            self.lesson(empty, day=START - timedelta(days=1))
            self.lesson(empty, day=START, status='cancelled')
            self.lesson(empty, day=END, status='manually_assigned')
            with CaptureQueriesContext(connection) as sql:
                if mode == 'single':
                    result = self.native_response(empty).data
                else:
                    response = self.batch_response('coaches', **self.params(), coach_ids=[empty.pk])
                    result = self.result_rows(response)[0]
            with self.subTest(mode=mode, condition='no SQL write on either payroll table'):
                writes = [row['sql'] for row in sql if re.search(
                    r'^\s*(INSERT|UPDATE|DELETE)\b.*?\bcoach_payroll(statement|line)\b', row['sql'], re.I)]
                self.assertEqual(len(writes), 0, '不得先建空單再刪除')
                self.assertFalse(PayrollStatement.all_objects.filter(coach=empty).exists())
            with self.subTest(mode=mode, condition='exact no-work result'):
                self.assertEqual(result.get('reason') or result.get('msg'), NO_WORK)
                if mode == 'coaches':
                    self.assertNotEqual(result['status'], 'calculated')
                    self.assertIsNone(result.get('statement_id'))

    def test_empty_existing_draft_can_refresh_without_losing_manual_line_or_rule(self):
        draft = self.statement(self.primary, start=END, end=END)
        manual = add_payroll_adjustment(statement=draft, description='合成手動行', amount=67)
        rules = list(CoachPayRule.objects.filter(coach=self.primary).values())
        result = self.native(self.primary, start=END, end=END)
        self.assertEqual((result['id'], result['total_amount']), (draft.pk, 67))
        rows = self.result_rows(self.batch_response('drafts', campus=self.campus.pk, statement_ids=[draft.pk]))
        self.assertEqual((rows[0]['statement_id'], rows[0]['status']), (draft.pk, 'calculated'))
        self.assertTrue(PayrollLine.objects.live().filter(pk=manual.pk, statement=draft, total_amount=67).exists())
        self.assertEqual(list(CoachPayRule.objects.filter(coach=self.primary).values()), rules)

    def test_unfinished_lesson_counts_scope_dedup_year_boundary_and_amount(self):
        start, end = date(2031, 12, 29), date(2032, 1, 3)
        self.lesson(self.primary, day=start)
        _, shared_one = self.lesson(self.primary, day=date(2031, 12, 31), status='manually_assigned')
        _, shared_two = self.lesson(self.primary, day=shared_one.date, status='manually_assigned')
        self.lesson(self.primary, day=date(2032, 1, 1), status='manually_assigned')
        template = CourseTemplate.objects.create(course_type=self.course_type, duration_hours=2, name='合成共用課')
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus, resort=self.north, template=template,
            date=shared_one.date, start_time=time(9), end_time=time(11), status='ready',
        )
        Reservation.objects.filter(pk__in=[shared_one.reservation_id, shared_two.reservation_id]).update(shared_course_class=shared)
        self.lesson(self.primary, day=end, status='cancelled')
        self.lesson(self.primary, day=end + timedelta(days=1), status='manually_assigned')
        self.lesson(self.primary, day=start - timedelta(days=1), status='manually_assigned')
        self.lesson(self.primary, day=end, status='manually_assigned', campus=self.other)
        self.lesson(self.coach('qa-review-unrelated'), day=end, status='manually_assigned')
        test_order, _ = self.lesson(self.primary, day=end, status='manually_assigned')
        ReservationGroup.objects.filter(pk=test_order.pk).update(is_test=True)
        unpaid, _ = self.lesson(self.primary, day=end, status='manually_assigned')
        unpaid.payments.update(status='unpaid')
        _, unscheduled = self.lesson(self.primary, day=end, status='manually_assigned')
        Booking.objects.filter(pk=unscheduled.pk).update(is_scheduled=False)
        _, removed = self.lesson(self.primary, day=end, status='manually_assigned')
        Booking.all_objects.filter(pk=removed.pk).update(is_deleted=True)

        baseline = self.native(self.primary, start=start, end=end)
        self.assertEqual(baseline['course_pay'], 2000)
        for mode, params in (
            ('coaches', {**self.params(start=start, end=end), 'coach_ids': [self.primary.pk]}),
            ('drafts', {'campus': self.campus.pk, 'statement_ids': [baseline['id']]}),
        ):
            with self.subTest(mode=mode):
                response = self.batch_response(mode, **params)
                row = self.result_rows(response)[0]
                saved = response.data['data']['statements'][0]
                self.assertEqual({key: saved[key] for key in MONEY_FIELDS}, {key: baseline[key] for key in MONEY_FIELDS})
                self.assertEqual(row.get('unfinished_lesson_count'), 2,
                                 '跨年只算校區本期同一教練的兩堂有效未完課，合班不得重複')

    def test_each_locked_status_is_identified_and_unmodified(self):
        locked = [self.statement(self.coach('qa-review-' + status), status=status)
                  for status in ('review', 'confirmed', 'paid')]
        before = self.snapshot(*locked)
        for mode, params in (
            ('drafts', {'campus': self.campus.pk, 'statement_ids': [item.pk for item in locked]}),
            ('coaches', {**self.params(), 'coach_ids': [item.coach_id for item in locked]}),
        ):
            rows = self.result_rows(self.batch_response(mode, **params))
            self.assertEqual([(row['statement_id'], row['status'], row['statement_status']) for row in rows],
                             [(item.pk, 'skipped_locked', item.status) for item in locked])
        self.assertEqual(self.snapshot(*locked), before)


class Payroll255ReviewVisibility(Payroll255Fixture, TestCase):
    def read(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.json().get('data', response.json())

    def test_order_fields_excluded_at_list_and_detail_per_role_keeps_lesson_data(self):
        day = timezone.localdate()
        when = datetime.combine(day - timedelta(days=2), time(19, 13, 28), TAIPEI)
        group, booking = self.lesson(self.primary, day=day)
        token = 'QA-PRIVATE-SERIALIZED-255'
        ReservationGroup.objects.filter(pk=group.pk).update(order_number=token, created_at=when)
        statement = self.statement(self.primary)
        completion = (day + timedelta(days=2)).isoformat()
        line = self.line(statement, 'referral', booking, metadata={'referral_completion_date': completion})
        url = f'{PAYROLL}{statement.pk}/'
        order_url = f'{BASE}orders/{group.pk}/'

        owner = self.read(self.api, url)
        self.assertEqual(self.projection(owner, line)['order_number'], token)
        self.assertEqual(self.projection(owner, line)['ordered_at'], when.isoformat())
        for role, grants in (
            ('campus_principal', ['payroll_statements', 'order_view']),
            ('campus_manager', ['payroll_statements', 'order_view']),
            ('hq_admin', ['payroll_statements']),
        ):
            client, _ = self.staff('qa-review-salary-only-' + role, grants, role=role)
            order = client.get(order_url)
            if role == 'hq_admin':
                self.assertIn(order.status_code, (403, 404))
            else:
                self.assertEqual(order.status_code, 200, '校區排課訂單有權讀取的控制組')
                self.assertNotIn(token, order.content.decode())
            for entry in (url, PAYROLL):
                payload = self.read(client, entry)
                with self.subTest(role=role, entry=entry, part='private fields'):
                    self.assertFalse(PRIVATE_FIELDS & set(response_keys(payload)))
                    for value in (token, when.isoformat(), when.date().isoformat()):
                        self.assertNotIn(value, str(payload))
                with self.subTest(role=role, entry=entry, part='safe fields'):
                    current = payload if entry == url else next(row for row in payload['list'] if row['id'] == statement.pk)
                    context = self.projection(current, line)
                    self.assertEqual((context.get('resort_name'), context.get('lesson_date')),
                                     (self.north.display_name, day.isoformat()))
                    self.assertEqual(context.get('referral_completion_date'), completion)

        for campus, grants in ((self.foreign_campus, ['payroll_statements']), (self.campus, ['order_view'])):
            client, _ = self.staff('qa-review-salary-denied-' + campus.code, grants, campus=campus)
            for entry in (url, PAYROLL):
                response = client.get(entry)
                self.assertIn(response.status_code, (403, 404))
                self.assertNotIn(token, response.content.decode())

    def test_private_projection_small_and_large_query_budget(self):
        principal, _ = self.staff('qa-review-budget', ['payroll_statements', 'order_view'], role='campus_principal')
        item = self.statement(self.primary)
        self.line(item, 'referral', self.primary_booking)
        with CaptureQueriesContext(connection) as small:
            self.read(principal, PAYROLL)
        for index in range(4):
            coach = self.coach(f'qa-review-budget-{index}')
            statement = self.statement(coach)
            for day in range(10):
                _, booking = self.lesson(coach, day=START + timedelta(days=day))
                self.line(statement, 'referral', booking)
        with CaptureQueriesContext(connection) as large:
            rows = self.read(principal, PAYROLL)['list']
        self.assertEqual(len(rows), 5)
        self.assertEqual(sum(len(row['lines']) for row in rows), 46)
        self.assertLessEqual(len(large), len(small) + 1)
        self.assertLessEqual(len(large), 12)
        print(f'255 review scoped list SQL {len(small)} → {len(large)} with 2 → 46 lines')

    def test_real_referral_completion_cross_month_and_unknown(self):
        referrer = self.coach('qa-review-completion')
        group, first = self.lesson(self.primary, day=date(2032, 3, 31))
        Booking.objects.create(reservation=first.reservation, date=date(2032, 4, 2),
                               start_time=time(9), end_time=time(11), is_scheduled=True)
        placed = datetime(2032, 2, 26, 17, 12, tzinfo=TAIPEI)
        ReservationGroup.objects.filter(pk=group.pk).update(referral_user=referrer.user, created_at=placed)
        saved = self.native(referrer)
        draft = PayrollStatement.objects.get(pk=saved['id'])
        line = draft.lines.get(line_type='referral')
        self.assertEqual((line.total_amount, line.metadata['referral_completion_date']), (800, '2032-04-02'))
        unknown = self.line(draft, 'referral', metadata={})
        snapshot = self.snapshot(draft)
        detail = self.detail(draft)
        context = self.projection(detail, line)
        self.assertEqual((context['ordered_date'], context['lesson_date']), ('2032-02-26', '2032-03-31'))
        self.assertEqual(context.get('referral_completion_date'), '2032-04-02')
        self.assertIn('referral_completion_date', self.projection(detail, unknown))
        self.assertIsNone(self.projection(detail, unknown)['referral_completion_date'])
        self.assertEqual(self.snapshot(draft), snapshot)

    def test_platform_admin_order_notice_keeps_existing_order_and_referral_gates(self):
        actor = User.objects.create_user('qa-review-platform', is_superuser=True, is_staff=True)
        self.assertIsNone(staff_profile(actor, self.tenant))
        platform = APIClient()
        platform.force_authenticate(actor)
        url = f'{BASE}orders/{self.primary_group.pk}/'
        eligible = self.read(platform, url)
        self.assertNotIn('referral', eligible)
        self.assertEqual(platform.get(url + 'referral/').status_code, 403)
        self.assertEqual(platform.put(url + 'referral/', {'referral_user_id': self.primary.user_id},
                                      format='json').status_code, 403)
        self.assertEqual(platform.get(f'{BASE}orders/99999999/').status_code, 404)
        self.assertEqual(eligible.get('referral_access_notice'), EXACT_NOTICE)
