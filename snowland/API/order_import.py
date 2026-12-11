"""Headquarters-only template, preview and commit endpoints."""

import json
from pathlib import PurePosixPath

from django.http import FileResponse
from django.utils import timezone
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from booking.models import Booking, OrderImportBatch, ReservationGroup
from booking.order_import.parser import FileError, GENERAL, MAX_BYTES, PHOTO
from booking.order_import.reconcile import ROLES, reconcile
from booking.order_import.service import PREVIEW_TTL, CommitError, commit_batch, preview_batch, purge_expired_previews
from booking.order_import.staging import STAGING_VERSION, preview_general, review_batch, review_field_values, review_result_token
from booking.order_import.template import PHOTO_TEMPLATE_FILENAME, TEMPLATE_PATH, workbook_for_tenant
from Client.tenant_settings import order_import_enabled

from .admin_permissions import user_has_admin_permission
from .admin_views import IsTenantManager, _campus_ids, _is_headquarters


def import_type_from(values):
    import_type = values.get('import_type', GENERAL)
    if import_type not in (GENERAL, PHOTO):
        raise ValidationError({'detail': '請選擇一般課程或雪地攝影。'})
    return import_type


def visible_import_results(batch, results, *, field_values=None):
    order_ids = {result.get('order_id') for result in results if result.get('order_id')}
    live_orders = set(ReservationGroup.objects.live().filter(
        client_id=batch.client_id, pk__in=order_ids,
    ).values_list('pk', flat=True))
    booking_ids = {result.get('booking_id') for result in results if result.get('booking_id')}
    live_bookings = set(Booking.objects.live().filter(
        reservation__group__client_id=batch.client_id, pk__in=booking_ids,
    ).values_list('pk', flat=True))
    rendered = []
    for result in results:
        if ((result.get('order_id') and result['order_id'] not in live_orders)
                or (result.get('booking_id') and result['booking_id'] not in live_bookings)):
            neutral = {'row_number': result['row_number'], 'group_key': '', 'status': 'skipped',
                       'level': 'ok', 'code': 'not_available', 'message_zh': '此列目前無可顯示的結果。', 'columns': []}
            rendered.append({**neutral, 'issues': [neutral]})
        else:
            row = {key: value for key, value in result.items() if key != 'member_snapshot'}
            if field_values is not None and result['row_number'] in field_values:
                row['field_values'] = field_values[result['row_number']]
                row['review_token'] = review_result_token(result)
            else:
                row.pop('member_choices', None)
                row.pop('lesson_details', None)
            rendered.append(row)
    return rendered


def batch_response(batch, *, committed=False):
    order_results = visible_import_results(batch, batch.order_results, field_values=review_field_values(batch))
    hidden = {row['row_number'] for row in order_results if row['code'] == 'not_available'}
    data = {
        'batch_id': batch.pk, 'file_sha256': batch.file_sha256, 'status': batch.status,
        'summary': batch.summary, 'order_results': order_results,
        'row_results': [row for row in batch.row_results if row.get('order_row_number', row['row_number']) not in hidden],
    }
    if committed or batch.commit_results:
        results = sorted(batch.commit_results.values(), key=lambda result: result['row_number'])
        data['commit_results'] = visible_import_results(batch, results)
    return Response({'code': 200, 'data': data})


def request_batch_id(data):
    batch_id = data.get('batch_id')
    if type(batch_id) is not int or not 0 < batch_id < 2**63:
        raise ValidationError({'detail': '無效的批次編號'})
    return batch_id


def overbook_settings(data):
    allow = data.get('allow_overbook', False)
    reason = data.get('overbook_reason', '')
    if type(allow) is not bool or not isinstance(reason, str):
        raise ValidationError({'detail': '超賣設定或原因格式錯誤'})
    reason = reason.strip()
    if allow and (not reason or len(reason) > 1000 or '\\x00' in reason):
        raise ValidationError({'detail': '允許超賣時，請填寫 1 至 1000 字的原因'})
    return allow, reason if allow else ''


def reconcile_options(data):
    columns = data.get('columns')
    if isinstance(columns, str):
        try:
            columns = json.loads(columns) if columns.strip() else None
        except ValueError:
            columns = False
    if columns is not None and (not isinstance(columns, dict) or set(columns) - set(ROLES) or any(
            value is not None and type(value) is not int for value in columns.values())):
        raise ValidationError({'detail': '欄位選擇格式錯誤'})
    year = data.get('year')
    if isinstance(year, str):
        year = int(year) if year.strip().isascii() and year.strip().isdecimal() else (None if not year.strip() else False)
    if year is not None and (type(year) is not int or not 2000 <= year <= 2100):
        raise ValidationError({'detail': '年份請填 2000 到 2100 之間的西元年'})
    return columns, year


class OrderImportAdminViewSet(ViewSet):
    permission_classes = [IsTenantManager]
    permission_key = 'order_edit'

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not (_is_headquarters(request) and user_has_admin_permission(request.user, 'order_edit', request.tenant)):
            raise PermissionDenied('只有具修改與排課權限的總部管理員可以匯入訂單')
        if not order_import_enabled(request.tenant):
            raise PermissionDenied('此學校已停用訂單匯入')
        if request.method == 'POST':
            SessionAuthentication().enforce_csrf(request)

    @action(detail=False, methods=['get'])
    def template(self, request, client_code=None):
        import_type = import_type_from(request.query_params)
        return FileResponse(
            workbook_for_tenant(request.tenant, import_type=import_type, campus_ids=_campus_ids(request)),
            as_attachment=True, filename=PHOTO_TEMPLATE_FILENAME if import_type == PHOTO else TEMPLATE_PATH.name,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    @action(detail=False, methods=['post'], parser_classes=[MultiPartParser])
    def preview(self, request, client_code=None):
        import_type = import_type_from(request.data)
        files = request.FILES.getlist('file')
        if len(files) != 1:
            raise ValidationError({'detail': '請選擇一份 .xlsx 或 .csv 檔案'})
        uploaded = files[0]
        if uploaded.size > MAX_BYTES:
            return Response({'detail': '檔案不可超過 5 MB', 'code': 'file_too_large'}, status=413)
        filename = PurePosixPath(uploaded.name.replace('\\', '/')).name
        try:
            content = uploaded.read(MAX_BYTES + 1)
            if import_type == GENERAL:
                batch = preview_general(request.tenant, request.user, filename, content)
            else:
                batch = preview_batch(request.tenant, request.user, filename, content,
                                      import_type=import_type, campus_ids=_campus_ids(request))
        except FileError as exc:
            return Response({'detail': str(exc), 'code': exc.code, 'columns': exc.columns}, status=400)
        return batch_response(batch)

    @action(detail=False, methods=['post'], parser_classes=[JSONParser])
    def commit(self, request, client_code=None):
        data = request.data
        if not isinstance(data, dict) or data.get('confirm') is not True:
            raise ValidationError({'detail': '請先確認已核對預覽'})
        batch_id = request_batch_id(data)
        allow, reason = overbook_settings(data)
        try:
            saved = OrderImportBatch.objects.only('summary').get(pk=batch_id, client=request.tenant)
            if saved.summary.get('import_type') == GENERAL:
                if allow:
                    raise ValidationError({'detail': '滿額訂單須個別確認。'})
                batch = review_batch(request.tenant, request.user, batch_id, operation='bulk')
            else:
                batch = commit_batch(request.tenant, request.user, batch_id, allow, reason, campus_ids=_campus_ids(request))
        except OrderImportBatch.DoesNotExist:
            raise NotFound('找不到此學校的匯入批次')
        except CommitError as exc:
            return Response({'detail': str(exc)}, status=409)
        return batch_response(batch, committed=True)

    @action(detail=False, methods=['get'])
    def pending(self, request, client_code=None):
        purge_expired_previews(tenant=request.tenant)
        batches = OrderImportBatch.objects.filter(
            client=request.tenant, status='previewed', staged_input__isnull=False,
            created_at__gte=timezone.now() - PREVIEW_TTL, summary__staging_version=STAGING_VERSION,
        ).order_by('-pk')
        return Response({'code': 200, 'data': list(batches.values('id', 'filename', 'created_at')[:50])})

    def requested_batch(self, pk):
        if not (pk and pk.isascii() and pk.isdecimal() and len(pk) <= 19 and 0 < int(pk) < 2**63):
            raise NotFound('找不到此學校的匯入批次')
        batch = OrderImportBatch.objects.filter(pk=pk, client=self.request.tenant).first()
        if batch is None:
            raise NotFound('找不到此學校的匯入批次')
        return batch

    def retrieve(self, request, pk=None, client_code=None):
        return batch_response(self.requested_batch(pk))

    @action(detail=True, methods=['get'])
    def fields(self, request, pk=None, client_code=None):
        row = request.query_params.get('row_number', '')
        if not (row.isascii() and row.isdecimal() and len(row) <= 4 and int(row) >= 3):
            raise NotFound('找不到此批次的待確認資料列')
        batch = self.requested_batch(pk)
        field_values = review_field_values(batch, order_row_number=int(row)).get(int(row))
        if field_values is None:
            raise NotFound('找不到此批次的待確認資料列')
        return Response({'code': 200, 'data': field_values}, headers={'Cache-Control': 'private, no-store'})

    @action(detail=False, methods=['post'], parser_classes=[JSONParser])
    def review(self, request, client_code=None):
        data = request.data
        if not isinstance(data, dict):
            raise ValidationError({'detail': '無效的待確認操作'})
        operation = data.get('operation')
        row_number = data.get('row_number')
        edits = data.get('edits', [])
        member_choice = data.get('member_choice')
        defer_assignment = data.get('defer_assignment', False)
        expected_review = data.get('review_token')
        if (operation not in ('edit', 'confirm', 'discard')
                or (row_number is None and operation != 'discard')
                or (row_number is not None and (type(row_number) is not int or row_number < 3))
                or not isinstance(edits, list) or len(edits) > 2000
                or any(not isinstance(edit, dict) for edit in edits)
                or type(defer_assignment) is not bool
                or (member_choice is not None and (not isinstance(member_choice, str) or len(member_choice) > 64))
                or (expected_review is not None and (not isinstance(expected_review, str) or len(expected_review) != 64))
                or ((member_choice is not None or defer_assignment or expected_review is not None) and operation != 'confirm')
                or (not edits and operation == 'edit') or (edits and operation != 'edit')):
            raise ValidationError({'detail': '無效的待確認操作'})
        allow, reason = overbook_settings(data)
        try:
            batch = review_batch(request.tenant, request.user, request_batch_id(data),
                                 operation=operation, row_number=row_number, edits=edits,
                                 allow_overbook=allow and operation == 'confirm', reason=reason,
                                 member_choice=member_choice, defer_assignment=defer_assignment, expected_review=expected_review)
        except OrderImportBatch.DoesNotExist:
            raise NotFound('找不到此學校的匯入批次')
        except CommitError as exc:
            return Response({'detail': str(exc)}, status=409)
        return batch_response(batch, committed=True)

    @action(detail=False, methods=['post'], parser_classes=[MultiPartParser, JSONParser])
    def reconcile(self, request, client_code=None):
        """Read-only: which orders in an outside list are not in the system yet. Writes nothing."""
        data = request.data
        columns, year = reconcile_options(data)
        files = request.FILES.getlist('file') if hasattr(request, 'FILES') else []
        text = data.get('text')
        if len(files) > 1 or (files and text) or (not files and not isinstance(text, str)):
            raise ValidationError({'detail': '請上傳一份 .xlsx／.csv 檔案，或貼上訂單資料（二選一）'})
        try:
            if files:
                uploaded = files[0]
                if uploaded.size > MAX_BYTES:
                    return Response({'detail': '檔案不可超過 5 MB', 'code': 'file_too_large'}, status=413)
                filename = PurePosixPath(uploaded.name.replace('\\', '/')).name
                result = reconcile(request.tenant, filename=filename, content=uploaded.read(MAX_BYTES + 1),
                                   columns=columns, year=year)
            else:
                result = reconcile(request.tenant, text=text, columns=columns, year=year)
        except FileError as exc:
            return Response({'detail': str(exc), 'code': exc.code, 'columns': exc.columns}, status=400)
        return Response({'code': 200, 'data': result}, headers={'Cache-Control': 'private, no-store'})
