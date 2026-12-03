"""Session-only admin endpoints for configuring and testing the tenant sender."""
from django.core.mail import EmailMessage
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException, ParseError, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from Client.email_settings import (
    CONTROL_CHARACTER, EmailSettingsError, configuration_status, prepare_test,
    record_test_success, save_configuration,
)
from Client.outbound_email import record_email_failure, send_tenant_email
from Control.tenant_memberships import staff_profile

from .admin_permissions import user_has_admin_permission
from .admin_views import IsTenantManager, _staff_all_campuses


class SMTPTextField(serializers.CharField):
    @sensitive_variables()
    def run_validation(self, data=serializers.empty):
        if data is not serializers.empty:
            if not isinstance(data, str) or CONTROL_CHARACTER.search(data):
                self.fail('invalid')
            try:
                data.encode('utf-8')
            except UnicodeEncodeError:
                self.fail('invalid')
        return super().run_validation(data)


class EmailSettingsInput(serializers.Serializer):
    updated_at = serializers.DateTimeField(allow_null=True)
    smtp_host = SMTPTextField(max_length=253, required=False)
    smtp_port = serializers.IntegerField(min_value=1, max_value=65535, required=False)
    smtp_mode = serializers.ChoiceField(choices=('starttls', 'ssl'), required=False)
    smtp_user = SMTPTextField(max_length=254, required=False, allow_blank=True)
    smtp_password = SMTPTextField(max_length=512, required=False, allow_blank=True, write_only=True)
    from_email = SMTPTextField(max_length=254, required=False, allow_blank=True)
    from_display_name = SMTPTextField(max_length=120, required=False, allow_blank=True)

    @sensitive_variables()
    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) - set(self.fields):
            raise ValidationError({'non_field_errors': ['invalid_settings']})
        password = data.get('smtp_password')
        if isinstance(password, str) and not password.isascii():
            raise EmailSettingsError('invalid_smtp_password', 'smtp_password')
        if 'smtp_port' in data and type(data['smtp_port']) is not int:
            raise ValidationError({'smtp_port': ['invalid_smtp_transport']})
        for key in ('enabled', 'clear_password'):
            if key in data and type(data[key]) is not bool:
                raise ValidationError({'non_field_errors': ['invalid_settings']})
        if data.get('clear_password') and (data.get('smtp_password') or data.get('enabled')):
            raise ValidationError({'non_field_errors': ['invalid_settings']})
        return super().to_internal_value(data)

    def validate_smtp_host(self, value):
        return value.lower()


class EmailSettingsPatch(EmailSettingsInput):
    enabled = serializers.BooleanField(required=False)
    clear_password = serializers.BooleanField(required=False, write_only=True)


class CanManageEmailSettings(IsTenantManager):
    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        profile = staff_profile(request.user, request.tenant)
        return bool(
            profile and profile.is_manager and profile.role == 'hq_admin' and _staff_all_campuses(profile)
            and user_has_admin_permission(request.user, view.permission_key, request.tenant)
        )


MESSAGES = {
    'invalid_settings': '請檢查寄件欄位格式、字元與長度。',
    'settings_unavailable': '目前無法完成寄件設定，請聯絡管理員。',
    'invalid_smtp_host': '請使用允許的 SMTP 主機 smtp.gmail.com。',
    'invalid_smtp_transport': '請使用 587／STARTTLS 或 465／SSL。',
    'invalid_email': '請填寫有效的完整電子郵件地址。',
    'invalid_smtp_password': '應用程式密碼僅允許 ASCII 字元，請移除不換行空白或全形字元後重新輸入。',
    'password_required': '變更 SMTP 主機、連接埠、加密方式或帳號時，請重新輸入密碼。',
    'settings_incomplete': '寄件設定不完整，請填寫寄件地址、SMTP 帳號與密碼。',
    'service_not_ready': '寄件服務設定尚未就緒，請聯絡管理員',
    'credential_unavailable': '已設定的密碼無法使用，請重新輸入密碼並測試。',
    'settings_conflict': '設定已更新，請重新載入後再操作。',
    'test_required': '請先以目前的設定成功寄出測試信。',
    'rate_limited': '測試寄送過於頻繁，請稍後再試。',
    'smtp_auth_failed': 'SMTP 驗證失敗，請確認帳號與應用程式密碼。',
    'smtp_timeout': 'SMTP 連線逾時，請稍後再試。',
    'smtp_not_accepted': 'SMTP 未確認接受測試信，請先查看收件匣。',
    'smtp_unavailable': '無法完成 SMTP 寄送，請核對寄件設定後再試。',
    'unsafe_smtp_destination': 'SMTP 主機無法安全連線，請聯絡管理員。',
}
ERROR_STATUS = {
    'settings_conflict': 409, 'rate_limited': 429, 'settings_unavailable': 500,
    'service_not_ready': 503, 'smtp_timeout': 504,
}


def error_response(code, field=None):
    status = ERROR_STATUS.get(code, 502 if code.startswith('smtp_') or code == 'unsafe_smtp_destination' else 400)
    data = {'reason': code}
    if field:
        data['field'] = field
    return Response({'code': status, 'msg': MESSAGES[code], 'data': data}, status=status)


@method_decorator(never_cache, name='dispatch')
@method_decorator(sensitive_post_parameters(), name='dispatch')
class EmailSettingsView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanManageEmailSettings]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    permission_key = 'email_settings'

    def handle_exception(self, exc):
        if isinstance(exc, ParseError):
            return error_response('invalid_settings')
        if isinstance(exc, EmailSettingsError):
            return error_response(exc.code, exc.field)
        if isinstance(exc, APIException):
            return super().handle_exception(exc)
        # Keep credential-bearing requests out of error reports, including in DEBUG.
        tenant = getattr(self.request, 'tenant', None)
        record_email_failure(getattr(tenant, 'pk', None), 'email_settings', exc)
        return error_response('settings_unavailable')

    def get(self, request, client_code):
        get_token(request._request)
        return Response({'code': 200, 'data': configuration_status(request.tenant)})

    @sensitive_variables()
    def patch(self, request, client_code):
        serializer = EmailSettingsPatch(data=request.data)
        if not serializer.is_valid():
            return error_response('invalid_smtp_transport' if 'smtp_port' in serializer.errors else 'invalid_settings')
        return Response({'code': 200, 'data': save_configuration(request.tenant, serializer.validated_data)})


class EmailSettingsTestView(EmailSettingsView):
    http_method_names = ['post', 'options']

    @sensitive_variables()
    def post(self, request, client_code):
        serializer = EmailSettingsInput(data=request.data)
        if not serializer.is_valid():
            return error_response('invalid_smtp_transport' if 'smtp_port' in serializer.errors else 'invalid_settings')
        payload = serializer.validated_data
        candidate = prepare_test(request.tenant, request.user.pk, payload)
        try:
            send_tenant_email(EmailMessage(
                subject='SnowLand 寄件信箱測試',
                body='這是一封 SnowLand 寄件測試信。收到這封信後，請回到後台儲存寄件設定。',
                to=[candidate.from_email],
            ), client_id=request.tenant.pk, candidate=candidate)
        except EmailSettingsError as exc:
            record_email_failure(request.tenant.pk, 'settings_test', exc)
            raise
        updated_at = record_test_success(request.tenant, payload['updated_at'], candidate)
        return Response({'code': 200, 'msg': 'SMTP 已接受，請查收', 'data': {'updated_at': updated_at}})