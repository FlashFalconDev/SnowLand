from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import ModuleInfo, ModuleSetting
from booking.models import MemberLoyaltyAccount, NotificationDelivery, NotificationTemplate, OrderLoyalty
from booking.models import OrderRevision, Payment
from booking.operations import record_order_revision

from . import tests_bank_reconcile as base

APPLY_URL = '/api/admin/snowland/payments/bank-reconcile/apply/'
REVERT_URL = '/api/admin/snowland/payments/bank-reconcile/revert/'
RECENT_URL = '/api/admin/snowland/payments/bank-reconcile/applied/'
BANK_DAY = base.BANK_DAY


def apply_item(row, match, *, changes=None, confirm=False, overwrite=False, expected=None):
    """Build one apply row exactly from what the preview showed."""
    return {
        'payment_id': match['payment_id'],
        'bank': {'row_number': row['row_number'], 'date': row['bank_date'], 'amount': row['amount'],
                 'tails': row['tails'], 'flags': match['flags']},
        'expected': expected or {'status': match['payment_status'], 'bank_account': match['system_account'],
                                 'bank_posted_date': match['system_posted_date']},
        'changes': [{'field': c['field'], 'new': c['new']} for c in (match['changes'] if changes is None else changes)],
        'confirm_suggestion': confirm,
        'confirm_overwrite': overwrite,
    }


class BankReconcileApplyTests(TestCase):
    setUp = base.BankReconcileApiTests.setUp
    actor = base.BankReconcileApiTests.actor
    order = base.BankReconcileApiTests.order
    post = base.BankReconcileApiTests.post
    preview = base.BankReconcileApiTests.preview
    row = staticmethod(base.BankReconcileApiTests.row)

    def apply(self, *items, api=None, tolerance=3):
        response = (api or self.hq).post(APPLY_URL, {'tolerance_days': tolerance, 'rows': list(items)}, format='json')
        self.assertEqual(response.status_code, 200, getattr(response, 'data', response.content))
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        return response.data['data']

    def revert(self, payment_id, entry_id, api=None):
        return (api or self.hq).post(REVERT_URL, {'payment_id': payment_id, 'entry_id': entry_id}, format='json')

    def first(self, data, index=0):
        row = data['rows'][index]
        return row, row['matches'][0]

    def values(self, payment):
        payment.refresh_from_db()
        return payment.status, payment.bank_account, payment.bank_posted_date

    def set_mode(self, mode):
        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': '預約'})
        ModuleSetting.objects.update_or_create(client=self.tenant, module=module,
                                               defaults={'settings': {'manual_payment_posting_date_mode': mode}})

    # ------------------------------------------------------------ apply

    def test_t1_apply_marks_paid_and_fills_date_with_audit_entry(self):
        group, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        result = self.apply(apply_item(row, match))
        self.assertEqual((result['applied'], result['rejected']), (1, 0))
        outcome = result['results'][0]
        self.assertEqual((outcome['status'], outcome['payment_id'], outcome['bank_row']), ('applied', payment.pk, 2))
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))
        entry, = payment.DataJSON['bank_reconcile']
        self.assertEqual(entry['id'], outcome['entry_id'])
        self.assertEqual(entry['before'], {'status': 'pending', 'bank_account': '45678', 'bank_posted_date': None})
        self.assertEqual(entry['after'], {'status': 'paid', 'bank_account': '45678', 'bank_posted_date': '2026-12-10'})
        self.assertEqual((entry['bank_date'], entry['amount'], entry['tier'], entry['applied_by']),
                         ('2026-12-10', 12000, 'T1', 'bank-hq'))
        self.assertNotIn('memo', entry, 'raw bank text is never stored')
        self.assertIn('settlement', payment.DataJSON, 'paid path stores the settlement receipt')
        revision = OrderRevision.objects.get(group=group)
        self.assertIn('銀行對帳套用', revision.reason)

    def test_apply_uses_manual_settlement_without_untracked_side_effects(self):
        manual_group, manual_payment = self.order(9000, tail='11111', created=BANK_DAY - timedelta(days=200),
                                                  lesson=BANK_DAY - timedelta(days=100))
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        calls = {}
        targets = {
            'loyalty': 'booking.loyalty.sync_order_loyalty',
            'notify': 'booking.operations.schedule_group_notifications',
            'capacity': 'booking.capacity.record_paid_capacity_conflict',
        }
        patches = {key: patch(path) for key, path in targets.items()}
        mocks = {key: p.start() for key, p in patches.items()}
        try:
            response = self.hq.patch(f'/api/admin/snowland/orders/{manual_group.pk}/', {
                'action': 'save', 'payment_status': 'paid', 'bank_posted_date': '2026-12-09',
            }, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            calls['manual'] = {key: mock.call_count for key, mock in mocks.items()}
            self.assertEqual(mocks['notify'].call_args.args[1], 'payment_confirmed')
            for mock in mocks.values():
                mock.reset_mock()
            self.assertEqual(self.apply(apply_item(row, match))['applied'], 1)
            calls['apply'] = {key: mock.call_count for key, mock in mocks.items()}
        finally:
            for p in patches.values():
                p.stop()
        self.assertEqual(calls['manual'], {'loyalty': 1, 'notify': 1, 'capacity': 1})
        self.assertEqual(calls['apply'], {'loyalty': 0, 'notify': 0, 'capacity': 0})
        manual_payment.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(set(manual_payment.DataJSON) | {'bank_reconcile'}, set(payment.DataJSON))
        self.assertEqual(set(manual_payment.DataJSON['settlement']), set(payment.DataJSON['settlement']))

    def test_only_listed_rows_are_written(self):
        _, first = self.order(12000, tail='45678')
        _, second = self.order(8000, tail='22222')
        data = self.preview([self.row(), self.row(amount='8,000', memo='轉入 0000022222')])
        row, match = self.first(data)
        self.assertEqual(data['rows'][1]['tier'], 'T1')
        self.assertEqual(self.apply(apply_item(row, match))['applied'], 1)
        self.assertEqual(self.values(first)[0], 'paid')
        self.assertEqual(self.values(second), ('pending', '22222', None))
        self.assertNotIn('bank_reconcile', second.DataJSON)

    def test_rejects_empty_or_malformed_requests_without_writing(self):
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        self.assertEqual(self.hq.post(APPLY_URL, {'rows': []}, format='json').status_code, 400)
        self.assertEqual(self.hq.post(APPLY_URL, {'rows': [apply_item(row, match)], 'tolerance_days': '3'},
                                      format='json').status_code, 400)
        bad = apply_item(row, match)
        bad['changes'].append({'field': 'status', 'new': 'paid'})
        result = self.apply(bad, {**apply_item(row, match), 'bank': {**apply_item(row, match)['bank'], 'date': '12/10'}})
        self.assertEqual([item['code'] for item in result['results']], ['invalid_row', 'invalid_row'])
        self.assertEqual(self.values(payment), ('pending', '45678', None))

    def test_t3_and_t4_need_explicit_per_row_confirmation(self):
        _, t3 = self.order(12000, tail='11111', posted=BANK_DAY - timedelta(days=1))
        row, match = self.first(self.preview([self.row()]))
        self.assertEqual(match['tier'], 'T3')
        rejected = self.apply(apply_item(row, match))['results'][0]
        self.assertEqual((rejected['status'], rejected['code']), ('rejected', 'needs_confirmation'))
        self.assertEqual(self.values(t3), ('pending', '11111', BANK_DAY - timedelta(days=1)))
        applied = self.apply(apply_item(row, match, confirm=True))['results'][0]
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['before']['bank_account'], '11111')
        self.assertEqual(applied['after']['bank_account'], '45678')
        self.assertEqual(self.values(t3), ('paid', '45678', BANK_DAY))

        _, t4 = self.order(7000, created=BANK_DAY - timedelta(days=2))
        row, match = self.first(self.preview([self.row(amount='7,000', memo='現金存入')]))
        self.assertEqual(match['tier'], 'T4')
        self.assertEqual(self.apply(apply_item(row, match))['results'][0]['code'], 'needs_confirmation')
        self.assertEqual(self.values(t4)[0], 'pending')

    def test_server_rechecks_flags_and_tier_instead_of_trusting_the_client(self):
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row(memo='轉入 0000045678 / 對方 0000099999')]))
        self.assertIn('multi_tail', match['flags'])
        forged = apply_item(row, match)
        forged['bank']['flags'] = []
        self.assertEqual(self.apply(forged)['results'][0]['code'], 'needs_confirmation')
        # A row-level flag the client saw (several orders for one bank row) also forces confirmation.
        claimed = apply_item(row, match)
        claimed['bank'] = {**claimed['bank'], 'tails': ['45678'], 'flags': ['multi_order']}
        self.assertEqual(self.apply(claimed)['results'][0]['code'], 'needs_confirmation')
        self.assertEqual(self.values(payment)[0], 'pending')

    def test_changes_must_equal_what_the_server_recomputes(self):
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        forged = apply_item(row, match, changes=[*match['changes'], {'field': 'bank_account', 'new': '99999'}])
        partial = apply_item(row, match, changes=[{'field': 'bank_posted_date', 'new': '2026-12-10'}])
        result = self.apply(forged, partial)
        self.assertEqual([item['code'] for item in result['results']], ['changes_differ', 'duplicate'])
        self.assertEqual(self.apply(partial)['results'][0]['code'], 'changes_differ')
        self.assertEqual(self.values(payment), ('pending', '45678', None))

    def test_row_changed_after_preview_is_rejected_and_others_still_apply(self):
        _, changed = self.order(12000, tail='45678')
        _, untouched = self.order(8000, tail='22222')
        data = self.preview([self.row(), self.row(amount='8,000', memo='轉入 0000022222')])
        Payment.objects.filter(pk=changed.pk).update(bank_account='45679')
        result = self.apply(*(apply_item(row, row['matches'][0]) for row in data['rows']))
        first, second = result['results']
        self.assertEqual((first['status'], first['code']), ('rejected', 'changed_since_preview'))
        self.assertIn('後五碼', first['detail'])
        self.assertEqual(second['status'], 'applied')
        self.assertEqual(self.values(changed), ('pending', '45679', None))
        self.assertEqual(self.values(untouched), ('paid', '22222', BANK_DAY))

    def test_paid_with_other_date_is_only_overwritten_after_explicit_confirmation(self):
        earlier = BANK_DAY - timedelta(days=5)
        _, payment = self.order(12000, tail='45678', status='paid', posted=earlier)
        row, match = self.first(self.preview([self.row()]))
        self.assertEqual(match['changes'], [])
        overwrite = [{'field': 'bank_posted_date', 'old': '2026-12-05', 'new': '2026-12-10'}]
        result = self.apply(apply_item(row, match, changes=overwrite, confirm=True))
        self.assertEqual(result['results'][0]['code'], 'nothing_to_apply')
        self.assertEqual(self.values(payment), ('paid', '45678', earlier))
        with patch('booking.operations.schedule_group_notifications') as notify:
            result = self.apply(apply_item(row, match, changes=overwrite, confirm=True, overwrite=True))
        self.assertEqual(result['results'][0]['status'], 'applied')
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))
        notify.assert_not_called()  # same as the manual path: re-dating a paid order sends no new notice

    def test_refunded_and_amount_mismatch_rows_have_nothing_to_apply(self):
        _, payment = self.order(12000, tail='45678', status='refunded')
        row, match = self.first(self.preview([self.row()]))
        result = self.apply(apply_item(row, match, changes=[{'field': 'status', 'new': 'paid'}], confirm=True))
        self.assertEqual(result['results'][0]['code'], 'nothing_to_apply')
        self.assertEqual(self.values(payment)[0], 'refunded')

    def test_required_posting_mode_is_met_by_bank_date(self):
        self.set_mode('required')
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        self.assertEqual(self.apply(apply_item(row, match))['applied'], 1)
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))

    def test_disabled_posting_mode_rejects_through_the_shared_path(self):
        self.set_mode('disabled')
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        outcome = self.apply(apply_item(row, match))['results'][0]
        self.assertEqual(match['blocked_reasons'][0]['code'], 'posting_date_disabled')
        self.assertEqual((outcome['code'], outcome['detail']), ('unsafe_to_revert', '此租戶已停用入帳日期輸入'))
        self.assertEqual(self.values(payment), ('pending', '45678', None))
        self.assertFalse(OrderRevision.objects.exists())

    def test_payment_outside_the_candidate_statuses_is_rejected_without_aborting_other_rows(self):
        _, expired = self.order(12000, tail='45678')
        _, other = self.order(8000, tail='22222')
        data = self.preview([self.row(), self.row(amount='8,000', memo='轉入 0000022222')])
        Payment.objects.filter(pk=expired.pk).update(status='expired')
        first = apply_item(data['rows'][0], data['rows'][0]['matches'][0])
        first['expected']['status'] = 'expired'
        result = self.apply(first, apply_item(data['rows'][1], data['rows'][1]['matches'][0]))
        self.assertEqual([item.get('code', item['status']) for item in result['results']], ['not_candidate', 'applied'])
        self.assertEqual(self.values(expired)[0], 'expired')
        self.assertEqual(self.values(other)[0], 'paid')

    def test_cross_tenant_payment_is_not_found(self):
        _, foreign = self.order(12000, tenant=self.other_tenant, tail='45678')
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        item = apply_item(row, match)
        item['payment_id'] = foreign.pk
        self.assertEqual(self.apply(item)['results'][0]['code'], 'not_found')
        self.assertEqual(self.values(foreign), ('pending', '45678', None))
        self.assertEqual(self.values(payment)[0], 'pending')

    def test_preview_marks_applied_rows_and_stays_read_only(self):
        _, payment = self.order(12000, tail='45678')
        row, match = self.first(self.preview([self.row()]))
        self.assertFalse(match['applied'])
        self.apply(apply_item(row, match))
        before = self.values(payment)
        with CaptureQueriesContext(connection) as queries:
            again = self.preview([self.row()])
        writes = [q['sql'] for q in queries.captured_queries
                  if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(writes, [])
        self.assertTrue(again['rows'][0]['matches'][0]['applied'])
        self.assertEqual(self.values(payment), before)

    def test_reupload_keys_applied_by_bank_row_so_a_same_day_same_amount_row_stays_open(self):
        """Review r2: re-uploading the same file must not lock row 3 just because row 2 (same date + amount) is applied."""
        _, p = self.order(12000)
        _, q = self.order(12000)
        cash = [self.row(memo='現金存入'), self.row(memo='現金存入')]
        second, third = self.preview(cash)['rows']
        pick = lambda row, payment: next(m for m in row['matches'] if m['payment_id'] == payment.pk)
        self.assertEqual(self.apply(apply_item(second, pick(second, p), confirm=True))['results'][0]['status'], 'applied')

        second, third = self.preview(cash)['rows']
        self.assertEqual((second['row_number'], third['row_number']), (2, 3))
        self.assertTrue(pick(second, p)['applied'])
        self.assertFalse(pick(third, p)['applied'], 'P is applied to row 2, not row 3')
        self.assertFalse(pick(third, q)['applied'])
        self.assertEqual(pick(second, p)['applied_other_rows'], [])
        self.assertEqual(pick(third, p)['applied_other_rows'], [2])
        self.assertEqual(pick(third, q)['applied_other_rows'], [])

        result = self.apply(apply_item(third, pick(third, q), confirm=True))['results'][0]
        self.assertEqual(result['status'], 'applied', result)
        self.assertEqual(self.values(q)[0], 'paid')

    # ------------------------------------------------------------ one bank row, one order

    def strip_flags(self, item):
        item['bank'] = {**item['bank'], 'flags': []}
        return item

    def test_one_bank_row_matching_two_orders_needs_confirmation_even_without_client_flags(self):
        """Review r1: the server recomputes multi_order itself; dropping flags must not skip the confirmation."""
        _, first = self.order(12000, tail='45678')
        _, second = self.order(12000, tail='45678')
        row, = self.preview([self.row()])['rows']
        self.assertEqual([m['tier'] for m in row['matches']], ['T1', 'T1'])
        self.assertIn('multi_order', row['flags'])
        result = self.apply(*(self.strip_flags(apply_item(row, match)) for match in row['matches']))
        self.assertEqual([item['code'] for item in result['results']], ['needs_confirmation', 'duplicate_bank_row'])
        self.assertEqual(self.values(first), ('pending', '45678', None))
        self.assertEqual(self.values(second), ('pending', '45678', None))

    def test_same_bank_row_twice_in_one_request_only_applies_the_first(self):
        _, first = self.order(12000, tail='45678')
        _, second = self.order(12000, tail='45678')
        row, = self.preview([self.row()])['rows']
        result = self.apply(*(apply_item(row, match, confirm=True) for match in row['matches']))
        self.assertEqual([item.get('code', item['status']) for item in result['results']],
                         ['applied', 'duplicate_bank_row'])
        self.assertEqual(self.values(first)[0], 'paid')
        self.assertEqual(self.values(second), ('pending', '45678', None))
        self.assertNotIn('bank_reconcile', second.DataJSON)

    def test_confirmed_bank_row_cannot_be_applied_to_a_second_order_later(self):
        _, first = self.order(12000, tail='45678')
        _, second = self.order(12000, tail='45678')
        row, = self.preview([self.row()])['rows']
        one, two = row['matches']
        applied = self.apply(apply_item(row, one, confirm=True))['results'][0]
        self.assertEqual(applied['status'], 'applied')
        result = self.apply(apply_item(row, two, confirm=True))['results'][0]
        self.assertEqual(result['code'], 'bank_row_already_applied')
        self.assertEqual(self.values(second), ('pending', '45678', None))
        # After reverting the first apply, the bank row is free for the other order.
        self.assertEqual(self.revert(first.pk, applied['entry_id']).status_code, 200)
        self.assertEqual(self.apply(apply_item(row, two, confirm=True))['results'][0]['status'], 'applied')
        self.assertEqual(self.values(first), ('pending', '45678', None))
        self.assertEqual(self.values(second)[0], 'paid')

    def test_server_recomputes_multi_bank_within_the_request(self):
        _, tailed = self.order(12000, tail='45678')
        _, untailed = self.order(12000)
        data = self.preview([self.row(), self.row(day='2026/12/11', memo='現金存入')])
        first, second = data['rows']
        self.assertEqual([m['payment_id'] for m in first['matches']], [tailed.pk])
        self.assertIn('multi_bank', first['matches'][0]['flags'])
        other = next(m for m in second['matches'] if m['payment_id'] == untailed.pk)
        alone = self.strip_flags(apply_item(first, first['matches'][0]))
        result = self.apply(alone, apply_item(second, other, confirm=True))
        self.assertEqual([item.get('code', item['status']) for item in result['results']],
                         ['needs_confirmation', 'applied'])
        self.assertEqual(self.values(tailed), ('pending', '45678', None))

    def test_payment_that_is_not_a_best_tier_candidate_is_rejected(self):
        _, t1 = self.order(12000, tail='45678')
        _, t4 = self.order(12000)
        row, = self.preview([self.row()])['rows']
        self.assertEqual([m['payment_id'] for m in row['matches']], [t1.pk])
        forged = apply_item(row, row['matches'][0], confirm=True)
        forged['payment_id'] = t4.pk
        forged['expected'] = {'status': 'pending', 'bank_account': '', 'bank_posted_date': None}
        forged['changes'] = [{'field': 'status', 'new': 'paid'}, {'field': 'bank_posted_date', 'new': '2026-12-10'},
                             {'field': 'bank_account', 'new': '45678'}]
        self.assertEqual(self.apply(forged)['results'][0]['code'], 'not_best_match')
        self.assertEqual(self.values(t4)[0], 'pending')

    # ------------------------------------------------------------ revert

    def applied(self, payment_tail='45678', **order):
        group, payment = self.order(12000, tail=payment_tail, **order)
        row, match = self.first(self.preview([self.row()]))
        outcome = self.apply(apply_item(row, match, confirm=bool(match['suggest_only'])))['results'][0]
        self.assertEqual(outcome['status'], 'applied', outcome)
        return group, payment, outcome['entry_id']

    def test_revert_restores_previous_values_through_the_status_path(self):
        group, payment, entry_id = self.applied()
        response = self.revert(payment.pk, entry_id)
        self.assertEqual(response.status_code, 200, response.data)
        body = response.data['data']
        self.assertEqual(body['restored'], {'status': 'pending', 'bank_account': '45678', 'bank_posted_date': None})
        self.assertEqual(body['notes'], [])
        self.assertEqual(self.values(payment), ('pending', '45678', None))
        entry, = payment.DataJSON['bank_reconcile']
        self.assertNotIn('settlement', payment.DataJSON)
        self.assertNotIn('settlement_confirmations', payment.DataJSON)
        self.assertEqual(entry['reverted_by'], 'bank-hq')
        self.assertIsNotNone(entry['reverted_at'])
        self.assertIn('銀行對帳還原', OrderRevision.objects.filter(group=group).latest('version').reason)
        again = self.revert(payment.pk, entry_id)
        self.assertEqual((again.status_code, again.data['code']), (409, 'already_reverted'))

    def test_revert_restores_corrected_tail(self):
        _, payment, entry_id = self.applied(payment_tail='11111', posted=BANK_DAY - timedelta(days=1))
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))
        self.assertEqual(self.revert(payment.pk, entry_id).status_code, 200)
        self.assertEqual(self.values(payment), ('pending', '11111', BANK_DAY - timedelta(days=1)))

    def test_paid_overwrite_rejects_tail_and_keeps_date_only_even_with_notifications(self):
        _, payment = self.order(12000, status='paid', tail='11111', posted=BANK_DAY - timedelta(days=1))
        NotificationTemplate.objects.create(
            client=self.tenant, event='payment_confirmed', channel='email', name='付款確認',
        )
        row, match = self.first(self.preview([self.row()]))
        self.assertIn('paid_account_differs', match['flags'])
        self.assertEqual(match['blocked_reasons'], [])
        date_change = {'field': 'bank_posted_date', 'new': BANK_DAY.isoformat()}
        forged = apply_item(row, match, changes=[date_change, {'field': 'bank_account', 'new': '45678'}],
                            confirm=True, overwrite=True)
        self.assertEqual(self.apply(forged)['results'][0]['code'], 'paid_date_only')
        self.assertEqual(self.values(payment), ('paid', '11111', BANK_DAY - timedelta(days=1)))
        item = apply_item(row, match, changes=[date_change], confirm=True, overwrite=True)
        outcome = self.apply(item)['results'][0]
        self.assertEqual(self.values(payment), ('paid', '11111', BANK_DAY))
        self.assertEqual(self.revert(payment.pk, outcome['entry_id']).status_code, 200)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_status_rechecks_loyalty_and_activated_template_after_preview(self):
        group, payment = self.order(12000, tail='45678')
        template = NotificationTemplate.objects.create(
            client=self.tenant, campus=self.campus, event='payment_confirmed', channel='email',
            name='付款確認', is_active=False,
        )
        row, match = self.first(self.preview([self.row()]))
        self.assertEqual(match['blocked_reasons'], [])
        user = User.objects.create_user('bank-loyalty-user')
        account = MemberLoyaltyAccount.objects.create(user=user, client=self.tenant)
        loyalty = OrderLoyalty.objects.create(group=group, account=account, policy_revision=1, rules={})
        NotificationTemplate.objects.filter(pk=template.pk).update(is_active=True)
        result = self.apply(apply_item(row, match))['results'][0]
        self.assertEqual(result['code'], 'unsafe_to_revert')
        self.assertIn('會員紅利', result['detail'])
        self.assertIn('通知範本', result['detail'])
        _, updated_match = self.first(self.preview([self.row()]))
        self.assertEqual([reason['code'] for reason in updated_match['blocked_reasons']],
                         ['loyalty', 'payment_confirmation'])
        loyalty.refresh_from_db()
        self.assertIsNone(loyalty.paid_base)
        self.assertEqual(self.values(payment), ('pending', '45678', None))
        self.assertEqual(NotificationDelivery.objects.count(), 0)
        self.assertEqual(OrderRevision.objects.count(), 0)

    def test_recorded_capacity_conflict_blocks_preview_and_apply(self):
        _, payment = self.order(12000, tail='45678')
        data = {'capacity_conflict': {'conflicts': [{'code': 'full'}]}}
        Payment.objects.filter(pk=payment.pk).update(DataJSON=data)
        row, match = self.first(self.preview([self.row()]))
        self.assertEqual([reason['code'] for reason in match['blocked_reasons']], ['capacity_conflict'])
        self.assertEqual(self.apply(apply_item(row, match))['results'][0]['code'], 'unsafe_to_revert')
        self.assertEqual(self.values(payment), ('pending', '45678', None))
        self.assertEqual(payment.DataJSON, data)

    def test_restore_preserves_older_settlement_and_unrelated_payment_data(self):
        prior = {'settlement': {'amount': 12000}, 'settlement_confirmations': [{'amount': 12000}], 'other': True}
        _, payment = self.order(12000, tail='45678')
        Payment.objects.filter(pk=payment.pk).update(DataJSON=prior)
        row, match = self.first(self.preview([self.row()]))
        outcome = self.apply(apply_item(row, match))['results'][0]
        self.assertEqual(self.revert(payment.pk, outcome['entry_id']).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual({key: payment.DataJSON[key] for key in prior}, prior)

    def test_status_revert_refuses_new_unsent_and_sent_confirmation(self):
        group, payment, entry_id = self.applied()
        template = NotificationTemplate.objects.create(
            client=self.tenant, event='payment_confirmed', channel='email', name='付款確認',
        )
        delivery = NotificationDelivery.objects.create(
            group=group, template=template, recipient='demo@example.test', scheduled_at=timezone.now(),
        )
        for status in ('scheduled', 'sent'):
            with self.subTest(status=status):
                NotificationDelivery.objects.filter(pk=delivery.pk).update(status=status)
                entry, = self.hq.get(RECENT_URL).data['data']['entries']
                self.assertFalse(entry['can_revert'])
                response = self.revert(payment.pk, entry_id)
                self.assertEqual((response.status_code, response.data['code']), (409, 'unsafe_to_revert'))
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))

    def test_old_status_entry_requires_manual_review(self):
        _, payment, entry_id = self.applied()
        payment.refresh_from_db()
        del payment.DataJSON['bank_reconcile'][0]['status_revert']
        Payment.objects.filter(pk=payment.pk).update(DataJSON=payment.DataJSON)
        entry, = self.hq.get(RECENT_URL).data['data']['entries']
        self.assertFalse(entry['can_revert'])
        self.assertIn('舊版', entry['blocked_reason'])
        self.assertEqual(self.revert(payment.pk, entry_id).status_code, 409)

    def test_revert_is_refused_when_someone_changed_the_payment_after_apply(self):
        _, payment, entry_id = self.applied()
        Payment.objects.filter(pk=payment.pk).update(bank_posted_date=BANK_DAY - timedelta(days=1))
        response = self.revert(payment.pk, entry_id)
        self.assertEqual((response.status_code, response.data['code']), (409, 'changed_after_apply'))
        self.assertIn('入帳日', response.data['detail'])
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY - timedelta(days=1)))
        entry, = payment.DataJSON['bank_reconcile']
        self.assertIsNone(entry['reverted_at'])

    def test_revert_is_refused_when_the_paid_path_refuses_the_status_change(self):
        _, payment, entry_id = self.applied()
        with patch('booking.amendment_workflow.active_refunds') as refunds:
            refunds.return_value.exists.return_value = True
            response = self.revert(payment.pk, entry_id)
        self.assertEqual((response.status_code, response.data['code']), (409, 'status_path_rejected'))
        self.assertIn('差額退款', response.data['detail'])
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))

    def test_revert_unknown_entry_and_other_tenant(self):
        _, payment, entry_id = self.applied()
        self.assertEqual(self.revert(payment.pk, 'nope').status_code, 404)
        other = self.actor('other-hq', role='hq_admin', tenant=self.other_tenant)
        response = other.post('/api/admin/other/payments/bank-reconcile/revert/',
                              {'payment_id': payment.pk, 'entry_id': entry_id}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.values(payment)[0], 'paid')

    # ------------------------------------------------------------ stacked applies, reverted newest first

    def redate(self, payment, day):
        """Apply another bank row (same amount and tail) that only overwrites the posted date of a paid payment."""
        row, match = self.first(self.preview([self.row(day=f'2026/12/{day}')]))
        item = apply_item(row, match, changes=[{'field': 'bank_posted_date', 'new': f'2026-12-{day}'}],
                          confirm=True, overwrite=True)
        outcome = self.apply(item)['results'][0]
        self.assertEqual(outcome['status'], 'applied', outcome)
        return outcome['entry_id']

    def can_revert(self):
        return {item['entry_id']: item['can_revert'] for item in self.hq.get(RECENT_URL).data['data']['entries']}

    def assert_reverts(self, payment, entry_id):
        self.assertTrue(self.can_revert()[entry_id])
        response = self.revert(payment.pk, entry_id)
        self.assertEqual(response.status_code, 200, response.data)

    def assert_blocked(self, payment, entry_id):
        before = self.values(payment)
        self.assertFalse(self.can_revert()[entry_id])
        self.assertEqual(self.revert(payment.pk, entry_id).status_code, 409)
        self.assertEqual(self.values(payment), before)

    def test_stacked_status_and_date_applies_revert_newest_first(self):
        _, payment, first = self.applied()
        second = self.redate(payment, 11)
        self.assert_reverts(payment, second)
        self.assertEqual(self.values(payment), ('paid', '45678', BANK_DAY))
        self.assert_reverts(payment, first)
        self.assertEqual(self.values(payment), ('pending', '45678', None))

    def test_stacked_date_only_applies_revert_newest_first(self):
        _, payment, first = self.applied(status='paid')
        second = self.redate(payment, 11)
        self.assert_reverts(payment, second)
        self.assert_reverts(payment, first)
        self.assertEqual(self.values(payment), ('paid', '45678', None))

    def test_three_stacked_applies_and_a_reapply_revert_newest_first(self):
        _, payment, first = self.applied()
        second = self.redate(payment, 11)
        third = self.redate(payment, 12)
        self.assert_reverts(payment, third)
        fourth = self.redate(payment, 13)
        for entry_id in (fourth, second, first):
            self.assert_reverts(payment, entry_id)
        self.assertEqual(self.values(payment), ('pending', '45678', None))

    def test_stacked_applies_cannot_revert_oldest_first(self):
        _, payment, first = self.applied()
        second = self.redate(payment, 11)
        self.assert_blocked(payment, first)
        self.assert_reverts(payment, second)

    def test_other_changes_between_or_after_stacked_applies_still_block_the_oldest(self):
        def touch_payment(group, payment):
            Payment.objects.get(pk=payment.pk).save(update_fields=['updated_at'])

        def manual_save(group, payment):
            payment.refresh_from_db()
            response = self.hq.patch(f'/api/admin/snowland/orders/{group.pk}/', {
                'action': 'save', 'payment_status': 'paid',
                'bank_posted_date': payment.bank_posted_date.isoformat() if payment.bank_posted_date else '2026-12-10',
            }, format='json')
            self.assertEqual(response.status_code, 200, response.data)

        def edit_order(group, payment):
            record_order_revision(group, user=User.objects.get(username='bank-hq'), change_type='modify',
                                  reason='手動改單')

        def notify(group, payment):
            template = NotificationTemplate.objects.create(
                client=self.tenant, event='payment_confirmed', channel='email', name=f'付款確認{group.pk}',
            )
            NotificationDelivery.objects.create(
                group=group, template=template, recipient='demo@example.test', scheduled_at=timezone.now(),
            )

        def loyalty(group, payment):
            user = User.objects.create_user(f'loyalty-{group.pk}')
            account = MemberLoyaltyAccount.objects.create(user=user, client=self.tenant)
            OrderLoyalty.objects.create(group=group, account=account, policy_revision=1, rules={})

        def settlement(group, payment):
            payment.refresh_from_db()
            Payment.objects.filter(pk=payment.pk).update(DataJSON={**payment.DataJSON, 'settlement': {'amount': 1}})

        # Status applies guard all of these; date-only applies only ever guarded payment and order writes.
        everything = (touch_payment, manual_save, edit_order, notify, loyalty, settlement)
        for status, changes in (('pending', everything), ('paid', (touch_payment, manual_save, edit_order))):
            for change in changes:
                for moment in ('between_applies', 'after_second_apply', 'after_second_revert'):
                    with self.subTest(status=status, change=change.__name__, moment=moment):
                        savepoint = transaction.savepoint()
                        group, payment, first = self.applied(status=status)
                        if moment == 'between_applies':
                            change(group, payment)
                        second = self.redate(payment, 11)
                        if moment == 'after_second_apply':
                            change(group, payment)
                        if self.can_revert()[second]:
                            self.assert_reverts(payment, second)
                        if moment == 'after_second_revert':
                            change(group, payment)
                        self.assert_blocked(payment, first)
                        transaction.savepoint_rollback(savepoint)

    # ------------------------------------------------------------ recent list

    def test_recent_lists_this_tenant_entries_with_revert_state(self):
        _, payment, entry_id = self.applied()
        _, foreign = self.order(5000, tenant=self.other_tenant)
        Payment.objects.filter(pk=foreign.pk).update(DataJSON={'bank_reconcile': [{
            'id': 'x', 'before': {}, 'after': {}, 'applied_at': '2026-12-10T00:00:00'}]})
        response = self.hq.get(RECENT_URL)
        self.assertEqual(response.status_code, 200)
        entries = response.data['data']['entries']
        self.assertEqual([(item['entry_id'], item['payment_id'], item['can_revert']) for item in entries],
                         [(entry_id, payment.pk, True)])
        self.assertEqual((entries[0]['applied_by'], entries[0]['before']['status'], entries[0]['after']['status']),
                         ('bank-hq', 'pending', 'paid'))
        Payment.objects.filter(pk=payment.pk).update(bank_account='99999')
        entry = self.hq.get(RECENT_URL).data['data']['entries'][0]
        self.assertEqual((entry['can_revert'], entry['blocked_reason']), (False, '套用後已被修改'))

    # ------------------------------------------------------------ permissions

    def test_permissions_match_the_preview(self):
        _, payment, entry_id = self.applied()
        cases = {
            'no_payments': self.actor('no-pay', role='hq_admin', permissions=['order_view', 'order_edit']),
            'campus_manager': self.actor('campus-mgr', role='campus_manager',
                                         permissions=['order_view', 'order_payments']),
            'campus_scoped_hq': self.actor('scoped-hq', role='hq_admin', all_campuses=False),
            'other_tenant': self.actor('other-hq2', role='hq_admin', tenant=self.other_tenant),
        }
        for name, api in cases.items():
            with self.subTest(name=name):
                self.assertEqual(api.post(APPLY_URL, {'rows': [{'payment_id': payment.pk}]}, format='json').status_code, 403)
                self.assertEqual(self.revert(payment.pk, entry_id, api=api).status_code, 403)
                self.assertEqual(api.get(RECENT_URL).status_code, 403)
        self.assertEqual(self.values(payment)[0], 'paid')

    def test_writes_require_csrf_for_session_logins(self):
        user = User.objects.get(username='bank-hq')
        api = APIClient(enforce_csrf_checks=True)
        api.force_login(user)
        self.assertEqual(api.post(APPLY_URL, {'rows': [{'payment_id': 1}]}, format='json').status_code, 403)
        self.assertEqual(api.post(REVERT_URL, {'payment_id': 1, 'entry_id': 'x'}, format='json').status_code, 403)
        self.assertEqual(api.get(RECENT_URL).status_code, 200)
        self.assertEqual(self.hq.get(APPLY_URL).status_code, 405)
        self.assertEqual(self.hq.get(REVERT_URL).status_code, 405)


@skipUnless(connection.vendor == 'mysql', 'Requires MySQL row locks')
class BankReconcileConcurrencyTests(TransactionTestCase):
    setUp = base.BankReconcileApiTests.setUp
    actor = base.BankReconcileApiTests.actor
    order = base.BankReconcileApiTests.order
    post = base.BankReconcileApiTests.post
    preview = base.BankReconcileApiTests.preview
    row = staticmethod(base.BankReconcileApiTests.row)

    def test_concurrent_requests_cannot_apply_one_deposit_to_two_orders(self):
        _, first = self.order(12000, tail='45678')
        _, second = self.order(12000, tail='45678')
        row, = self.preview([self.row()])['rows']
        self.assertEqual(len(row['matches']), 2)
        barrier = Barrier(2, timeout=10)
        user_id = User.objects.get(username='bank-hq').pk

        def apply_match(match):
            try:
                api = APIClient()
                api.force_authenticate(User.objects.get(pk=user_id))
                barrier.wait()
                response = api.post(APPLY_URL, {'rows': [apply_item(row, match, confirm=True)]}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                return response.data['data']['results'][0]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            tasks = [workers.submit(apply_match, match) for match in row['matches']]
            outcomes = [task.result(timeout=20) for task in tasks]
        self.assertCountEqual([item.get('code', item['status']) for item in outcomes],
                              ['applied', 'bank_row_already_applied'])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertCountEqual([first.status, second.status], ['paid', 'pending'])
        self.assertEqual(OrderRevision.objects.count(), 1)
