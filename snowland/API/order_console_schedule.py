"""「儲存並 AI 排課」的共用流程。

單筆訂單編輯（OrderAdminViewSet.update action='schedule'）與批次改回自動排課共用同一段程式：
放開指定的堂次 → 依 console_schedule_choices 選出可排的堂次 → 跑一次 solver。
任何不成功的情況都在這裡回復本次變更，呼叫端只需依 outcome 回應。
"""
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q

from booking.models import Reservation
from booking.operations import record_order_revision, sync_group_payment_window, sync_pending_assessment_coach
from booking.scheduling_metrics import Source as SchedulingSource, measure_scheduling

from .order_scheduling import console_schedule_choices, console_schedule_failure

ASSIGNED_STATUSES = ('auto_assigned', 'manually_assigned', 'pending_coach_confirmation')


@dataclass
class ConsoleScheduleResult:
    # scheduled：已排並寫入修改紀錄；not_eligible：修改的堂次不符合自動排課資格；
    # failed：solver 找不到解；unassigned：solver 回報成功但修改的堂次仍沒有教練（僅 require_assigned）。
    outcome: str
    reservations: list = field(default_factory=list)
    failure: dict | None = None


def run_console_schedule(group, coach_changes, *, tenant_id, user, reason, edited_ids=(),
                         apply_changes=None, before_revision=None, require_assigned=False,
                         retry_saved_designation=False):
    """在自己的 savepoint 內完成排課；非 scheduled 的結果都已回復本次變更。"""
    from booking.scheduler import assign_coachs
    from .split_coach_substitution import settle_waiting_substitution_notices

    edited_ids = {change['reservation'].pk for change in coach_changes} | set(edited_ids)
    with transaction.atomic():
        if apply_changes:
            apply_changes()
        for change in coach_changes:
            reservation = change['reservation']
            reservation.preferred_coach_id = change['new_coach_id']
            reservation.is_preferred_coach = bool(reservation.preferred_coach_id)
            reservation.status = 'created'
            reservation.assignment_unpublished_until = None
            # A changed assignment is released before checking retry eligibility.
            reservation.bookings.live().update(is_scheduled=False)
            reservation.save(update_fields=[
                'preferred_coach', 'is_preferred_coach', 'status', 'assignment_unpublished_until',
            ])

        reservations_to_assign = list(
            console_schedule_choices(group, edited_ids=edited_ids, retry_saved_designation=retry_saved_designation)
            .select_related('preferred_coach', 'resort', 'course_type', 'course_template')
        )
        selected_ids = [reservation.pk for reservation in reservations_to_assign]
        if group.reservations.live().filter(pk__in=edited_ids, status='created').exclude(pk__in=selected_ids).exists():
            transaction.set_rollback(True)
            return ConsoleScheduleResult('not_eligible')
        retry_ids = [reservation.pk for reservation in reservations_to_assign if reservation.status != 'created']
        if retry_ids:
            Reservation.objects.live().filter(pk__in=retry_ids).update(status='created')
            for reservation in reservations_to_assign:
                reservation.status = 'created'
        if reservations_to_assign:
            ok, schedule_report = measure_scheduling(
                tenant_id, SchedulingSource.CONSOLE, assign_coachs,
                reservations_to_assign=reservations_to_assign,
            )
            if not ok:
                failure = console_schedule_failure(reservations_to_assign, schedule_report)
                transaction.set_rollback(True)
                return ConsoleScheduleResult('failed', reservations_to_assign, failure)
        if require_assigned and Reservation.objects.live().filter(pk__in=edited_ids).filter(
            Q(preferred_coach__isnull=True) | ~Q(status__in=ASSIGNED_STATUSES),
        ).exists():
            transaction.set_rollback(True)
            return ConsoleScheduleResult('unassigned', reservations_to_assign)
        for reservation in group.reservations.live().filter(pk__in=selected_ids):
            sync_pending_assessment_coach(reservation)
        if before_revision:
            before_revision()
        for change in coach_changes:
            reservation = Reservation.objects.live().get(pk=change['reservation'].pk)
            if reservation.is_preferred_coach:
                reservation.is_preferred_coach = False
                if reservation.status == 'auto_assigned':
                    reservation.status = 'manually_assigned'
                reservation.assignment_unpublished_until = None
                reservation.save(update_fields=['is_preferred_coach', 'status', 'assignment_unpublished_until'])
        if reservations_to_assign:
            sync_group_payment_window(group)
        settle_waiting_substitution_notices(group)
        record_order_revision(group, user=user, change_type='modify', reason=reason)
    return ConsoleScheduleResult('scheduled', reservations_to_assign)
