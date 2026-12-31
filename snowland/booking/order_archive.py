import hashlib
import json
from dataclasses import dataclass

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from Coach.models import Coach, PayrollLine, PayrollStatement, StaffIncentiveLine, StaffIncentiveStatement
from Coach.vehicle_models import VehicleCharge, VehicleDeduction, VehicleExpense, VehicleTrip
from Resorts.models import Campus

from .course_cache import clear_course_data_cache
from .discount_usage import rebuild_discount_usage
from .loyalty import rebuild_tenant_loyalty
from .models import (
    Booking, CancellationRequest, CourseEvaluation, MemberCourseDocumentRevision, MemberDetail,
    MemberLoyaltyEntry, NotificationDelivery, OrderImportBatch, OrderAmendment, OrderAmendmentEvent, OrderLoyalty,
    OrderRevision, ParticipantInvitation, Payment, Reservation, ReservationGroup, SharedCourseClass,
    TenantOrderArchiveBatch,
)

from .scheduler import manual_assignment_occupancy


class ArchiveError(ValueError):
    pass


@dataclass(frozen=True)
class TenantLink:
    lookup: str
    optional: str = ''

    def condition(self, tenant):
        match = Q(**{self.lookup: tenant.pk})
        if self.optional:
            match |= Q(**{f'{self.optional}__isnull': True})
        return match


@dataclass(frozen=True)
class Scope:
    model: type
    owner: str
    links: tuple = ()
    valid_relationship: Q = Q()

    @property
    def label(self):
        return self.model._meta.label

    def rows(self):
        return self.model.all_objects.order_by('pk')

    def tenant_rows(self, tenant):
        return self.rows().filter(**{self.owner: tenant.pk})

    def valid_rows(self, tenant):
        rows = self.tenant_rows(tenant).filter(
            self.valid_relationship, *(link.condition(tenant) for link in self.links),
        )
        if self.model is VehicleTrip:
            rows = rows.exclude(participants__in=Coach._base_manager.exclude(client=tenant))
        return rows

    def inbound_conflicts(self, tenant):
        """Rows reached through the tenant's secondary links with a different owner."""
        if not self.links:
            return self.rows().none()
        related = Q()
        for link in self.links:
            related |= Q(**{link.lookup: tenant.pk})
        rows = self.rows().filter(related).exclude(**{self.owner: tenant.pk})
        if self.model in (ReservationGroup, NotificationDelivery):
            rows = rows.filter(**{f'{self.owner}__isnull': False})
        return rows


SCOPES = (
    Scope(ReservationGroup, 'client_id', (
        TenantLink('campus__client_id', 'campus_id'),
        TenantLink('newebpay_merchant__client_id', 'newebpay_merchant_id'),
    )),
    Scope(SharedCourseClass, 'client_id', (
        TenantLink('campus__client_id'), TenantLink('resort__client_id'),
        TenantLink('template__course_type__category__client_id'),
    )),
    Scope(PayrollStatement, 'campus__client_id', (TenantLink('coach__client_id'),)),
    Scope(StaffIncentiveStatement, 'campus__client_id'),
    Scope(VehicleTrip, 'campus__client_id', (
        TenantLink('driver__client_id'), TenantLink('vehicle__campus__client_id', 'vehicle_id'),
        TenantLink('resort__client_id', 'resort_id'),
    )),
    Scope(Reservation, 'group__client_id', (
        TenantLink('shared_course_class__client_id', 'shared_course_class_id'),
        TenantLink('resort__client_id', 'resort_id'),
        TenantLink('billing_resort__client_id', 'billing_resort_id'),
        TenantLink('preferred_coach__client_id', 'preferred_coach_id'),
    )),
    Scope(Booking, 'reservation__group__client_id'),
    Scope(MemberDetail, 'reservation__group__client_id'),
    Scope(Payment, 'reservation_group__client_id', (TenantLink('payment_account__client_id', 'payment_account_id'),)),
    Scope(CancellationRequest, 'group__client_id'),
    Scope(OrderRevision, 'group__client_id'),
    Scope(OrderAmendment, 'group__client_id', (TenantLink('revision__group__client_id'),),
          Q(revision__group_id=F('group_id'))),
    Scope(OrderAmendmentEvent, 'amendment__group__client_id'),
    Scope(MemberCourseDocumentRevision, 'member__reservation__group__client_id',
          (TenantLink('revision__group__client_id'),), Q(revision__group_id=F('member__reservation__group_id'))),
    Scope(ParticipantInvitation, 'member__reservation__group__client_id'),
    Scope(NotificationDelivery, 'group__client_id', (TenantLink('template__client_id'),)),
    Scope(OrderLoyalty, 'group__client_id', (
        TenantLink('account__client_id'), TenantLink('referrer__client_id', 'referrer_id'),
    )),
    Scope(MemberLoyaltyEntry, 'order__group__client_id', (TenantLink('account__client_id'),),
          Q(account_id=F('order__account_id')) | Q(account_id=F('order__referrer_id'))),
    Scope(CourseEvaluation, 'booking__reservation__group__client_id', (
        TenantLink('member__reservation__group__client_id'), TenantLink('coach__client_id', 'coach_id'),
    ), Q(member__reservation_id=F('booking__reservation_id'))),
    Scope(PayrollLine, 'statement__campus__client_id',
          (TenantLink('booking__reservation__group__client_id', 'booking_id'),)),
    Scope(StaffIncentiveLine, 'statement__campus__client_id', (
        TenantLink('group__client_id'), TenantLink('cancellation__group__client_id', 'cancellation_id'),
        TenantLink('source_line__statement__campus__client_id', 'source_line_id'),
    ), Q(cancellation_id=None) | Q(cancellation__group_id=F('group_id'))),
    Scope(VehicleExpense, 'trip__campus__client_id'),
    Scope(VehicleCharge, 'trip__campus__client_id', (TenantLink('coach__client_id'),)),
    Scope(VehicleDeduction, 'charge__trip__campus__client_id', (TenantLink('statement__campus__client_id'),)),
)


@dataclass
class ArchivePlan:
    targets: dict
    counts: dict
    digest: str


def successful_import_ids(batch):
    return {
        result['order_id'] for result in batch.commit_results.values()
        if result.get('status') == 'created' and result.get('photo_mode') != 'attach'
        and type(result.get('order_id')) is int
    }


def archive_order_ids(tenant, order_ids=None, import_batch=None):
    if bool(order_ids) == bool(import_batch):
        raise ArchiveError('請指定非空的 --order-ids 或一個 --import-batch')
    if import_batch:
        if type(import_batch) is not int or import_batch <= 0:
            raise ArchiveError('--import-batch 需要正整數 ID')
        batch = OrderImportBatch.objects.filter(client=tenant, pk=import_batch).first()
        if not batch:
            raise ArchiveError('找不到此租戶的匯入批次')
        order_ids = successful_import_ids(batch)
    if not order_ids:
        raise ArchiveError('白名單沒有符合條件的訂單')
    if any(type(pk) is not int or pk <= 0 for pk in order_ids) or len(set(order_ids)) != len(order_ids):
        raise ArchiveError('--order-ids 需要不重複的正整數 ID')
    return sorted(set(order_ids))


def confirm_import_evidence(tenant, groups, *, include_archived=False):
    """Validate the whitelist and return its original source order numbers."""
    ids = [group.pk for group in groups]
    revisions = OrderRevision.all_objects.filter(group_id__in=ids, change_type='create')
    payments = Payment.all_objects.filter(reservation_group__client=tenant, reservation_group__is_test=False)
    receipt_scope = Q(reservation_group_id__in=ids)
    if include_archived:
        receipt_scope |= Q(DataJSON__import_original_receipt__group_id__in=ids)
    else:
        revisions = revisions.live()
        payments = payments.live()
    payments = payments.filter(receipt_scope, DataJSON__import_source__in=('內部導入', '2627_訂單清單表_匯入系統'))
    original_payments = {}
    legacy = {group.pk: group.order_number for group in groups if group.marketing_source_detail == '既有訂單匯入'}
    verified = {}
    for group_id, source in payments.values_list('reservation_group_id', 'DataJSON'):
        source_number = source.get('source_order_number')
        if not isinstance(source_number, str) or not source_number:
            continue
        history = source.get('import_original_receipt') or {}
        origin = history.get('group_id')
        if not include_archived or origin not in (source.get('import_predecessor_ids') or []):
            origin = None
        if source.get('import_source') == '2627_訂單清單表_匯入系統':
            for owner_id in (group_id, origin):
                if legacy.get(owner_id) == source_number:
                    verified[owner_id] = source_number
        elif source.get('import_source') == '內部導入':
            batch_id = source.get('import_batch_id')
            if type(batch_id) is int and source.get('import_fingerprint'):
                original_payments[group_id, batch_id] = source_number
            if origin in ids and type(history.get('batch_id')) is int and history.get('fingerprint'):
                original_payments[origin, history['batch_id']] = source_number
    batches = {}
    for revision in revisions:
        snapshot = revision.snapshot
        batch_id = snapshot.get('import_batch_id')
        if type(batch_id) is not int or not revision.reason.startswith('內部導入'):
            continue
        if batch_id not in batches:
            batch = OrderImportBatch.objects.filter(client=tenant, pk=batch_id).first()
            batches[batch_id] = successful_import_ids(batch) if batch else set()
        source_number = original_payments.get((revision.group_id, batch_id))
        has_inherited_receipt = bool(snapshot.get('import_source_order_number') and snapshot.get('import_payment_id')
                                     and snapshot.get('import_predecessor_ids'))
        if revision.group_id in batches[batch_id] and (source_number or has_inherited_receipt):
            verified[revision.group_id] = source_number or snapshot['import_source_order_number']
    missing = sorted(set(ids) - verified.keys())
    if missing:
        raise ArchiveError(f'缺少成功新建的匯入證據：{missing}')
    return verified


def archive_scope_rows(scope, ids, shared_ids, campus_ids):
    model = scope.model
    if model is ReservationGroup:
        condition = Q(pk__in=ids)
    elif model is SharedCourseClass:
        condition = Q(pk__in=shared_ids)
    elif model is PayrollLine:
        condition = Q(booking__reservation__group_id__in=ids)
    elif model is StaffIncentiveLine:
        condition = Q(group_id__in=ids)
    elif model is OrderAmendment:
        # Inspect both directions of the ownership link. A revision referenced
        # by another order's amendment cannot be archived on its own.
        condition = Q(group_id__in=ids) | Q(revision__group_id__in=ids)
    elif model in (PayrollStatement, StaffIncentiveStatement):
        relation = 'lines__booking__reservation' if model is PayrollStatement else 'lines'
        condition = Q(**{f'{relation}__group_id__in': ids})
    elif model in (VehicleTrip, VehicleExpense, VehicleCharge, VehicleDeduction):
        relation = {VehicleTrip: '', VehicleExpense: 'trip__', VehicleCharge: 'trip__',
                    VehicleDeduction: 'charge__trip__'}[model]
        condition = Q(**{f'{relation}campus_id__in': campus_ids, f'{relation}purpose': 'lesson'})
    else:
        parent = scope.owner.removesuffix('__client_id')
        condition = Q(**{f'{parent}_id__in': ids})
    return scope.rows().filter(condition).distinct()


def build_archive_plan(tenant, order_ids=None, *, import_batch=None):
    ids = archive_order_ids(tenant, order_ids, import_batch)
    groups = list(ReservationGroup.objects.live().filter(pk__in=ids, client=tenant, is_test=False))
    missing = sorted(set(ids) - {group.pk for group in groups})
    if missing:
        raise ArchiveError(f'訂單不存在、跨租戶、已封存或屬於測試資料：{missing}')
    confirm_import_evidence(tenant, groups)
    reservations = Reservation.objects.live().filter(group_id__in=ids)
    shared_ids = reservations.exclude(shared_course_class_id=None).values('shared_course_class_id')
    survivors = Reservation.objects.live().exclude(group_id__in=ids).exclude(
        status__in=['cancelled', 'deleted'],
    ).exclude(shared_course_class_id=None)
    campus_ids = {group.campus_id for group in groups if group.campus_id is not None}

    targets = {}
    counts = {}
    memberships = {}
    for scope in SCOPES:
        scoped = archive_scope_rows(scope, ids, shared_ids, campus_ids)
        valid = scope.valid_rows(tenant).filter(pk__in=scoped.values('pk'))
        flags = list(scoped.values_list('pk', 'is_deleted'))
        protected = {}
        # Archive financial rows by their own flags, including events hidden by
        # a parent that was already archived separately.
        pending = (valid.filter(is_deleted=False) if scope.model in (OrderAmendment, OrderAmendmentEvent)
                   else valid.live())
        if scope.model is SharedCourseClass:
            protected['school_class'] = list(pending.filter(opening_mode='school').values_list('pk', flat=True))
            protected['outside_reservations'] = list(pending.filter(
                pk__in=survivors.values('shared_course_class_id'),
            ).values_list('pk', flat=True))
        elif scope.model is StaffIncentiveLine:
            shared_lines = StaffIncentiveLine.objects.live().exclude(group_id__in=ids).exclude(source_line_id=None)
            protected['outside_incentive_lines'] = list(pending.filter(
                pk__in=shared_lines.values('source_line_id'),
            ).values_list('pk', flat=True))
        elif scope.model is OrderAmendment:
            protected['amendment_ownership_conflict'] = list(scoped.exclude(
                group_id=F('revision__group_id'),
            ).values_list('pk', flat=True))
        elif scope.model in (PayrollStatement, StaffIncentiveStatement):
            protected['financial_statement'] = list(pending.values_list('pk', flat=True))
        elif scope.model in (VehicleTrip, VehicleExpense, VehicleCharge, VehicleDeduction):
            # There is no order FK. Even a matching campus/date/coach does not prove ownership.
            protected['trip_ownership_unproven'] = list(pending.values_list('pk', flat=True))
        pending = pending.exclude(pk__in={pk for rows in protected.values() for pk in rows})
        target_ids = list(pending.values_list('pk', flat=True).distinct())
        targets[scope.label] = target_ids
        inflight = 0
        if scope.model is Payment:
            inflight = pending.filter(Q(status='pending') | Q(status='unpaid', reservation_group__newebpay_form_issued=True)).count()
        elif scope.model is NotificationDelivery:
            inflight = pending.filter(status='sending').count()
        counts[scope.label] = {
            'scope_total': len(flags), 'already_deleted': sum(deleted for _, deleted in flags),
            'pending': len(target_ids), 'protected': len({pk for rows in protected.values() for pk in rows}),
            'conflicts': len(flags) - valid.distinct().count(), 'in_flight': inflight,
            **{reason: len(rows) for reason, rows in protected.items()},
        }
        memberships[scope.label] = [flags, protected]
    digest = hashlib.sha256(json.dumps(
        [tenant.pk, tenant.internal_code, ids, targets, counts, memberships],
        sort_keys=True, separators=(',', ':'),
    ).encode()).hexdigest()
    return ArchivePlan(targets, counts, digest)


def lock_archive_scope(tenant):
    # Base rows are locked in a stable order before building the write plan.
    list(Campus.objects.filter(client=tenant).order_by('pk').select_for_update().values_list('pk', flat=True))
    for scope in SCOPES:
        ids = scope.tenant_rows(tenant).order_by().values('pk')
        # A MySQL subquery can lock base rows without introducing locks on its join tables.
        list(scope.rows().filter(pk__in=ids).select_for_update().values_list('pk', flat=True))


def reconcile_archive(tenant):
    rebuild_tenant_loyalty(tenant)
    rebuild_discount_usage(tenant)
    for shared_class in SharedCourseClass.all_objects.live().filter(client=tenant):
        shared_class.refresh_readiness()
    code = tenant.internal_code
    transaction.on_commit(lambda: clear_course_data_cache([code]), robust=True)


def apply_archive(tenant, actor, plan):
    if any(row['conflicts'] or row['in_flight'] for row in plan.counts.values()):
        raise ArchiveError('存在歸戶矛盾或尚未結案的付款／通知，請先核對預覽再執行')
    if not any(plan.targets.values()):
        return None
    batch = mark_archive_rows(tenant, actor, plan.targets, plan.digest)
    reconcile_archive(tenant)
    return batch


def mark_archive_rows(tenant, actor, targets, digest):
    at = timezone.now()
    for scope in reversed(SCOPES):
        ids = targets[scope.label]
        changed = scope.rows().filter(pk__in=ids, is_deleted=False).update(
            is_deleted=True, deleted_at=at, deleted_by=actor,
        )
        if changed != len(ids):
            raise ArchiveError(f'{scope.label} 筆數已變動，請重新預覽')
    return TenantOrderArchiveBatch.objects.create(
        client=tenant, actor=actor, deleted_at=at, plan_digest=digest, targets=targets,
    )


PAYROLL_DRAFT_MODELS = (PayrollStatement, PayrollLine, VehicleDeduction)
ARCHIVE_SCOPE_LABELS = frozenset(scope.label for scope in SCOPES)
PAYROLL_DRAFT_LABELS = frozenset(model._meta.label for model in PAYROLL_DRAFT_MODELS)


def _statement_archive_digest(tenant_id, targets):
    return hashlib.sha256(json.dumps([tenant_id, targets], sort_keys=True).encode()).hexdigest()


def _matches_payroll_draft(batch, statement):
    targets = batch.targets
    if (
        batch.restored_at is not None or not statement.is_deleted or statement.status != 'draft'
        or statement.published_at or statement.confirmed_at or statement.signed_at
        or statement.deleted_at != batch.deleted_at or statement.deleted_by_id != batch.actor_id
        or not isinstance(targets, dict) or targets.keys() != ARCHIVE_SCOPE_LABELS
        or targets[PayrollStatement._meta.label] != [statement.pk]
    ):
        return False
    for label, ids in targets.items():
        if not isinstance(ids, list) or (label not in PAYROLL_DRAFT_LABELS and ids):
            return False
        if any(type(pk) is not int or pk <= 0 for pk in ids) or len(ids) != len(set(ids)):
            return False
    # Order, import and platform-wide archives use a separate plan digest.
    return batch.plan_digest == _statement_archive_digest(batch.client_id, targets)


def payroll_draft_restore_batches(tenant_id, statements, *, lock=False):
    """Return only intact single-statement draft archives, keyed by statement id."""
    statements = {row.pk: row for row in statements if row.is_deleted and row.deleted_at and row.status == 'draft'}
    if not statements:
        return {}
    dates = {row.deleted_at for row in statements.values()}
    batches = TenantOrderArchiveBatch.objects.filter(client_id=tenant_id, deleted_at__in=dates, restored_at=None)
    if lock:
        batches = batches.select_for_update()
    matches, ambiguous = {}, set()
    for batch in batches:
        targets = batch.targets
        ids = targets.get(PayrollStatement._meta.label) if isinstance(targets, dict) else None
        if not isinstance(ids, list) or len(ids) != 1 or type(ids[0]) is not int:
            continue
        statement = statements.get(ids[0])
        if statement is None or not _matches_payroll_draft(batch, statement):
            continue
        if statement.pk in matches:
            ambiguous.add(statement.pk)
        matches[statement.pk] = batch
    for pk in ambiguous:
        del matches[pk]
    if not matches:
        return {}

    flags = Q(is_deleted=False) | Q(is_deleted=True, deleted_at__in=dates)
    for model, links in (
        (PayrollLine, ('booking_id', 'booking__reservation__group__campus_id',
                       'booking__reservation__group__client_id')),
        (VehicleDeduction, ('charge_id', 'charge__trip__campus_id', 'charge__coach_id')),
    ):
        member_ids = {pk: set() for pk in matches}
        invalid = set()
        rows = model.all_objects.filter(flags, statement_id__in=matches).values_list(
            'statement_id', 'pk', 'is_deleted', 'deleted_at', 'deleted_by_id', *links,
        )
        for statement_id, pk, deleted, at, by, related_id, campus_id, owner_id in rows:
            statement, batch = statements[statement_id], matches[statement_id]
            if deleted and (at, by) != (batch.deleted_at, batch.actor_id):
                continue  # An adjustment deleted separately is not part of this archive.
            owner = tenant_id if model is PayrollLine else statement.coach_id
            if not deleted or (related_id and (campus_id, owner_id) != (statement.campus_id, owner)):
                invalid.add(statement_id)
            member_ids[statement_id].add(pk)
        matches = {
            pk: batch for pk, batch in matches.items()
            if pk not in invalid and member_ids[pk] == set(batch.targets[model._meta.label])
        }
    return matches


def archive_statement_draft(tenant, actor, statement):
    """Archive the locked draft and the active rows written by that statement."""
    children = {
        PayrollStatement: (PayrollLine, VehicleDeduction),
        StaffIncentiveStatement: (StaffIncentiveLine,),
    }
    targets = {scope.label: [] for scope in SCOPES}
    targets[statement._meta.label] = [statement.pk]
    for model in children[type(statement)]:
        targets[model._meta.label] = list(model.all_objects.live().filter(
            statement=statement,
        ).order_by('pk').values_list('pk', flat=True))
    return mark_archive_rows(tenant, actor, targets, _statement_archive_digest(tenant.pk, targets))


def archive_failed_order(tenant, actor, group):
    """Keep the records from an unpaid scheduling failure for platform review."""
    targets = {scope.label: [] for scope in SCOPES}
    targets[ReservationGroup._meta.label] = [group.pk]
    for scope in SCOPES:
        if not scope.owner.endswith('group__client_id') or scope.model is StaffIncentiveLine:
            continue
        parent = scope.owner.removesuffix('__client_id')
        related = {f'{parent}_id': group.pk}
        rows = scope.rows().live().filter(**related)
        valid = scope.valid_rows(tenant).live().filter(**related)
        ids = list(valid.values_list('pk', flat=True))
        if len(ids) != rows.count():
            raise ArchiveError(f'{scope.label} 需先確認資料歸戶')
        targets[scope.label] = ids
    digest = hashlib.sha256(json.dumps([tenant.pk, targets], sort_keys=True).encode()).hexdigest()
    return mark_archive_rows(tenant, actor, targets, digest)


def check_restore_conflicts(tenant, targets):
    group_ids = targets[ReservationGroup._meta.label]
    archived_slots = list(Booking.all_objects.filter(
        reservation__group_id__in=group_ids, reservation__preferred_coach_id__isnull=False, is_scheduled=True,
    ).filter(Q(is_deleted=False) | Q(pk__in=targets[Booking._meta.label])).filter(
        Q(reservation__is_deleted=False) | Q(reservation_id__in=targets[Reservation._meta.label]),
    ).exclude(reservation__status__in=['cancelled', 'deleted']).values_list(
        'reservation__preferred_coach_id', 'date', 'start_time', 'end_time',
    ))
    coaches = {coach for coach, _, _, _ in archived_slots}
    list(Coach.objects.select_for_update().filter(client=tenant, pk__in=coaches).order_by('pk'))
    occupied = manual_assignment_occupancy(
        coaches, {day for _, day, _, _ in archived_slots}, hold_client_id=tenant.pk,
    )
    conflicts = set()
    for coach, day, start, end in archived_slots:
        if any(day == other_day and start < other_end and other_start < end
               for _, (other_day, other_start, other_end) in occupied[coach]):
            conflicts.add(f'教練 #{coach} {day} {start:%H:%M}–{end:%H:%M} 撞期')
    revisions = OrderRevision.all_objects.filter(group__client=tenant, change_type='create')
    archived = revisions.filter(group_id__in=group_ids)
    predecessor_ids = set(group_ids)
    for snapshot in archived.values_list('snapshot', flat=True):
        predecessor_ids.update(snapshot.get('import_predecessor_ids') or [])
    paid_groups = Payment.all_objects.filter(
        reservation_group__client=tenant, status__in=['paid', 'refunded', 'pending'],
    ).values('reservation_group_id')
    replacements = revisions.exclude(group_id__in=group_ids).filter(
        Q(OrderRevision.live_filter()) | Q(group_id__in=paid_groups),
    )
    for group_id, snapshot in replacements.values_list('group_id', 'snapshot'):
        if predecessor_ids.intersection(snapshot.get('import_predecessor_ids') or []):
            conflicts.add(f'訂單 #{group_id} 的替代單狀態或付款與還原衝突')
    if conflicts:
        raise ArchiveError('；'.join(sorted(conflicts)))

    _check_payroll_restore_overlap(PayrollStatement.all_objects.filter(pk__in=targets[PayrollStatement._meta.label]))

    # The unconditional keys remain occupied while archived. Validate the
    # business keys explicitly before restoring the corresponding statements.
    for model, fields in (
        (StaffIncentiveStatement, ('user_id', 'campus_id', 'month')),
        (SharedCourseClass, ('client_id', 'campus_id', 'resort_id', 'template_id',
                             'date', 'start_time', 'end_time', 'ability_level', 'language')),
    ):
        archived = model.all_objects.filter(pk__in=targets[model._meta.label])
        for row in archived.values(*fields):
            if model.all_objects.live().filter(**row).exists():
                raise ArchiveError(f'{model._meta.label} 的既有唯一鍵與有效紀錄衝突')


def _check_payroll_restore_overlap(statements):
    for statement in statements:
        if PayrollStatement.all_objects.live().filter(
            coach_id=statement.coach_id, campus_id=statement.campus_id,
            period_start__lte=statement.period_end, period_end__gte=statement.period_start,
        ).exists():
            raise ArchiveError('薪資單的教練、校區及日期與有效期間重疊，無法還原')


def restore_archive(tenant, batch, actor, *, payroll_draft=None):
    if batch.restored_at is not None:
        raise ArchiveError('該批次已還原')
    scopes = SCOPES
    if payroll_draft is not None:
        if not _matches_payroll_draft(batch, payroll_draft) or batch.client_id != tenant.pk:
            raise ArchiveError('不是可從薪資頁還原的單張草稿封存')
        scopes = tuple(scope for scope in SCOPES if scope.label in PAYROLL_DRAFT_LABELS)
    for scope in scopes:
        ids = batch.targets.get(scope.label, [])
        rows = scope.valid_rows(tenant).filter(
            pk__in=ids, is_deleted=True, deleted_at=batch.deleted_at, deleted_by_id=batch.actor_id,
        )
        if payroll_draft is not None and scope.model is not PayrollStatement:
            rows = rows.filter(statement_id=payroll_draft.pk)
        if rows.count() != len(ids):
            if scope.model is Payment:
                # A replacement can reuse the archived receipt. Report that
                # relationship before returning the generic membership error.
                check_restore_conflicts(tenant, batch.targets)
            raise ArchiveError(f'{scope.label} 的歸戶、旗標或批次資料已變動')
    if payroll_draft is None:
        check_restore_conflicts(tenant, batch.targets)
    else:
        _check_payroll_restore_overlap((payroll_draft,))
    for scope in scopes:
        ids = batch.targets[scope.label]
        scope.rows().filter(pk__in=ids).update(is_deleted=False, deleted_at=None, deleted_by=None)
    for scope in scopes:
        ids = batch.targets[scope.label]
        rows = scope.rows().filter(pk__in=ids)
        if payroll_draft is not None and scope.model is PayrollLine:
            # A booked lesson can be removed after archival. Recalculation replaces its derived line.
            rows = rows.filter(is_deleted=False)
        else:
            rows = rows.live()
        if rows.count() != len(ids):
            raise ArchiveError(f'{scope.label} 仍關聯到其他批次的已刪資料')
    if payroll_draft is None:
        reconcile_archive(tenant)
    batch.restored_at = timezone.now()
    batch.restored_by = actor
    batch.save(update_fields=['restored_at', 'restored_by'])
