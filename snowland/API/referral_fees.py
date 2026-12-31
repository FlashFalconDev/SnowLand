import csv
import json
from datetime import date
from itertools import islice

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_date
from rest_framework import serializers

from Client.models import Client
from Coach.models import Coach, PayrollLine, PayrollStatement
from Coach.payroll import calculate_payroll_statement, eligible_referral_coaches, referral_breakdown, referral_orders
from Control.tenant_memberships import staff_profile
from Resorts.models import Campus
from booking.models import CancellationRequest, OrderAmendment, Payment, ReservationGroup

from .admin_permissions import user_has_admin_permission


PERMISSION = 'referral_fees'
STATUSES = {
    'awaiting_completion': '待完課', 'unsettled': '尚未入薪資單', 'needs_review': '待財務處理',
    **dict(PayrollStatement.STATUS_CHOICES), 'mixed': '多張薪資單',
}
LOCKED = '介紹費涉及已送出、已確認或已發放的薪資，請交由財務使用薪資更正流程。'
REFUND_NOTE = '已有退款紀錄，請財務核對介紹費更正。'
REFERRAL_ACCESS_NOTICE = '這個帳號沒有開『教練現金介紹費』權限，請到 設定 → 員工與權限 → 職位設定 開啟'


def _referral_headquarters(request):
    profile = staff_profile(request.user, request.tenant)
    return bool(profile and profile.is_manager and profile.role == 'hq_admin')


def can_manage_referrals(request):
    return _referral_headquarters(request) and user_has_admin_permission(request.user, PERMISSION, request.tenant)


def order_detail_fields(request, order_scope, group):
    headquarters = _referral_headquarters(request)
    if headquarters and user_has_admin_permission(request.user, PERMISSION, request.tenant):
        return {'referral': order_referral_data(order_scope, group)}
    if (headquarters or request.user.is_superuser) and (
        user_has_admin_permission(request.user, 'order_view', request.tenant)
        and not user_has_admin_permission(request.user, PERMISSION, request.tenant)
    ):
        return {'referral_access_notice': REFERRAL_ACCESS_NOTICE}
    return {}


def candidates(tenant):
    return [{'id': coach.user_id, 'name': coach.name or coach.user.get_username()}
            for coach in eligible_referral_coaches(tenant).select_related('user').order_by('name', 'pk')]


def referral_lines(tenant):
    # A saved line remains authoritative even if its original booking was later archived.
    return PayrollLine.all_objects.filter(
        line_type='referral', is_deleted=False, statement__is_deleted=False,
        statement__coach__client=tenant, statement__campus__client=tenant,
    )


def affected_statements(group, user_ids):
    linked = referral_lines(group.client_id).filter(booking__reservation__group_id=group.pk)
    scope = Q(pk__in=linked.values('statement_id'))
    if group.referral_completion_date:
        scope |= Q(
            coach__user_id__in=user_ids, period_start__lte=group.referral_completion_date,
            period_end__gte=group.referral_completion_date,
        )
    return PayrollStatement.objects.live().filter(
        scope, coach__client_id=group.client_id, campus_id=group.campus_id,
    )


def order_referral_data(order_scope, group, *, include_candidates=False):
    active_order = referral_orders(order_scope).filter(pk=group.pk, campus__client_id=group.client_id).first()
    blocked = ''
    if not active_order:
        blocked = '只有有效的非測試訂單可以補登介紹人。'
    elif affected_statements(active_order, [group.referral_user_id]).exclude(status='draft').exists():
        blocked = LOCKED
    coach = Coach.objects.filter(client_id=group.client_id, user_id=group.referral_user_id).first() if group.referral_user_id else None
    data = {
        'referral_user_id': group.referral_user_id,
        'referral_name': (coach and coach.name) or (group.referral_user.get_username() if group.referral_user_id else ''),
        'blocked_reason': blocked,
    }
    if include_candidates:
        data['candidates'] = candidates(group.client_id)
    return data


class ReferralChangeInput(serializers.Serializer):
    referral_user_id = serializers.IntegerField(min_value=1, allow_null=True)
    reason = serializers.CharField(max_length=500)


@transaction.atomic
def change_referrer(order_scope, tenant, order_id, actor, referrer_id, reason):
    Client.objects.select_for_update().get(pk=tenant.pk)
    group = get_object_or_404(order_scope.select_for_update(), pk=order_id)
    active_order = referral_orders(order_scope).filter(pk=group.pk, campus__client=tenant).first()
    if not active_order:
        raise ValueError('只有有效的非測試訂單可以補登介紹人。')

    previous = group.referral_user_id
    if previous == referrer_id:
        return group
    if referrer_id and not eligible_referral_coaches(tenant).filter(user_id=referrer_id).exists():
        raise serializers.ValidationError('請從同租戶有啟用薪資規則及有效帳號的教練中選擇。')

    # Payroll calculation, publishing and settlement take the same tenant lock first.
    statements = list(affected_statements(active_order, [previous, referrer_id]).select_for_update().order_by('pk'))
    if any(statement.status != 'draft' for statement in statements):
        raise ValueError(LOCKED)

    group.referral_user_id = referrer_id
    group.save(update_fields=['referral_user'])
    for statement in statements:
        draft = calculate_payroll_statement(
            coach=statement.coach, campus=statement.campus,
            period_start=statement.period_start, period_end=statement.period_end,
        )
        if draft.settlement_snapshot:
            draft.settlement_snapshot = {}
            draft.save(update_fields=['settlement_snapshot', 'updated_at'])
    LogEntry.objects.create(
        user=actor, content_type=ContentType.objects.get_for_model(ReservationGroup), object_id=str(group.pk),
        object_repr=f'訂單 {group.order_number or group.pk}', action_flag=CHANGE,
        change_message=json.dumps({'field': 'referral_user', 'old': previous, 'new': referrer_id, 'reason': reason}, ensure_ascii=False),
    )
    return group


class ReferralFilters(serializers.Serializer):
    campus = serializers.IntegerField(min_value=1, required=False)
    referrer = serializers.IntegerField(min_value=1, required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    status = serializers.ChoiceField(choices=STATUSES, required=False)
    before = serializers.IntegerField(min_value=1, required=False)

    def validate(self, attrs):
        if attrs.get('start', date.min) > attrs.get('end', date.max):
            raise serializers.ValidationError('起日不能晚於迄日。')
        return attrs


def _snapshot_detail(line):
    meta = line.metadata
    booking, statement = line.booking, line.statement
    return {
        'date': meta.get('booking_date') or booking.date.isoformat(),
        'course': meta.get('course_name') or booking.course_name,
        'base': int(line.unit_amount), 'percent': str(line.quantity), 'amount': line.total_amount,
        'referrer_id': meta.get('referral_user_id', statement.coach.user_id),
        'referrer': meta.get('referral_name') or statement.coach.name or '歷史介紹人',
        'payroll_id': statement.pk, 'payroll_status': statement.status,
    }


def _snapshot_date(line, group):
    saved = parse_date(line.metadata.get('referral_completion_date') or '')
    if saved:
        return saved
    current = group.referral_completion_date
    if current and line.statement.period_start <= current <= line.statement.period_end:
        return current
    # Older lines saved the course and pay period, but did not save the order's last date.
    return line.booking.date


def _report_row(group, lines, coaches):
    coach = coaches.get(group.referral_user_id)
    locked_lines = [line for line in lines if line.statement.status != 'draft']
    lines = locked_lines or lines
    status = 'awaiting_completion'
    details = []
    saved = calculated = None
    referrer = (coach and coach.name) or (group.referral_user.get_username() if group.referral_user_id else '')
    referrer_ids = {group.referral_user_id}
    last_date = group.referral_completion_date
    note = ''
    if lines:
        details = [_snapshot_detail(line) for line in lines]
        last_date = max(_snapshot_date(line, group) for line in lines)
        referrer = '、'.join(dict.fromkeys(detail['referrer'] for detail in details))
        referrer_ids = {detail['referrer_id'] for detail in details}
        statuses = {detail['payroll_status'] for detail in details}
        status = statuses.pop() if len(statuses) == 1 else 'mixed'
        saved = sum(detail['amount'] for detail in details)
        if group.referral_import_review and not locked_lines:
            status, note = 'needs_review', '舊匯入訂單須核對課程費與加購或指定費，送出薪資前請重算草稿。'
    elif not group.referral_pending:
        try:
            if not last_date:
                raise ValueError('有效預約缺少堂次日期，請由財務核對。')
            details = [
                {'date': booking.date.isoformat(), 'course': booking.course_name, 'referrer': referrer,
                 'base': base, 'percent': str(percent), 'amount': amount}
                for booking, base, percent, amount in referral_breakdown(group, coach)
            ]
            calculated = sum(detail['amount'] for detail in details)
            status = 'unsettled'
        except ValueError as exc:
            status, note = 'needs_review', str(exc)
    if group.has_refund and (lines or not group.referral_pending):
        note = ' '.join(filter(None, [note, REFUND_NOTE]))
    if len({line.statement_id for line in lines}) > 1:
        note = ' '.join(filter(None, [note, '此訂單有多張薪資單的介紹費，請核對明細。']))
    percentages = {detail['percent'] for detail in details}
    return {
        'order_id': group.pk, 'order_number': group.order_number or str(group.pk),
        'campus': group.campus.name, 'referrer': referrer, 'referrer_ids': referrer_ids,
        'last_date': last_date, 'base': sum(detail['base'] for detail in details) if details else None,
        'percent': next(iter(percentages)) if len(percentages) == 1 else None,
        'mixed_percent': len(percentages) > 1, 'calculated_amount': calculated,
        'saved_amount': saved, 'status': status, 'status_label': STATUSES[status], 'note': note, 'details': details,
    }


def report_rows(order_scope, tenant, filters):
    lines = referral_lines(tenant)
    linked = lines.filter(booking__reservation__group_id=OuterRef('pk'), statement__campus_id=OuterRef('campus_id'))
    orders = referral_orders(order_scope).filter(campus__client=tenant).filter(
        Q(referral_user__isnull=False) | Exists(linked),
    ).annotate(has_refund=(
        Exists(Payment.objects.live().filter(reservation_group_id=OuterRef('pk'), status='refunded'))
        | Exists(CancellationRequest.objects.live().filter(group_id=OuterRef('pk'), status='refunded', refund_amount__gt=0))
        | Exists(OrderAmendment.objects.live().filter(group_id=OuterRef('pk'), status='settled', balance_amount__lt=0))
    )).select_related('campus', 'referral_user').order_by('-pk')
    if campus := filters.get('campus'):
        orders = orders.filter(campus_id=campus)
    if before := filters.get('before'):
        orders = orders.filter(pk__lt=before)
    if referrer := filters.get('referrer'):
        orders = orders.filter(Q(referral_user_id=referrer) | Exists(linked.filter(
            Q(metadata__referral_user_id=referrer) | Q(statement__coach__user_id=referrer),
        )))

    coaches = {coach.user_id: coach for coach in Coach.objects.filter(client=tenant, user__isnull=False).select_related('user')}
    groups = orders.iterator(chunk_size=100)
    while batch := list(islice(groups, 100)):
        by_group = {group.pk: [] for group in batch}
        campus_by_group = {group.pk: group.campus_id for group in batch}
        for line in lines.filter(booking__reservation__group_id__in=by_group).select_related(
            'booking__reservation', 'statement__coach',
        ).order_by('booking__date', 'pk'):
            group_id = line.booking.reservation.group_id
            if line.statement.campus_id == campus_by_group[group_id]:
                by_group[group_id].append(line)
        for group in batch:
            row = _report_row(group, by_group[group.pk], coaches)
            if referrer and referrer not in row['referrer_ids']:
                continue
            if filters.get('status') and filters['status'] != row['status']:
                continue
            if filters.get('start') or filters.get('end'):
                if not row['last_date'] or not filters.get('start', date.min) <= row['last_date'] <= filters.get('end', date.max):
                    continue
            del row['referrer_ids']
            yield row


def report_options(order_scope, tenant, request):
    campuses = Campus.objects.filter(client=tenant)
    if not request.can_view_all_campuses or request.selected_campus_id is not None:
        campuses = campuses.filter(pk__in=request.campus_ids)
    names = {person['id']: person['name'] for person in candidates(tenant)}
    historical = order_scope.filter(is_test=False, referral_user__isnull=False).values_list('referral_user_id', 'referral_user__username')
    for user_id, name in historical.order_by().distinct():
        names.setdefault(user_id, name)
    for current_id, current_name, saved_id, saved_name in referral_lines(tenant).filter(
        booking__reservation__group_id__in=order_scope.filter(is_test=False).values('pk'),
    ).values_list(
        'statement__coach__user_id', 'statement__coach__name', 'metadata__referral_user_id', 'metadata__referral_name',
    ).order_by().distinct().iterator():
        user_id = saved_id or current_id
        if user_id:
            names.setdefault(user_id, saved_name or current_name or '歷史介紹人')
    return {
        'campuses': list(campuses.order_by('name', 'pk').values('id', 'name')),
        'referrers': [{'id': user_id, 'name': name} for user_id, name in sorted(names.items(), key=lambda item: (item[1], item[0]))],
        'statuses': STATUSES,
    }


class _CsvBuffer:
    def write(self, value):
        return value


def referral_csv(rows):
    def cells(values):
        # Quote spreadsheet expressions in free text from order labels, coach names and course names.
        return [f"'{value}" if isinstance(value, str) and value.lstrip(' \t\r\n').startswith(('=', '+', '-', '@'))
                else value for value in values]

    def contents():
        writer = csv.writer(_CsvBuffer())
        yield '\ufeff' + writer.writerow([
            '訂單編號', '校區', '介紹人', '最後有效堂次日', '台幣基數', '比例',
            '試算介紹費（台幣）', '薪資單保存介紹費（台幣）', '薪資狀態', '待核對事項', '課程明細',
        ])
        for row in rows:
            details = '\n'.join(
                f"{line['date']} {line['course']}／{line['referrer']}／NT$ {line['base']} × {line['percent']}% = NT$ {line['amount']}"
                + (f"／薪資單 #{line['payroll_id']} {STATUSES[line['payroll_status']]}" if line.get('payroll_id') else '')
                for line in row['details']
            )
            percent = '依堂次' if row['mixed_percent'] else (f"{row['percent']}%" if row['percent'] is not None else '')
            yield writer.writerow(cells([
                row['order_number'], row['campus'], row['referrer'], row['last_date'], row['base'], percent,
                row['calculated_amount'], row['saved_amount'], row['status_label'], row['note'], details,
            ]))

    return StreamingHttpResponse(contents(), content_type='text/csv; charset=utf-8', headers={
        'Content-Disposition': 'attachment; filename="referral-fees.csv"', 'Cache-Control': 'no-store',
    })
