"""後台批次補原始訂購日期（權限與「訂單匯入」相同）。"""
from pathlib import PurePosixPath

from django.http import FileResponse
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from booking.order_date_backfill import (
    MAX_BYTES, TEMPLATE_FILENAME, BackfillFileError, BackfillRefused, apply_backfill, build_preview, template_workbook,
)

from Client.tenant_settings import order_import_enabled

from .admin_permissions import user_has_admin_permission
from .admin_views import IsTenantManager, _is_headquarters


class OrderDateBackfillAdminViewSet(ViewSet):
    """權限與訂單匯入完全相同：總部、order_edit、租戶啟用匯入、POST 需 CSRF。"""
    permission_classes = [IsTenantManager]
    permission_key = 'order_edit'

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not (_is_headquarters(request) and user_has_admin_permission(request.user, 'order_edit', request.tenant)):
            raise PermissionDenied('只有具修改與排課權限的總部管理員可以補原始訂購日期')
        if not order_import_enabled(request.tenant):
            raise PermissionDenied('此學校已停用訂單匯入')
        if request.method == 'POST':
            SessionAuthentication().enforce_csrf(request)

    def _upload(self, request):
        files = request.FILES.getlist('file')
        if len(files) != 1:
            raise ValidationError({'detail': '請選擇一份 .xlsx 或 .csv 檔案'})
        uploaded = files[0]
        if uploaded.size > MAX_BYTES:
            raise ValidationError({'detail': '檔案不可超過 5 MB'})
        filename = PurePosixPath(uploaded.name.replace('\\', '/')).name
        return filename, uploaded.read(MAX_BYTES + 1)

    @action(detail=False, methods=['get'])
    def template(self, request, client_code=None):
        return FileResponse(
            template_workbook(), as_attachment=True, filename=TEMPLATE_FILENAME,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    @action(detail=False, methods=['post'], parser_classes=[MultiPartParser])
    def preview(self, request, client_code=None):
        filename, content = self._upload(request)
        try:
            result = build_preview(request.tenant, filename, content)
        except BackfillFileError as exc:
            return Response({'detail': str(exc)}, status=400)
        result.pop('_parsed_rows')
        return Response({'code': 200, 'data': result}, headers={'Cache-Control': 'private, no-store'})

    @action(detail=False, methods=['post'], parser_classes=[MultiPartParser])
    def apply(self, request, client_code=None):
        if request.data.get('confirm') != 'true':
            raise ValidationError({'detail': '請先確認已核對預覽'})
        filename, content = self._upload(request)
        try:
            result = apply_backfill(request.tenant, request.user, filename, content,
                                    confirm_overwrite=request.data.get('confirm_overwrite') == 'true')
        except BackfillFileError as exc:
            return Response({'detail': str(exc)}, status=400)
        except BackfillRefused as exc:
            return Response({'detail': str(exc)}, status=409)
        result.pop('_parsed_rows')
        return Response({'code': 200, 'data': result}, headers={'Cache-Control': 'private, no-store'})
