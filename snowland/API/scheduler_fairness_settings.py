"""HQ endpoint for the tenant's season fairness settings (booking module JSON)."""
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from booking.season_fairness import season_bounds
from Client.models import ModuleInfo, ModuleSetting
from Client.tenant_settings import (
    SCHEDULER_FAIRNESS_BAND_HOURS_DEFAULT, SCHEDULER_FAIRNESS_BAND_HOURS_MAX, SCHEDULER_SEASON_DEFAULT,
    parse_fairness_band_hours, parse_season_month_day, scheduler_fairness_settings,
)

from .admin_views import IsTenantManager, _is_headquarters

TAIPEI = ZoneInfo('Asia/Taipei')
FIELDS = {'season_start', 'season_end', 'band_hours'}


def _month_day(value):
    return f'{value[0]:02d}-{value[1]:02d}'


def settings_payload(tenant):
    settings = scheduler_fairness_settings(tenant)
    today = timezone.localdate(timezone=TAIPEI)
    current = season_bounds(today, settings)
    return {
        'season_start': _month_day(settings.season_start),
        'season_end': _month_day(settings.season_end),
        'band_hours': settings.band_minutes / 60,
        'defaults': {
            'season_start': SCHEDULER_SEASON_DEFAULT[0],
            'season_end': SCHEDULER_SEASON_DEFAULT[1],
            'band_hours': SCHEDULER_FAIRNESS_BAND_HOURS_DEFAULT,
        },
        'current_season': {'start': current[0].isoformat(), 'end': current[1].isoformat()} if current else None,
    }


class SchedulerFairnessSettingsView(APIView):
    permission_classes = [IsTenantManager]
    permission_key = 'coach_directory'

    def _require_headquarters(self, request):
        if not _is_headquarters(request):
            raise PermissionDenied('只有總部管理員可以查看或修改排課公平性設定')

    def get(self, request, client_code=None):
        self._require_headquarters(request)
        return Response({'code': 200, 'msg': 'OK', 'data': settings_payload(request.tenant)})

    @transaction.atomic
    def put(self, request, client_code=None):
        self._require_headquarters(request)
        data = request.data
        if not isinstance(data, dict) or set(data) != FIELDS:
            raise ValidationError({'non_field_errors': ['請提供季開始、季結束與時數差距帶']})
        errors = {}
        start = parse_season_month_day(data['season_start'])
        end = parse_season_month_day(data['season_end'])
        band = parse_fairness_band_hours(data['band_hours'])
        if start is None:
            errors['season_start'] = ['請用 MM-DD 格式填寫有效日期（不接受 02-29）']
        if end is None:
            errors['season_end'] = ['請用 MM-DD 格式填寫有效日期（不接受 02-29）']
        if start is not None and start == end:
            errors['season_end'] = ['季結束不可與季開始同一天']
        if band is None:
            errors['band_hours'] = [f'請填 0 到 {SCHEDULER_FAIRNESS_BAND_HOURS_MAX} 小時，以 0.5 小時為單位']
        if errors:
            raise ValidationError(errors)
        module = ModuleInfo.objects.filter(module_sid='booking').first()
        if module is None or not module.is_active:
            raise ValidationError({'non_field_errors': ['預約模組未啟用，無法儲存排課設定']})
        row = ModuleSetting.objects.select_for_update().filter(client=request.tenant, module=module).first()
        if row is None:
            row = ModuleSetting(client=request.tenant, module=module, is_active=True, settings={})
        elif not row.is_active:
            raise ValidationError({'non_field_errors': ['預約模組未啟用，無法儲存排課設定']})
        settings = row.settings if isinstance(row.settings, dict) else {}
        row.settings = {
            **settings,
            'scheduler_season_start': _month_day(start),
            'scheduler_season_end': _month_day(end),
            'scheduler_fairness_band_hours': data['band_hours'],
        }
        row.save()
        return Response({'code': 200, 'msg': '排課公平性設定已儲存', 'data': settings_payload(request.tenant)})
