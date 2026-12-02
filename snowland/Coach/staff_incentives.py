"""Monthly administrative salary and bonuses. Records accounting only; never transfers money."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone

from Client.models import Client
from Resorts.models import Campus
from booking.models import Booking, CancellationRequest, ReservationGroup
from booking.operations import prefetch_order_activity
from booking.order_testing import exclude_test_orders
from .models import StaffIncentiveLine, StaffIncentiveRule, StaffIncentiveStatement


def _next_month(day):
    return date(day.year + (day.month == 12), 1 if day.month == 12 else day.month + 1, 1)


def _money(amount):
    return int(Decimal(amount).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def _lock_statement(statement, actor=None):
    user_ids = {statement.user_id}
    if actor is not None:
        user_ids.add(actor.pk)
    list(User.objects.select_for_update().filter(pk__in=user_ids).order_by('pk'))
    Campus.objects.select_for_update().get(pk=statement.campus_id)
    return StaffIncentiveStatement.objects.select_for_update().get(pk=statement.pk)


def _totals(statement):
    statement.total_amount = statement.monthly_salary_amount + statement.earned_amount - statement.refund_deduction + statement.adjustment
    statement.save()
    return statement


def _monthly_salary(rule, month, next_month):
    if not rule or not rule.monthly_salary:
        return 0, {}
    if not rule.employment_start or (rule.employment_end and rule.employment_end < rule.employment_start):
        raise ValueError('請先修正固定月薪的到職及離職日期')
    month_end = next_month - timedelta(days=1)
    start = max(month, rule.employment_start)
    end = min(month_end, rule.employment_end or month_end)
    month_days = (next_month - month).days
    employed_days = max((end - start).days + 1, 0)
    amount = _money(Decimal(rule.monthly_salary) * employed_days / month_days)
    return amount, {
        'monthly_salary': rule.monthly_salary,
        'employed_days': employed_days,
        'month_days': month_days,
        'start': start.isoformat() if employed_days else None,
        'end': end.isoformat() if employed_days else None,
    }


@transaction.atomic
def calculate_staff_incentive(*, user, campus, month):
    if type(month) is not date or month.day != 1:
        raise ValueError('結算月份請使用每月1日')
    if month > timezone.localdate().replace(day=1):
        raise ValueError('不能計算未來月份的員工獎金')
    Client.objects.select_for_update().get(pk=campus.client_id)
    user = User.objects.select_for_update().get(pk=user.pk)
    campus = Campus.objects.select_for_update().get(pk=campus.pk)
    if StaffIncentiveStatement.all_objects.filter(user=user, campus=campus, month=month, is_deleted=True).exists():
        raise ValueError('此月份已有封存員工獎金，須先由平台管理者還原該批次')
    rule = StaffIncentiveRule.objects.filter(user=user, campus=campus).first()
    paid_sources = exclude_test_orders(StaffIncentiveLine.objects.all(), 'group').filter(
        statement__user=user, statement__campus=campus, statement__status='paid',
        statement__month__lt=month, line_type='earning',
    ).select_related('statement', 'group').order_by('pk')
    if not rule and not paid_sources.exists():
        raise ValueError('請先設定這位員工在此校區的獎金比例')
    percent = rule.completed_order_percent if rule and rule.is_active else Decimal(0)
    if not percent.is_finite() or not 0 <= percent <= 100:
        raise ValueError('獎金比例須為0～100%，請先修正原設定')
    statement, _ = StaffIncentiveStatement.all_objects.select_for_update().get_or_create(user=user, campus=campus, month=month,
        defaults={'user_name': user.get_full_name() or user.username, 'campus_name': campus.name})
    if statement.is_deleted:
        raise ValueError('此月份已有封存員工獎金，須先由平台管理者還原該批次')
    if statement.status != 'draft':
        raise ValueError('已確認或已記錄發放的員工獎金不能重新計算')
    next_month = _next_month(month)
    salary_amount, salary_snapshot = _monthly_salary(rule, month, next_month)
    if salary_amount and StaffIncentiveStatement.objects.filter(
        user=user, campus__client_id=campus.client_id, month=month, monthly_salary_amount__gt=0,
    ).exclude(pk=statement.pk).exists():
        raise ValueError('此員工的固定月薪已列入同月份的其他校區月結，請先核對該筆月結')
    statement.lines.all().delete()
    statement.monthly_salary_amount = salary_amount
    statement.monthly_salary_snapshot = salary_snapshot
    statement.percent = percent
    statement.user_name = user.get_full_name() or user.username
    statement.campus_name = campus.name
    statement.revenue = statement.earned_amount = statement.refund_deduction = 0
    if rule and rule.is_active and user.is_active and campus.is_active:
        groups = exclude_test_orders(ReservationGroup.objects.live()).filter(client_id=campus.client_id, campus=campus).annotate(
            completion_date=Max('reservations__bookings__date',
                                filter=Booking.live_filter('reservations__bookings') & ~Q(reservations__status__in=('cancelled', 'deleted'))),
        ).filter(completion_date__gte=month, completion_date__lt=next_month).order_by('pk')
        for group in prefetch_order_activity(groups):
            reservations = [item for item in group.reservations.all() if item.status not in ('cancelled', 'deleted')]
            payment = max(group.payments.all(), key=lambda item: (item.created_at, item.pk), default=None)
            if not reservations or any(item.status != 'completed' or not item.bookings.all() for item in reservations):
                continue
            if not payment or payment.status != 'paid':
                continue
            key = f'earning:{user.pk}:{group.pk}'
            previous = StaffIncentiveLine.all_objects.filter(group=group,
                statement__user=user, line_type='earning').select_related('statement').first()
            if previous:
                if not previous.is_deleted and not previous.statement.is_deleted and previous.statement.status == 'draft':
                    raise ValueError(f'訂單 {group.order_number} 已在其他月份草稿，請先重算原月份')
                continue
            base = sum(item.payment_amount for item in reservations)
            statement.revenue += base
            # Allocate integer rounding across orders so lines sum to monthly revenue × rate.
            cumulative = _money(Decimal(statement.revenue) * percent / 100)
            amount = cumulative - statement.earned_amount
            statement.earned_amount = cumulative
            StaffIncentiveLine.objects.create(statement=statement, group=group, entry_key=key,
                line_type='earning', order_number=group.order_number, event_date=group.completion_date,
                base_amount=base, percent=percent, amount=amount)
    for source in paid_sources:
        previous = source.refund_lines.exclude(statement=statement).aggregate(amount=Sum('amount'), base=Sum('base_amount'))
        remaining_amount = max(source.amount + (previous['amount'] or 0), 0)
        remaining_base = max(source.base_amount - (previous['base'] or 0), 0)
        for cancellation in CancellationRequest.objects.filter(group=source.group, status='refunded').order_by('reviewed_at', 'pk'):
            if cancellation.reviewed_at is None:
                raise ValueError(f'訂單 {source.order_number} 的退款缺少完成日期，請先核對退款紀錄')
            refunded_day = timezone.localtime(cancellation.reviewed_at).date()
            if _next_month(refunded_day.replace(day=1)) > month:
                continue
            key = f'refund:{source.pk}:{cancellation.pk}'
            if StaffIncentiveLine.all_objects.filter(entry_key=key).exists():
                continue
            base = min(cancellation.refund_amount, remaining_base)
            if not base:
                continue
            # Round the cumulative refunded base, not each small refund separately.
            # Keep zero-valued lines so later months retain that refunded base.
            cumulative_base = source.base_amount - remaining_base + base
            deducted_amount = source.amount - remaining_amount
            # A full refund also recovers any cent allocated by monthly rounding.
            target_amount = (source.amount if cumulative_base == source.base_amount else
                _money(Decimal(cumulative_base) * source.percent / 100))
            amount = max(min(target_amount - deducted_amount, remaining_amount), 0)
            StaffIncentiveLine.objects.create(statement=statement, group=source.group, cancellation=cancellation,
                source_line=source, entry_key=key, line_type='refund', order_number=source.order_number,
                event_date=refunded_day, base_amount=base, percent=source.percent, amount=-amount)
            remaining_base -= base
            remaining_amount -= amount
            statement.refund_deduction += amount
    return _totals(statement)


@transaction.atomic
def confirm_staff_incentive(statement, *, actor, expected_updated_at=None):
    Client.objects.select_for_update().get(pk=statement.campus.client_id)
    statement = _lock_statement(statement, actor)
    if statement.status in ('confirmed', 'paid'):
        return statement
    if expected_updated_at is not None and statement.updated_at != expected_updated_at:
        raise ValueError('這張月結已被更新，請重新載入並核對最新金額後再確認')
    if statement.lines.filter(group__is_test=True).exists():
        raise ValueError('獎金草稿含測試訂單，請先重新計算員工獎金再確認')
    if _next_month(statement.month) > timezone.localdate():
        raise ValueError('請等結算月份結束後再確認')
    if not (statement.monthly_salary_amount or statement.adjustment or statement.lines.exists()):
        raise ValueError('沒有固定月薪、獎金或扣回明細，不能確認空白結算')
    statement.status = 'confirmed'
    statement.confirmed_at = timezone.now()
    statement.confirmed_by = actor
    statement.save(update_fields=['status', 'confirmed_at', 'confirmed_by', 'updated_at'])
    return statement


@transaction.atomic
def mark_staff_incentive_paid(statement, *, actor, expected_updated_at=None):
    statement = _lock_statement(statement, actor)
    if statement.status == 'paid':
        return statement
    if expected_updated_at is not None and statement.updated_at != expected_updated_at:
        raise ValueError('這張月結已被更新，請重新載入並核對最新狀態後再記錄發放')
    if statement.status != 'confirmed':
        raise ValueError('請先確認員工獎金，再記錄發放；系統不會實際轉帳')
    statement.status = 'paid'
    statement.paid_at = timezone.now()
    statement.paid_by = actor
    statement.save(update_fields=['status', 'paid_at', 'paid_by', 'updated_at'])
    return statement


@transaction.atomic
def adjust_staff_incentive(statement, *, amount, note):
    statement = _lock_statement(statement)
    if statement.status != 'draft':
        raise ValueError('只有草稿可以人工調整')
    if type(amount) is not int or not -2147483648 <= amount <= 2147483647:
        raise ValueError('人工調整金額請填有效整數')
    if not isinstance(note, str) or not note.strip() or len(note.strip()) > 300:
        raise ValueError('請填寫300字內的人工調整原因')
    statement.adjustment = amount
    statement.adjustment_note = note.strip()
    return _totals(statement)


@transaction.atomic
def delete_staff_incentive_draft(statement, actor):
    from Client.models import Client
    from booking.order_archive import archive_statement_draft

    tenant = Client.objects.select_for_update().get(pk=statement.campus.client_id)
    statement = _lock_statement(statement)
    if statement.status != 'draft':
        raise ValueError('只能刪除草稿；已確認或已記錄發放的員工獎金須保留')
    archive_statement_draft(tenant, actor, statement)
