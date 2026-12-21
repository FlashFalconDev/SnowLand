import uuid
from unittest.mock import patch
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from API import tests_order_amendment_confirm as fixtures
from booking.models import NotificationDelivery, OrderAmendment, OrderAmendmentEvent
from Client.models import ClientEmailPolicy


class AmendmentBalanceTests(TestCase):
    def setUp(self):
        fixtures.OrderAmendmentConfirmTests.setUp(self)
        body=fixtures.OrderAmendmentConfirmTests.body(self)
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.row=OrderAmendment.objects.get()
        self.member_api=APIClient();self.member_api.force_authenticate(self.manager)
        self.member_url=f'/booking/snowland/api/member-amendments/{self.group.pk}/'
        self.staff_url=self.url.replace('amendment-quote/','amendment-balances/')

    def payload(self,action,**values):
        self.row.refresh_from_db()
        return {'amendment_id':self.row.pk,'request_key':str(uuid.uuid4()),'expected_updated_at':self.row.updated_at.isoformat(),'action':action,**values}

    def report(self):
        response=self.member_api.post(self.member_url,self.payload('report_topup',reference='12345'),format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))

    def test_member_read_is_own_order_only_and_no_staff_audit_data(self):
        response=self.member_api.get(self.member_url)
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        row=response.data['items'][0];self.assertEqual(row['bank_snapshot']['account_number'],'QA-12345')
        self.assertNotIn('events',row)
        self.assertEqual(APIClient().get(self.member_url).status_code,401)
        other=APIClient();other.force_authenticate(self.superuser)
        self.assertEqual(other.get(self.member_url).status_code,404)
        self.assertEqual(self.member_api.get(self.member_url.replace('/snowland/','/other/')).status_code,404)

    def test_reporting_is_idempotent_never_marks_original_payment_or_balance_paid(self):
        body=self.payload('report_topup',reference='12345')
        first=self.member_api.post(self.member_url,body,format='json')
        again=self.member_api.post(self.member_url,body,format='json')
        self.assertEqual(first.status_code,200,getattr(first,'data',None));self.assertEqual(again.status_code,200)
        self.assertTrue(again.data['duplicate']);self.assertEqual(OrderAmendmentEvent.objects.count(),1)
        self.row.refresh_from_db();self.payment.refresh_from_db()
        self.assertEqual(self.row.status,'topup_reported');self.assertEqual(self.row.topup_reference,'12345')
        self.assertEqual(self.payment.status,'paid');self.assertIsNone(self.row.settled_at)
        self.assertEqual(self.member_api.post(self.member_url,{**body,'reference':'99999'},format='json').status_code,409)

    def test_staff_confirmation_needs_ack_and_audit_and_can_retry_same_request(self):
        self.report()
        body=self.payload('confirm_topup',confirmed=False,note='QA核對銀行紀錄')
        self.assertEqual(self.api.post(self.staff_url,body,format='json').status_code,400)
        body=self.payload('confirm_topup',confirmed=True,note='QA核對銀行紀錄')
        self.assertEqual(self.api.post(self.staff_url,body,format='json').status_code,200)
        self.assertEqual(self.api.post(self.staff_url,body,format='json').status_code,200)
        self.row.refresh_from_db();self.assertEqual(self.row.status,'settled')
        self.assertEqual(self.row.settled_by_id,self.superuser.pk);self.assertIsNotNone(self.row.settled_at)
        self.assertEqual(OrderAmendmentEvent.objects.count(),2)
        detail=self.api.get(self.staff_url);self.assertEqual(len(detail.data['data']['items'][0]['events']),2)
        order=self.api.get(self.url.split('amendment-quote/')[0]);self.assertIsNone(order.data['data']['amendment_balance'])
        self.assertEqual(self.group.payments.count(),1)

    def test_stale_version_and_wrong_role_or_scope_do_not_mutate(self):
        self.assertEqual(self.member_api.post(self.member_url,self.payload('confirm_topup',confirmed=True,note='QA不可自行核對'),format='json').status_code,403)
        body=self.payload('report_topup',reference='12345')
        self.row.reason='QA另筆修改';self.row.updated_at=self.row.updated_at.replace(year=2025);self.row.save()
        self.assertEqual(self.member_api.post(self.member_url,body,format='json').status_code,409)
        self.assertEqual(self.api.post(self.staff_url,self.payload('confirm_topup',confirmed=True,note='QA'),format='json',HTTP_X_CAMPUS_ID=str(self.campus_b.pk)).status_code,404)
        self.assertEqual(self.member_api.get(self.staff_url).status_code,403)
        self.assertEqual(OrderAmendmentEvent.objects.count(),0)

    def test_refund_account_then_manual_external_refund_ack_preserves_original_payment(self):
        self.report()
        self.assertEqual(self.api.post(self.staff_url,self.payload('confirm_topup',confirmed=True,note='QA補款已核對'),format='json').status_code,200)
        body=fixtures.OrderAmendmentConfirmTests.body(self,number_of_people=1,equipment=None,retained_member_ids=[self.member.pk])
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.row=OrderAmendment.objects.order_by('-pk').first()
        self.assertEqual((self.row.balance_amount,self.row.status),(-2000,'refund_account_due'))
        invalid=self.payload('refund_account',bank={'bank_name':'QA銀行','account_number':'','account_holder':'QA會員'})
        self.assertEqual(self.member_api.post(self.member_url,invalid,format='json').status_code,400)
        bank={'bank_name':'QA銀行','account_number':'QA-REFUND','account_holder':'QA會員'}
        self.assertEqual(self.member_api.post(self.member_url,self.payload('refund_account',bank=bank),format='json').status_code,200)
        self.row.refresh_from_db();self.assertEqual(self.row.status,'refund_due');self.assertEqual(self.row.refund_bank,bank)
        self.assertEqual(self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=True,note='QA系統外退款核對'),format='json').status_code,200)
        self.row.refresh_from_db();self.payment.refresh_from_db()
        self.assertEqual(self.row.status,'settled');self.assertEqual(self.payment.status,'paid')
        self.assertEqual(self.member_api.post(self.member_url,self.payload('refund_account',bank=bank),format='json').status_code,409)

    def _to_refund_account_due(self):
        self.report()
        self.assertEqual(self.api.post(self.staff_url,self.payload('confirm_topup',confirmed=True,note='QA補款已核對'),format='json').status_code,200)
        body=fixtures.OrderAmendmentConfirmTests.body(self,number_of_people=1,equipment=None,retained_member_ids=[self.member.pk])
        self.assertEqual(self.api.post(self.url_confirm,body,format='json').status_code,201)
        self.row=OrderAmendment.objects.order_by('-pk').first()
        self.assertEqual((self.row.balance_amount,self.row.status),(-2000,'refund_account_due'))

    def test_staff_can_settle_refund_account_due_without_member_bank(self):
        self._to_refund_account_due()
        self.assertEqual(self.member_api.post(self.member_url,self.payload('confirm_refund',confirmed=True,note='QA會員不可'),format='json').status_code,403)
        self.assertEqual(self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=False,note='QA'),format='json').status_code,400)
        self.assertEqual(self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=True),format='json').status_code,400)
        response=self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=True,note='QA客人未填帳戶，已系統外退款'),format='json')
        self.assertEqual(response.status_code,200,getattr(response,'data',None))
        self.row.refresh_from_db();self.payment.refresh_from_db()
        self.assertEqual(self.row.status,'settled');self.assertEqual(self.row.settled_by_id,self.superuser.pk);self.assertEqual(self.payment.status,'paid')
        event=self.row.events.latest('pk')
        self.assertEqual((event.action,event.previous_status,event.status),('confirm_refund','refund_account_due','settled'))
        self.assertEqual(event.payload['note'],'QA客人未填帳戶，已系統外退款')

    def test_refund_account_due_settlement_is_idempotent_and_rejects_second_click(self):
        self._to_refund_account_due()
        body=self.payload('confirm_refund',confirmed=True,note='QA系統外退款')
        first=self.api.post(self.staff_url,body,format='json')
        again=self.api.post(self.staff_url,body,format='json')
        self.assertEqual(first.status_code,200,getattr(first,'data',None));self.assertEqual(again.status_code,200,getattr(again,'data',None))
        self.assertTrue(again.data['duplicate'])
        self.assertEqual(self.row.events.filter(action='confirm_refund').count(),1)
        other=self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=True,note='QA第二次點擊'),format='json')
        self.assertEqual(other.status_code,409)
        self.assertEqual(self.row.events.filter(action='confirm_refund').count(),1)

    def refund_mail_fixture(self):
        self.tenant.name = '雪域創遊'
        self.tenant.save(update_fields=['name'])
        self.manager.email = 'qa-refund@example.test'
        self.manager.save(update_fields=['email'])
        self._to_refund_account_due()
        mail.outbox.clear()
        ClientEmailPolicy.objects.create(client=self.tenant, copy_emails=['qa-copy@example.test'])

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', DEFAULT_FROM_EMAIL='qa-sender@example.test')
    def test_explicit_no_mail_preserves_refund_and_inbox_and_blocks_flip(self):
        self.refund_mail_fixture()
        body = self.payload('confirm_refund', confirmed=True, note='QA退款確認', send_customer_email=False)
        first = self.api.post(self.staff_url, body, format='json')
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['data']['notification'], {'in_app':'sent','email':'skipped','local_test':True})
        self.assertIn('未寄送', first.data['msg'])
        self.row.refresh_from_db(); self.payment.refresh_from_db()
        self.assertEqual((self.row.status, self.payment.status), ('settled', 'paid'))
        event = self.row.events.get(action='confirm_refund')
        self.assertIs(event.payload['send_customer_email'], False)
        receipts = NotificationDelivery.objects.filter(payload__amendment_event_id=event.pk)
        self.assertEqual(list(receipts.values_list('template__channel','status')), [('in_app','sent')])
        again = self.api.post(self.staff_url, body, format='json')
        self.assertEqual(again.status_code, 200, again.data)
        self.assertTrue(again.data['duplicate'])
        self.assertEqual(self.api.post(self.staff_url, {**body,'send_customer_email':True}, format='json').status_code,409)
        self.assertEqual(self.api.get(self.staff_url).data['data']['items'][0]['notification']['email'],'skipped')
        self.assertEqual(self.row.events.filter(action='confirm_refund').count(),1)
        self.assertEqual(len(mail.outbox),0)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', DEFAULT_FROM_EMAIL='qa-sender@example.test')
    def test_explicit_send_and_omitted_flag_replay_use_one_receipt_with_bcc(self):
        self.refund_mail_fixture()
        legacy = self.payload('confirm_refund', confirmed=True, note='QA退款確認')
        body = {**legacy,'send_customer_email':True}
        first = self.api.post(self.staff_url, body, format='json')
        self.assertEqual(first.status_code,200,first.data)
        self.assertEqual(first.data['data']['notification']['email'],'sent')
        self.assertEqual(first.data['data']['notification']['in_app'],'sent')
        message, = mail.outbox
        self.assertEqual(message.to,['qa-refund@example.test'])
        self.assertEqual(message.bcc,['qa-copy@example.test'])
        self.assertEqual(message.message()['From'],'qa-sender@example.test')
        self.assertIsNone(message.message()['Reply-To'])
        self.assertTrue(message.body.endswith('\nSnowLand ski school\n此郵件為系統自動發送，請勿直接回覆。\n'))
        for repeated in (body, legacy):
            response = self.api.post(self.staff_url,repeated,format='json')
            self.assertEqual(response.status_code,200,response.data)
            self.assertTrue(response.data['duplicate'])
        self.assertEqual(self.api.post(self.staff_url,{**body,'send_customer_email':False},format='json').status_code,409)
        self.assertEqual(len(mail.outbox),1)
        self.assertEqual(self.row.events.filter(action='confirm_refund').count(),1)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_legacy_omission_still_sends_and_mail_failure_does_not_undo_refund(self):
        self.refund_mail_fixture()
        body = self.payload('confirm_refund', confirmed=True, note='QA退款確認')
        with patch('booking.scheduler.send_gmail', side_effect=RuntimeError('QA synthetic failure')) as send:
            first = self.api.post(self.staff_url,body,format='json')
            self.assertEqual(first.status_code,200,first.data)
            self.assertEqual(first.data['data']['notification']['email'],'failed')
            self.assertIn('勿重複退款',first.data['msg'])
            self.assertEqual(first.data['data']['notification']['in_app'],'sent')
            again = self.api.post(self.staff_url,body,format='json')
            self.assertEqual(again.status_code,200,again.data)
            self.assertTrue(again.data['duplicate'])
            send.assert_called_once()
        self.row.refresh_from_db(); self.payment.refresh_from_db()
        self.assertEqual((self.row.status,self.payment.status),('settled','paid'))
        self.assertEqual(self.row.events.filter(action='confirm_refund').count(),1)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_legacy_omission_sends_with_valid_recipient(self):
        self.refund_mail_fixture()
        body = self.payload('confirm_refund',confirmed=True,note='QA舊端')
        result = self.api.post(self.staff_url,body,format='json')
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual(result.data['data']['notification']['email'],'sent')
        self.assertEqual(len(mail.outbox),1)
        self.assertNotIn('send_customer_email',self.row.events.get(action='confirm_refund').payload)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_mail_flag_only_allowed_for_refund_and_unauthorized_cannot_notify(self):
        self.refund_mail_fixture()
        count = NotificationDelivery.objects.count()
        body = self.payload('confirm_refund',confirmed=True,note='QA未授權',send_customer_email=True)
        self.assertEqual(self.member_api.post(self.member_url,body,format='json').status_code,403)
        self.assertEqual(APIClient().post(self.staff_url,body,format='json').status_code,403)
        for action in ('confirm_topup','reject_topup','refund_account','report_topup','waive_topup'):
            result = self.api.post(self.staff_url,{**body,'action':action},format='json')
            self.assertEqual(result.status_code,400,result.data)
        self.assertEqual(self.api.post(self.staff_url,{**body,'send_customer_email':'bad'},format='json').status_code,400)
        self.assertEqual(NotificationDelivery.objects.count(),count)
        self.assertFalse(self.row.events.filter(action='confirm_refund').exists())
        self.assertEqual(len(mail.outbox),0)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_send_with_missing_recipient_preserves_inbox(self):
        self.refund_mail_fixture()
        self.manager.email = ''; self.manager.save(update_fields=['email'])
        body = self.payload('confirm_refund',confirmed=True,note='QA退款確認',send_customer_email=True)
        result = self.api.post(self.staff_url,body,format='json')
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual(result.data['data']['notification']['email'],'not_configured')
        self.assertEqual(result.data['data']['notification']['in_app'],'sent')
        self.assertEqual(len(mail.outbox),0)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_send_respects_disabled_bcc_policy(self):
        self.refund_mail_fixture()
        ClientEmailPolicy.objects.filter(client=self.tenant).update(copy_events={'amendment_notice':False})
        body = self.payload('confirm_refund',confirmed=True,note='QA退款確認',send_customer_email=True)
        result = self.api.post(self.staff_url,body,format='json')
        self.assertEqual(result.status_code,200,result.data)
        message, = mail.outbox
        self.assertEqual(message.bcc,[])

    def test_partial_cancel_refund_account_due_requires_order_refunds_permission(self):
        self._to_refund_account_due()
        revision=self.row.revision;revision.snapshot={**revision.snapshot,'adjustment_details':{'kind':'partial_cancel'}};revision.save()
        with patch('booking.amendment_balances.user_has_admin_permission',return_value=False):
            response=self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=True,note='QA缺退款權限'),format='json')
        self.assertEqual(response.status_code,403)
        self.row.refresh_from_db();self.assertEqual(self.row.status,'refund_account_due')

    def test_refund_account_due_settlement_still_checks_refund_cap(self):
        self._to_refund_account_due()
        revision=self.row.revision;revision.snapshot={**revision.snapshot,'adjustment_details':{'kind':OrderAmendment.NEGOTIATED_RESORT_DIFFERENCE}};revision.save()
        response=self.api.post(self.staff_url,self.payload('confirm_refund',confirmed=True,note='QA超過上限'),format='json')
        self.assertEqual(response.status_code,409)
        self.row.refresh_from_db();self.assertEqual(self.row.status,'refund_account_due')

    def test_csrf_and_invalid_reference_or_unknown_fields_are_rejected(self):
        csrf=APIClient(enforce_csrf_checks=True);csrf.force_login(self.manager)
        self.assertEqual(csrf.post(self.member_url,self.payload('report_topup',reference='12345'),format='json').status_code,403)
        csrf.force_login(self.superuser)
        self.assertEqual(csrf.post(self.staff_url,self.payload('confirm_topup',confirmed=True,note='QA'),format='json').status_code,403)
        for extra in ({'reference':'1234'},{'reference':'abcde'},{'reference':'12345','balance_amount':0}):
            self.assertEqual(self.member_api.post(self.member_url,self.payload('report_topup',**extra),format='json').status_code,400)
        self.assertEqual(OrderAmendmentEvent.objects.count(),0)

    def test_rejected_report_keeps_audit_and_member_can_report_again(self):
        self.report()
        self.assertEqual(self.api.post(self.staff_url,self.payload('reject_topup',note='QA未查得末五碼，請重新核對'),format='json').status_code,200)
        self.row.refresh_from_db();self.assertEqual(self.row.status,'topup_due')
        read=self.member_api.get(self.member_url)
        self.assertIn('未查得',read.data['items'][0]['review_message'])
        self.report();self.assertEqual(OrderAmendmentEvent.objects.count(),3)

    def test_orders_only_assistant_can_reconcile_own_campus_without_insurance_permissions(self):
        self.report()
        self.profile.role='assistant';self.profile.admin_permissions=['orders'];self.profile.save()
        self.manager.refresh_from_db()
        staff=APIClient();staff.force_authenticate(self.manager)
        self.assertEqual(staff.get(self.staff_url).status_code,200)
        self.assertEqual(staff.post(self.staff_url,self.payload('confirm_topup',confirmed=True,note='QA校區訂單核對'),format='json').status_code,200)
        self.row.refresh_from_db();self.assertEqual(self.row.settled_by_id,self.manager.pk)

    def test_original_payment_change_or_cancellation_blocks_new_balance_operations(self):
        from booking.models import CancellationRequest
        for status in ['refunded','unpaid','pending','expired']:
            self.payment.status=status;self.payment.save()
            self.assertEqual(self.member_api.post(self.member_url,self.payload('report_topup',reference='12345'),format='json').status_code,409)
        self.payment.status='paid';self.payment.save()
        CancellationRequest.objects.create(group=self.group,reason='schedule')
        self.assertEqual(self.member_api.post(self.member_url,self.payload('report_topup',reference='12345'),format='json').status_code,409)
        self.assertEqual(OrderAmendmentEvent.objects.count(),0)
