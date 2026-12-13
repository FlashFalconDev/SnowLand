"""Session-only admin endpoints for password-reset email wording and copy (BCC) recipients."""
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException, ParseError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from booking.password_reset_email import preview_password_reset
from Client.email_policy import (
    PolicyError, clean_reset_texts, policy_payload, restore_defaults, save_policy,
)
from Client.outbound_email import record_email_failure

from .email_settings import CanManageEmailSettings


def policy_error(exc):
    return Response({'code': 400, 'msg': exc.message, 'data': {'field': exc.field}}, status=400)


@method_decorator(never_cache, name='dispatch')
class EmailPolicyBase(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [CanManageEmailSettings]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    permission_key = 'email_settings'

    def handle_exception(self, exc):
        if isinstance(exc, PolicyError):
            return policy_error(exc)
        if isinstance(exc, ParseError):
            return Response({'code': 400, 'msg': '格式不正確'}, status=400)
        if isinstance(exc, APIException):
            return super().handle_exception(exc)
        tenant = getattr(self.request, 'tenant', None)
        record_email_failure(getattr(tenant, 'pk', None), 'email_policy', exc)
        return Response({'code': 500, 'msg': '目前無法完成設定，請聯絡管理員。'}, status=500)


class EmailPolicyView(EmailPolicyBase):
    def get(self, request, client_code):
        get_token(request._request)
        return Response({'code': 200, 'data': policy_payload(request.tenant)})

    def put(self, request, client_code):
        data = request.data
        if not isinstance(data, dict) or set(data) - {'texts', 'copy_emails', 'copy_events'}:
            raise PolicyError('格式不正確')
        return Response({'code': 200, 'msg': '已儲存', 'data': save_policy(request.tenant, request.user, data)})


class EmailPolicyPreviewView(EmailPolicyBase):
    """只回傳 HTML，不寄信、不存檔。"""

    def post(self, request, client_code):
        data = request.data if isinstance(request.data, dict) else {}
        texts = clean_reset_texts(data.get('texts', {}))
        return Response({'code': 200, 'data': preview_password_reset(texts, request.tenant.name)})


class EmailPolicyRestoreView(EmailPolicyBase):
    def post(self, request, client_code):
        data = request.data if isinstance(request.data, dict) else {}
        if set(data) - {'key'}:
            raise PolicyError('格式不正確')
        return Response({'code': 200, 'msg': '已還原預設', 'data': restore_defaults(request.tenant, request.user, data.get('key'))})
