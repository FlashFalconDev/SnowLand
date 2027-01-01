import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import Client as TestClient
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from Client.models import Client
from booking.Newebpay import sha256_hash
from booking.models import NewebpayMerchant, Payment, Reservation, ReservationGroup


def notification_data(order, amount=1000, trade_no='QA-ONLY', signature=None, gateway_status='SUCCESS'):
    result = {'MerchantOrderNo': str(order), 'Amt': amount, 'MerchantID': 'A-merchant'}
    if trade_no is not None:
        result['TradeNo'] = trade_no
    plain = json.dumps({'Status': gateway_status, 'Result': result}).encode()
    info = AES.new(b'K' * 32, AES.MODE_CBC, iv=b'I' * 16).encrypt(pad(plain, 32)).hex()
    return {'MerchantID': 'A-merchant', 'TradeInfo': info, 'TradeSha': signature or sha256_hash(info, 'K' * 32, 'I' * 16)}


class TenantGatewayTests(TestCase):
    def setUp(self):
        self.a=Client.objects.create(name='A',internal_code='school-a',payment_env_prefix='SCHOOL_A')
        self.b=Client.objects.create(name='B',internal_code='school-b',payment_env_prefix='SCHOOL_B')
        self.user=User.objects.create_user('owner')
        self.group=ReservationGroup.objects.create(client=self.a,user=self.user)
        self.reservation=Reservation.objects.create(group=self.group,course_fee=1000)
        self.payment=Payment.objects.create(reservation_group=self.group,DataJSON={'original':'keep'})
        self.credentials={'MerchantID':'A-merchant','HashKey':'K'*32,'HashIV':'I'*16}

    def notify(self, school='school-a', amount=1000, order=None, signature=None, trade_no='QA-ONLY', gateway_status='SUCCESS'):
        data = notification_data(order or self.group.pk, amount, trade_no, signature, gateway_status)
        with patch('booking.call_back.gateway_settings', return_value=self.credentials):
            return self.client.post('/call_back/NewebPay/?client_code=' + school + '&user_id=999999', data)

    def test_signed_callback_uses_school_order_owner_and_keeps_original_metadata(self):
        result=self.notify()
        self.assertEqual(result.status_code,200,result.content)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status,'paid')
        self.assertEqual(self.payment.user_id,self.user.pk)
        self.assertEqual(self.payment.DataJSON['original'],'keep')
        self.assertEqual(self.payment.DataJSON['gateway_response']['Result']['Amt'],1000)

    def test_another_school_cannot_claim_order_even_with_valid_signature(self):
        self.assertEqual(self.notify(school='school-b').status_code,404)
        self.payment.refresh_from_db();self.assertEqual(self.payment.status,'unpaid')

    def test_invalid_signature_or_changed_amount_never_marks_paid(self):
        for signature in ['BAD','非合法簽章']:
            self.assertEqual(self.notify(signature=signature).status_code,400)
        self.assertEqual(self.notify(amount=999).status_code,409)
        self.payment.refresh_from_db();self.assertEqual(self.payment.status,'unpaid')

    def test_repeated_callback_never_restores_refunded_payment(self):
        self.assertEqual(self.notify().status_code,200)
        self.payment.refresh_from_db();snapshot=self.payment.DataJSON.copy()
        self.payment.status='refunded';self.payment.save()
        self.assertEqual(self.notify().status_code,200)
        self.payment.refresh_from_db();self.assertEqual(self.payment.status,'refunded')
        self.assertEqual(self.payment.DataJSON,snapshot)

    def test_jpy_or_expired_payment_requires_manual_reconciliation(self):
        self.group.currency_snapshot={'currency':'JPY'};self.group.save()
        self.assertEqual(self.notify().status_code,409)
        self.group.currency_snapshot={};self.group.save()
        self.payment.status='expired';self.payment.save()
        self.assertEqual(self.notify().status_code,409)
        self.payment.refresh_from_db();self.assertEqual(self.payment.status,'expired')

    def test_signed_callback_after_deadline_before_expiry_job_requires_reconciliation(self):
        self.payment.expires_at = timezone.now() - timedelta(seconds=1)
        self.payment.save(update_fields=['expires_at'])
        with self.assertLogs('booking.call_back', level='WARNING') as logs:
            self.assertEqual(self.notify().status_code, 409)
        self.assertIn('requires reconciliation', logs.output[0])
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.payment.DataJSON, {'original': 'keep'})

    def test_success_preserves_the_transfer_report_as_it_was_submitted(self):
        self.payment.status = 'pending'
        self.payment.bank_account = '01234'
        self.payment.user = self.user
        self.payment.DataJSON = {'settlement': {'currency': 'TWD'}, 'contact': {'name': 'Fake'}}
        self.payment.save()

        response = self.notify()

        self.assertEqual(response.status_code, 200, response.content)
        self.payment.refresh_from_db()
        self.assertEqual((self.payment.status, self.payment.payment_method), ('paid', 'newebpay'))
        self.assertEqual(self.payment.newebpay_receipt.prior_transfer_report['status'], 'pending')
        self.assertEqual(self.payment.newebpay_receipt.prior_transfer_report['bank_account'], '01234')
        self.assertEqual(self.payment.DataJSON['contact'], {'name': 'Fake'})

    def test_distinct_success_after_paid_or_refunded_only_records_the_receipt(self):
        original = self.payment.DataJSON.copy()
        for status in ('paid', 'refunded'):
            with self.subTest(status=status):
                self.payment.status = status
                self.payment.save(update_fields=['status'])
                with patch('booking.loyalty.sync_order_loyalty') as settle:
                    self.assertEqual(self.notify(trade_no=f'FAKE-{status}').status_code, 200)
                    settle.assert_not_called()
                self.payment.refresh_from_db()
                self.assertEqual(self.payment.status, status)
                self.assertEqual(self.payment.DataJSON, original)
                receipt = self.group.newebpay_receipts.get(trade_no=f'FAKE-{status}')
                self.assertEqual(receipt.amount_twd, 1000)
                self.assertIsNone(receipt.applied_payment_id)

    def test_replay_and_later_trade_do_not_resettle_after_payment_status_reset(self):
        with patch('booking.loyalty.sync_order_loyalty') as settle:
            self.assertEqual(self.notify().status_code, 200)
            Payment.objects.filter(pk=self.payment.pk).update(status='unpaid', DataJSON={})
            self.assertEqual(self.notify().status_code, 200)
            self.assertEqual(self.notify(trade_no='FAKE-SECOND').status_code, 200)
            settle.assert_called_once()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.group.newebpay_receipts.count(), 2)
        self.assertEqual(self.group.newebpay_receipts.get(applied_payment=self.payment).trade_no, 'QA-ONLY')

    def test_legacy_success_replay_creates_receipt_without_settling_again(self):
        self.payment.DataJSON = {'gateway_response': {'Status': 'SUCCESS', 'Result': {
            'MerchantOrderNo': str(self.group.pk), 'MerchantID': 'A-merchant',
            'TradeNo': 'QA-ONLY', 'Amt': 1000,
        }}}
        self.payment.save()
        with patch('booking.loyalty.sync_order_loyalty') as settle:
            self.assertEqual(self.notify(trade_no='FAKE-NEW').status_code, 200)
            self.assertEqual(self.notify().status_code, 200)
            settle.assert_not_called()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertEqual(self.group.newebpay_receipts.count(), 2)
        self.assertEqual(self.payment.newebpay_receipt.trade_no, 'QA-ONLY')

    def test_conflicting_replay_keeps_the_original_receipt(self):
        self.assertEqual(self.notify().status_code, 200)
        other_group = ReservationGroup.objects.create(client=self.a, user=self.user)
        Reservation.objects.create(group=other_group, course_fee=1000)
        other = Payment.objects.create(reservation_group=other_group)
        self.assertEqual(self.notify(order=other_group.pk).status_code, 409)
        self.assertEqual(self.notify(amount=1200).status_code, 409)
        other.refresh_from_db()
        self.assertEqual(other.status, 'unpaid')
        self.assertEqual(self.group.newebpay_receipts.get().amount_twd, 1000)

    def test_unmatched_amount_is_traceable_without_applying_payment(self):
        self.assertEqual(self.notify(amount=901).status_code, 409)
        self.assertEqual(self.notify(amount=901).status_code, 409)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        receipt = self.group.newebpay_receipts.get()
        self.assertEqual(receipt.amount_twd, 901)
        self.assertIsNone(receipt.applied_payment_id)

    def test_resend_is_acknowledged_after_staff_settles_an_unapplied_receipt(self):
        for reason, amount, initial_status, currency in (
            ('Amount requires reconciliation', 999, 'unpaid', {}),
            ('Payment state requires reconciliation', 1000, 'expired', {}),
            ('Currency requires reconciliation', 1000, 'unpaid', {'currency': 'JPY'}),
        ):
            for status in ('paid', 'refunded'):
                with self.subTest(reason=reason, status=status):
                    self.group.currency_snapshot = currency
                    self.group.save(update_fields=['currency_snapshot'])
                    self.payment.status = initial_status
                    self.payment.save(update_fields=['status'])
                    trade_no = f'FAKE-UNAPPLIED-{self.group.newebpay_receipts.count()}'
                    self.assertEqual(self.notify(amount=amount, trade_no=trade_no).status_code, 409)
                    self.payment.status = status
                    self.payment.save(update_fields=['status'])
                    with patch('booking.loyalty.sync_order_loyalty') as settle:
                        response = self.notify(amount=amount, trade_no=trade_no)
                        self.assertEqual((response.status_code, response.content), (200, b'OK'))
                        settle.assert_not_called()
                    self.payment.refresh_from_db()
                    self.assertEqual((self.payment.status, self.payment.DataJSON), (status, {'original': 'keep'}))
                    receipt = self.group.newebpay_receipts.get(trade_no=trade_no)
                    self.assertIsNone(receipt.applied_payment_id)
                    self.assertEqual(receipt.reconciliation_reason, reason)

    def test_numeric_trade_number_is_settled_and_resends_match_its_text_receipt(self):
        with patch('booking.loyalty.sync_order_loyalty') as settle:
            self.assertEqual(self.notify(trade_no=123456789).status_code, 200)
            self.assertEqual(self.notify(trade_no='123456789').status_code, 200)
            settle.assert_called_once()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'paid')
        receipt = self.group.newebpay_receipts.get()
        self.assertEqual((receipt.trade_no, receipt.applied_payment_id), ('123456789', self.payment.pk))

    def test_invalid_identity_signature_or_failed_notice_creates_no_receipt(self):
        for kwargs in ({'trade_no': ''}, {'trade_no': None}, {'trade_no': True}, {'signature': 'BAD'},
                       {'gateway_status': 'FAIL'}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.notify(**kwargs).status_code, 400)
        self.assertFalse(self.group.newebpay_receipts.exists())

    def test_settlement_failure_rolls_back_receipt_and_payment(self):
        with patch('booking.loyalty.sync_order_loyalty', side_effect=RuntimeError('fake failure')):
            with self.assertRaisesRegex(RuntimeError, 'fake failure'):
                self.notify()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')
        self.assertFalse(self.group.newebpay_receipts.exists())
        self.assertEqual(self.notify().status_code, 200)
        self.assertEqual(self.group.newebpay_receipts.count(), 1)


    def test_review_unapplied_receipts_record_reason_without_changing_ack(self):
        for status, reason in (
            ('paid', 'Order payment already paid'),
            ('refunded', 'Order payment already refunded'),
        ):
            with self.subTest(status=status), patch('booking.loyalty.sync_order_loyalty') as settle:
                Payment.objects.filter(pk=self.payment.pk).update(status=status)
                trade_no = f'FAKE-{status}'
                self.assertEqual(self.notify(trade_no=trade_no).content, b'OK')
                self.assertEqual(self.notify(trade_no=trade_no).content, b'OK')
                receipt = self.group.newebpay_receipts.get(trade_no=trade_no)
                self.assertEqual(receipt.reconciliation_reason, reason)
                self.assertIsNone(receipt.applied_payment_id)
                self.payment.refresh_from_db()
                self.assertEqual(self.payment.status, status)
                settle.assert_not_called()

    def test_review_archived_success_keeps_receipt_and_does_not_settle_when_restored(self):
        self.group.is_deleted = True
        self.group.save(update_fields=['is_deleted'])
        self.assertEqual(self.notify(trade_no='').status_code, 409)
        self.assertFalse(self.group.newebpay_receipts.exists())
        with patch('booking.loyalty.sync_order_loyalty') as settle:
            self.assertEqual(self.notify().status_code, 409)
            self.group.is_deleted = False
            self.group.save(update_fields=['is_deleted'])
            self.assertEqual(self.notify().status_code, 409)
            settle.assert_not_called()

        receipt = self.group.newebpay_receipts.get()
        self.assertEqual(receipt.reconciliation_reason, 'Archived order requires reconciliation')
        self.assertIsNone(receipt.applied_payment_id)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'unpaid')

    def test_review_missing_live_payment_keeps_receipt_without_later_auto_settlement(self):
        Payment.all_objects.filter(pk=self.payment.pk).update(is_deleted=True)
        with patch('booking.loyalty.sync_order_loyalty') as settle:
            self.assertEqual(self.notify().status_code, 404)
            new_payment = Payment.objects.create(reservation_group=self.group)
            self.assertEqual(self.notify().status_code, 404)
            settle.assert_not_called()

        receipt = self.group.newebpay_receipts.get()
        self.assertEqual(receipt.reconciliation_reason, 'Payment not found')
        self.assertIsNone(receipt.applied_payment_id)
        new_payment.refresh_from_db()
        self.assertEqual(new_payment.status, 'unpaid')

    def test_review_identified_legacy_trade_cannot_settle_a_different_order(self):
        for recorded_trade, replay_trade in (('QA-ONLY', 'QA-ONLY'), (1234, '1234'), ('5678', 5678)):
            with self.subTest(recorded_trade=recorded_trade, replay_trade=replay_trade):
                self.payment.DataJSON = {'gateway_response': {'Status': 'SUCCESS', 'Result': {
                    'MerchantOrderNo': str(self.group.pk), 'MerchantID': 'A-merchant',
                    'TradeNo': recorded_trade, 'Amt': 1000,
                }}}
                self.payment.status = 'paid'
                self.payment.save(update_fields=['DataJSON', 'status'])
                other_group = ReservationGroup.objects.create(client=self.a, user=self.user)
                Reservation.objects.create(group=other_group, course_fee=1000)
                other_payment = Payment.objects.create(reservation_group=other_group)

                with patch('booking.loyalty.sync_order_loyalty') as settle:
                    self.assertEqual(self.notify(order=other_group.pk, trade_no=replay_trade).status_code, 409)
                    settle.assert_not_called()
                self.assertFalse(self.group.newebpay_receipts.exists())
                self.assertFalse(other_group.newebpay_receipts.exists())
                other_payment.refresh_from_db()
                self.assertEqual(other_payment.status, 'unpaid')
                self.assertEqual(self.notify(trade_no=replay_trade).status_code, 200)
                receipt = self.group.newebpay_receipts.get()
                self.assertEqual((receipt.trade_no, receipt.applied_payment_id), (str(replay_trade), self.payment.pk))
                receipt.delete()

    def test_review_legacy_trade_in_a_different_environment_is_not_a_conflict(self):
        sandbox_merchant = NewebpayMerchant.objects.create(
            client=self.a, environment='sandbox', encrypted_credentials='fake',
        )
        other_group = ReservationGroup.objects.create(client=self.a, newebpay_merchant=sandbox_merchant)
        Payment.objects.create(reservation_group=other_group, status='paid', DataJSON={
            'gateway_response': {'Status': 'SUCCESS', 'Result': {
                'MerchantOrderNo': str(other_group.pk), 'MerchantID': 'A-merchant',
                'TradeNo': 'QA-ONLY', 'Amt': 1000,
            }},
        })

        self.assertEqual(self.notify().status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, 'paid')

    def test_review_legacy_replay_does_not_rebind_an_already_linked_payment(self):
        self.payment.DataJSON = {'gateway_response': {'Status': 'SUCCESS', 'Result': {
            'MerchantOrderNo': str(self.group.pk), 'MerchantID': 'A-merchant',
            'TradeNo': 'QA-ONLY', 'Amt': 1000,
        }}}
        self.payment.status = 'paid'
        self.payment.save(update_fields=['DataJSON', 'status'])
        previous = self.group.newebpay_receipts.create(
            client=self.a, environment='production', merchant_id='A-merchant',
            trade_no='FAKE-PREVIOUS', merchant_order_no=str(self.group.pk),
            amount_twd=1000, applied_payment=self.payment,
        )

        with patch('booking.loyalty.sync_order_loyalty') as settle:
            self.assertEqual(self.notify().status_code, 200)
            self.assertEqual(self.notify().status_code, 200)
            settle.assert_not_called()
        previous.refresh_from_db()
        self.assertEqual(previous.applied_payment_id, self.payment.pk)
        receipt = self.group.newebpay_receipts.get(trade_no='QA-ONLY')
        self.assertIsNone(receipt.applied_payment_id)
        self.assertEqual(receipt.reconciliation_reason, 'Order already has a recorded payment')

    def test_review_snapshot_preserves_digits_accepted_by_chat_transfer(self):
        self.payment.status = 'pending'
        self.payment.bank_account = '０１２３４'
        self.payment.save(update_fields=['status', 'bank_account'])

        self.assertEqual(self.notify().status_code, 200)
        snapshot = self.group.newebpay_receipts.get().prior_transfer_report
        self.assertEqual(snapshot['bank_account'], '０１２３４')
        self.assertEqual(snapshot['payment_method'], 'TT')

    def test_review_snapshot_preserves_explicit_rejection_when_tail_is_missing(self):
        rejection = timezone.now().isoformat()
        self.payment.DataJSON = {'transfer_report_rejected_at': rejection, 'transfer_report_rejected_by_id': self.user.pk}
        self.payment.save(update_fields=['DataJSON'])

        self.assertEqual(self.notify().status_code, 200)
        snapshot = self.group.newebpay_receipts.get().prior_transfer_report
        self.assertIsNone(snapshot['bank_account'])
        self.assertEqual(snapshot['status'], 'unpaid')
        self.assertEqual(snapshot['rejected_at'], rejection)


class NewebpayReceiptConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_simultaneous_identical_notifications_apply_once(self):
        school = Client.objects.create(name='Fake', internal_code='school-a')
        user = User.objects.create_user('owner')
        group = ReservationGroup.objects.create(client=school, user=user)
        Reservation.objects.create(group=group, course_fee=1000)
        payment = Payment.objects.create(reservation_group=group, status='pending', bank_account='01234')
        ready = Barrier(2)
        credentials = {'MerchantID': 'A-merchant', 'HashKey': 'K' * 32, 'HashIV': 'I' * 16}
        data = notification_data(group.pk)

        def notify():
            try:
                ready.wait(timeout=10)
                return TestClient().post('/call_back/NewebPay/?client_code=school-a', data).status_code
            finally:
                connections.close_all()

        with (
            patch('booking.call_back.gateway_settings', return_value=credentials),
            patch('booking.loyalty.sync_order_loyalty') as settle,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            calls = [pool.submit(notify) for _ in range(2)]
            self.assertEqual([call.result(timeout=20) for call in calls], [200, 200])
            settle.assert_called_once()

        payment.refresh_from_db()
        self.assertEqual(group.newebpay_receipts.count(), 1)
        self.assertEqual(payment.status, 'paid')
        self.assertEqual(payment.newebpay_receipt.prior_transfer_report['bank_account'], '01234')
        if connection.vendor == 'mysql':
            print(f'[release MySQL] {self.id()} assertions passed')
