"""Document reminders use the existing audited order-email delivery, not a second mailer."""
from urllib.parse import urlsplit, urlunsplit
from django.conf import settings
from django.core.validators import validate_email
from django.core.validators import URLValidator
from django.core.exceptions import ValidationError as InvalidEmail
from rest_framework import serializers
from .manual_notifications import NotificationConflict
from .order_email_notifications import mail_mode
from booking.insurance_cutoff import insurance_cutoff_date, insurance_intake_closed
from booking.insurance_eligibility import insurance_operation_block, member_insurance_eligibility
from booking.lesson_member_origins import evidence_dates
from booking.legal_documents import get_current_waiver, waiver_requires_resign
from booking.pre_course_questions import insurance_questions_need_update


def course_forms_url(member):
    """The configured public site, never the request Host or a caller's redirect."""
    from booking.payment_access import school_payment_base_url
    try:
        parts = urlsplit(school_payment_base_url(member.reservation.group.client))
    except ValueError:
        return ''
    from booking.lesson_member_origins import live_origins
    reservation_ids = set(live_origins().filter(original_member=member).values_list('booking__reservation_id', flat=True))
    query = f'reservation={member.reservation_id}'
    if reservation_ids:
        query = f'reservation={next(iter(reservation_ids))}' if len(reservation_ids) == 1 else ''
    return urlunsplit((parts.scheme, parts.netloc,
        f'/{member.reservation.group.client.internal_code}/membership/pre-course-forms',
        query, ''))


class InsuranceReminderInput(serializers.Serializer):
    field = serializers.ChoiceField(choices=['insurance', 'waiver'])
    recipient_email = serializers.EmailField(max_length=200)
    request_key = serializers.UUIDField()

    def validate(self, attrs):
        if set(self.initial_data) - set(self.fields):
            raise serializers.ValidationError('只接受資料種類、預覽收件人及寄信識別碼')
        return attrs


def reminder_preview(member, field):
    if field not in {'insurance','waiver'}:
        raise serializers.ValidationError({'field':'請選擇學員投保資料或聲明書'})
    if member.reservation.status in {'cancelled', 'deleted'} and not evidence_dates(member):
        raise NotificationConflict('課程已取消或刪除，不發送課前資料提醒')
    if field == 'insurance' and member.insurance_processing_status == 'ineligible':
        raise NotificationConflict('不符投保資格的學員不發送學員投保資料提醒')
    if field == 'insurance':
        blocked = insurance_operation_block(member_insurance_eligibility(member)[0])
        if blocked:
            raise NotificationConflict(f'{blocked}，不發送學員投保資料提醒')
    group = member.reservation.group
    if field == 'insurance' and insurance_intake_closed(member, insurance_cutoff_date(group.client)):
        raise NotificationConflict('已超過加保截止時間，無法發送學員投保資料提醒。')
    document = get_current_waiver(group.client)
    requires_resign = field == 'waiver' and waiver_requires_resign(member, document)
    requires_update = field == 'insurance' and insurance_questions_need_update(member, document)
    if getattr(member, f'{field}_completed_at') and not (requires_resign or requires_update):
        raise NotificationConflict('這份資料已完成，不需要再提醒')
    data = member.insurance_data if isinstance(member.insurance_data, dict) else {}
    contact = group.booking_contact if isinstance(group.booking_contact, dict) else {}
    # Explicitly linked guardian/member takes priority. Never look up an arbitrary
    # account merely because it shares an Email address with an order contact.
    candidates = [user.email for user in (member.guardian, member.user) if user and user.is_active]
    candidates += [data.get('email'), getattr(group.user,'email',''), contact.get('email')]
    recipient = ''
    for value in candidates:
        if not isinstance(value,str) or len(value.strip()) > 200:
            continue
        try:
            validate_email(value.strip())
        except InvalidEmail:
            continue
        recipient = value.strip().lower(); break
    if not recipient:
        raise serializers.ValidationError({'recipient_email':'此學員、家長及訂購人尚無可用信箱，請先確認聯絡資料'})
    label = '學員投保資料' if field == 'insurance' else '課前聲明書'
    opening = '您好，SnowLand課前聲明書已更新，請重新閱讀並簽署最新版本。' if requires_resign else f'您好，您的課程尚有{label}未完成。'
    url = course_forms_url(member)
    message = opening+'請登入 SnowLand 網站的會員專區，開啟「我的訂單」或「同行課程」的課前資料，完成填寫。若由家長協助，請使用已綁定的家長帳號。謝謝。'
    if url:
        message += '\n\n登入後填寫本次課前資料：\n'+url
    return {'field':field,'recipient_email':recipient,'subject':f'SnowLand {label}' + ('更新提醒' if requires_resign else '待完成提醒'),
        'message':message, 'action_url':url,
        **mail_mode()}
