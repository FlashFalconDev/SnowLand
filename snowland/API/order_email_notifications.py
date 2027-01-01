"""Order-scoped manual mail with an audit receipt and safe, explicitly related inbox copies."""
import hashlib
import json
import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import serializers

from Client.email_policy import bcc_for
from Client.email_signature import customer_email_signature
from Client.email_settings import EmailSettingsError
from Client.models import Client
from Client.outbound_email import record_email_failure, uses_local_email_backend
from booking.models import MemberDetail, NotificationDelivery, NotificationTemplate, ReservationGroup
from booking.notification_recipients import channel_recipient
from .manual_notifications import NotificationConflict


class OrderEmailInput(serializers.Serializer):
    recipient_email = serializers.EmailField(max_length=200, error_messages={'invalid': '請填寫正確的 Email 地址'})
    subject = serializers.CharField(max_length=200, error_messages={'blank': '請填寫郵件主旨'})
    message = serializers.CharField(max_length=10000, error_messages={'blank': '請填寫郵件內容'})
    request_key = serializers.UUIDField(required=False)


def mail_mode():
    return {'local_test': uses_local_email_backend()}


def sync_accounts(group, recipient):
    recipient = channel_recipient('email', recipient)
    owner = group.user
    payment = group.payments.live().order_by('-created_at', '-pk').first()
    info = payment.DataJSON if payment and isinstance(payment.DataJSON, dict) else {}
    contact = info.get('contact') if isinstance(info.get('contact'), dict) else {}
    booking_contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
    owner_addresses = {channel_recipient('email', value) for value in [getattr(owner, 'email', ''),
                       contact.get('email'), booking_contact.get('email')]}
    # This is an order-contact mail, not an invitation to claim another account with the same address.
    if owner and owner.is_active and recipient in owner_addresses:
        return [owner.pk]
    users = {}
    for member in MemberDetail.objects.live().filter(reservation__group=group).exclude(reservation__status='deleted').select_related('user', 'guardian'):
        for user in [member.user, member.guardian]:
            if user and user.is_active and channel_recipient('email', user.email) == recipient:
                users[user.pk] = user
    # Ambiguous shared mailboxes must use the explicit member selector instead of exposing private mail.
    return list(users) if len(users) == 1 else []


def _email_body(message, signature):
    return f'{message}\n\n──────────────────────────\n{signature}\n此郵件為系統自動發送，請勿直接回覆。\n'


@transaction.atomic
def prepare_email(request, group, data):
    Client.objects.select_for_update().get(pk=request.tenant.pk)
    group.refresh_from_db(fields=['is_test'])
    if group.is_test:
        raise NotificationConflict('測試訂單不能寄送正式通知')
    key = data.get('request_key') or uuid.uuid4()  # Older clients remain compatible; the current UI always supplies a key.
    recipient = channel_recipient('email', data['recipient_email'])
    fingerprint = hashlib.sha256(json.dumps({'actor': request.user.pk, 'group': group.pk,
        'recipient': recipient, 'subject': data['subject'], 'message': data['message']}, sort_keys=True).encode()).hexdigest()
    template = NotificationTemplate.objects.filter(manual_key=key).first()
    if template:
        delivery = template.deliveries.filter(group=group, recipient=recipient).first()
        if template.client_id != request.tenant.pk or not delivery or delivery.payload.get('email_fingerprint') != fingerprint:
            raise NotificationConflict('此寄信識別碼已使用，請重新開啟寄信視窗')
        return delivery.pk
    signature = customer_email_signature(request.tenant)
    body = _email_body(data['message'], signature)
    try:
        with transaction.atomic():
            template = NotificationTemplate.objects.create(client=request.tenant, campus=group.campus,
                manual_key=key, name=data['subject'][:100], event='manual', channel='email',
                subject=data['subject'], body=body, is_active=False)
    except IntegrityError:
        raise NotificationConflict('此寄信識別碼已使用，請重新開啟寄信視窗')
    payload = {'email_fingerprint': fingerprint, 'created_by': request.user.pk,
               'intended_account_ids': sync_accounts(group, recipient), 'local_test': mail_mode()['local_test']}
    if signature != request.tenant.name and payload['intended_account_ids']:
        # The email signature does not change the separately rendered member inbox.
        payload['in_app_mirror_body'] = _email_body(data['message'], request.tenant.name)
    return NotificationDelivery.objects.create(template=template, group=group, recipient=recipient,
        scheduled_at=timezone.now(), status='sending', payload=payload).pk


def result_for(delivery, *, duplicate=False):
    if delivery.status == 'sent':
        count = NotificationDelivery.objects.filter(payload__in_app_mirror_of=delivery.pk).count()
        message = f'Email 已寄出，已同步 {count} 位會員的站內通知' if count else 'Email 已寄出；收件信箱無法唯一對應本訂單會員，未建立站內副本'
        if delivery.payload.get('local_test'):
            message = f'已完成本機郵件測試（未對外寄送），同步 {count} 位會員的站內通知'
        return 200, {'code': 200, 'msg': message, 'data': {'delivery_id': delivery.pk, 'synced_count': count, 'duplicate': duplicate}}
    if delivery.status == 'failed':
        return 502, {'code': 502, 'msg': '郵件服務未確認送出。請先核對發送紀錄，避免重複寄信；需要重寄時請重新開啟寄信視窗。'}
    if delivery.status == 'cancelled':
        return 409, {'code':409,'msg':'通知已停止寄送，請以最新訂單狀態為準。'}
    return 202, {'code': 202, 'msg': '仍在發送或結果待確認；請稍後查詢，不會重複寄送。'}


def deliver_order_email(delivery_id):
    with transaction.atomic():
        deferred_group_id = NotificationDelivery.objects.filter(
            pk=delivery_id, payload__substitution_notice__has_key='waiting_for_acceptance',
        ).values_list('group_id', flat=True).first()
        if deferred_group_id is not None:
            # Keep the same order-before-delivery lock order as amendments and cancellations.
            ReservationGroup.objects.select_for_update().filter(pk=deferred_group_id).values_list('pk', flat=True).first()
        delivery = NotificationDelivery.objects.select_for_update().select_related('template','group__user').filter(pk=delivery_id).first()
        if delivery is None:
            return 409, {'code': 409, 'msg': '通知已停止寄送，請以最新訂單狀態為準。'}
        if delivery.status != 'sending' or delivery.payload.get('email_claimed'):
            return result_for(delivery, duplicate=True)
        if delivery.group.is_test:
            delivery.status = 'cancelled'
            delivery.save(update_fields=['status'])
            return result_for(delivery)
        if delivery.payload.get('amendment_notice'):
            from booking.amendment_notifications import amendment_delivery_is_current
            if not amendment_delivery_is_current(delivery):
                delivery.status='cancelled';delivery.error_message='訂購人或差額狀態已更新，不寄送過期通知'
                delivery.save(update_fields=['status','error_message'])
                return result_for(delivery)
        if notice := delivery.payload.get('substitution_notice'):
            from .split_coach_substitution import substitution_delivery_coach, substitution_notice_message
            coach = substitution_delivery_coach(delivery)
            if not coach:
                delivery.status = 'cancelled'
                delivery.error_message = '代班安排或聯絡地址已更新，未寄送過期通知'
                delivery.save(update_fields=['status', 'error_message'])
                return result_for(delivery)
            if notice.get('waiting_for_acceptance'):
                return result_for(delivery)
            if notice.get('waiting_for_acceptance') is False:
                # Claim the message using the current itinerary, including notices queued before this release.
                client = delivery.group.client
                message = substitution_notice_message(delivery.group, coach, notice['reservation_ids'], notice['role'])
                signature = customer_email_signature(client)
                delivery.template.body = _email_body(message, signature)
                delivery.template.save(update_fields=['body'])
                if signature != client.name and delivery.payload.get('intended_account_ids'):
                    delivery.payload['in_app_mirror_body'] = _email_body(message, client.name)
                else:
                    delivery.payload.pop('in_app_mirror_body', None)
        delivery.payload = {**delivery.payload, 'email_claimed': True}
        delivery.save(update_fields=['payload'])
    # No database locks are held across SMTP. A crashed process remains "result unconfirmed", never auto-resends.
    try:
        from booking.scheduler import send_gmail
        # 只有改單／補款／退款回執套用副本；手動寄信與客人自寄付款連結沒有此 payload，不加副本。
        bcc = (bcc_for(delivery.group.client_id, 'amendment_notice', delivery.recipient)
               if delivery.payload.get('amendment_notice') else [])
        if send_gmail(delivery.template.subject, delivery.template.body, delivery.recipient,
                      client_id=delivery.group.client_id, bcc=bcc) != 'ok':
            raise EmailSettingsError('smtp_not_accepted')
    except Exception as exc:
        record_email_failure(delivery.group.client_id, delivery.template.event, exc)
        with transaction.atomic():
            delivery = NotificationDelivery.objects.select_for_update().get(pk=delivery_id)
            delivery.status = 'failed'
            delivery.error_message = '郵件服務未確認送出，請核對紀錄後再決定是否重寄'
            delivery.save(update_fields=['status', 'error_message'])
        return result_for(delivery)
    with transaction.atomic():
        delivery = NotificationDelivery.objects.select_for_update().select_related('template', 'group__user').get(pk=delivery_id)
        now = timezone.now()
        delivery.status = 'sent'; delivery.sent_at = now; delivery.error_message = ''
        fields = ['status', 'sent_at', 'error_message']
        if bcc:
            delivery.payload = {**delivery.payload, 'bcc': bcc}
            fields.append('payload')
        delivery.save(update_fields=fields)
        current = set(sync_accounts(delivery.group, delivery.recipient))
        for user_id in current.intersection(delivery.payload.get('intended_account_ids', [])):
            NotificationDelivery.objects.create(template=delivery.template, group=delivery.group, recipient=str(user_id),
                status='sent', scheduled_at=now, sent_at=now, payload={'in_app_mirror_of': delivery.pk,
                    'in_app_subject': delivery.template.subject,
                    'in_app_body': delivery.payload.get('in_app_mirror_body', delivery.template.body), 'in_app_group_url': '',
                    'insurance_reminder_reservation_id': delivery.payload.get('insurance_reminder_reservation_id'),
                    'local_test': delivery.payload.get('local_test', False)})
    return result_for(delivery)
