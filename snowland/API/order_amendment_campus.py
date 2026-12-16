"""Moving a course group to a resort of another campus in the same tenant."""
from types import SimpleNamespace

from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from Resorts.models import Campus, Resorts
from booking.operations import resolve_payment_account
from .admin_permissions import user_has_admin_permission
from .manual_notifications import NotificationConflict

PRICE_MODES = ('recalculate', 'original', 'manual')
BOOKING_CAMPUSES = ('target', 'source')
ONE_GROUP_AT_A_TIME = '同一時段的多個課程組不能一起跨校區換雪場，請一組一組改'
OTHER_GROUPS_REMAIN = '其他課程組仍在原校區，請改選留在原校區或一起移'


def accessible_campus_ids(actor, tenant):
    """Campuses inside the actor's `order_edit` authority. The console's campus filter does not narrow it."""
    from .admin_views import _campus_scope_for_user

    if not user_has_admin_permission(actor, 'order_edit', tenant):
        return set()
    return set(_campus_scope_for_user(actor, tenant)[0].values_list('pk', flat=True))


def cross_campus_targets(group, reservation, actor):
    """(campus, resort) pairs outside the order's campus that the actor may move this group to."""
    accessible = accessible_campus_ids(actor, group.client)
    if group.campus_id not in accessible:
        return []
    own = Resorts.objects.filter(campuses=group.campus_id).values('pk')
    return [
        (campus, resort)
        for campus in Campus.objects.filter(client_id=group.client_id, is_active=True, pk__in=accessible)
        .exclude(pk=group.campus_id).order_by('name', 'pk')
        for resort in campus.resorts.filter(client_id=group.client_id).exclude(pk__in=own)
        .exclude(pk=reservation.resort_id).order_by('display_name', 'pk')
    ]


def holds_teaching_campus(group, reservation, actor):
    """A lesson an earlier cross-campus move left at another campus can be moved again only with that campus's authority."""
    from booking.lesson_campus import lesson_campus_id

    teaching = lesson_campus_id(group, reservation.resort_id, reservation.pk)
    return teaching == group.campus_id or teaching in accessible_campus_ids(actor, group.client)


def require_teaching_campus(group, reservation, actor):
    if not holds_teaching_campus(group, reservation, actor):
        raise PermissionDenied('這堂課目前在其他校區授課，更換雪場需要該校區的「修改與排課」授權')


def resolve_cross_target(group, change, actor):
    choice = change.get('cross_campus')
    if not choice:
        raise serializers.ValidationError({
            'changes': '目標雪場不屬於原校區。跨校區換場須選擇目標校區、價格方式及記帳方式。',
        })
    if not {group.campus_id, choice['campus_id']} <= accessible_campus_ids(actor, group.client):
        raise PermissionDenied('跨校區換場需要原校區與目標校區都有「修改與排課」授權')
    campus = Campus.objects.filter(
        pk=choice['campus_id'], client_id=group.client_id, is_active=True,
    ).exclude(pk=group.campus_id).first()
    resort = campus and campus.resorts.filter(pk=change['resort_id'], client_id=group.client_id).exclude(
        pk__in=Resorts.objects.filter(campuses=group.campus_id).values('pk'),
    ).first()
    if not resort:
        raise serializers.ValidationError({'changes': '目標雪場須由所選的其他校區開放'})
    return campus, resort


def ledger_group(group, campus):
    """The order as payment-account lookup should see it once it belongs to `campus`."""
    return SimpleNamespace(client=group.client, client_id=group.client_id, campus=campus, campus_id=campus.pk,
                           currency_snapshot=group.currency_snapshot, reservations=group.reservations)


def check_target_collection(group, campus, resort_ids):
    """The first version never converts currency or switches a frozen foreign account.

    `resort_ids` are the billing resorts of the whole order after the move, the same list confirmation uses.
    """
    snapshot = group.currency_snapshot or {}
    currency = snapshot.get('currency', 'TWD')
    account = resolve_payment_account(ledger_group(group, campus), currency=currency, resort_ids=resort_ids)
    if account is None:
        raise NotificationConflict(
            f'收款校區「{campus.name}」沒有可用的 {currency} 收款帳戶，與原單幣別的收款設定不同。'
            '系統不會自動換幣，請先設定收款帳戶或由行政另行處理。')
    frozen = (snapshot.get('bank_info') or {}).get('bank_account_number')
    if frozen and frozen != account.account_number:
        raise NotificationConflict(
            f'原單 {currency} 收款帳戶與收款校區「{campus.name}」的收款設定不同。'
            '系統不會自動換幣或換帳戶，請由行政另行處理。')


def check_one_overlapping_group_moves(items):
    """Course groups whose lessons overlap in time may not move across campuses in the same amendment.

    Each group is checked against the coaches of its own campus pool, which cannot see a sibling group
    leaving at the same time; moving them one by one makes the second check see the first.
    """
    moving = [
        [(course['date'], course['start_time'], course['end_time']) for course in item['courses']]
        for item in items if item['resort_change'] and item['resort_change'].get('cross_campus')
    ]
    for index, first in enumerate(moving):
        for second in moving[index + 1:]:
            if any(a[0] == b[0] and a[1] < b[2] and b[1] < a[2] for a in first for b in second):
                raise serializers.ValidationError({'changes': ONE_GROUP_AT_A_TIME})


def booking_campus_target(items):
    """The campus the order moves to, or None when it stays. Cross-campus choices must agree."""
    choices = [item['resort_change']['cross_campus'] for item in items
               if item['resort_change'] and item['resort_change'].get('cross_campus')]
    targets = {row['target_campus_id'] for row in choices if row['booking_campus'] == 'target'}
    if not targets:
        return None
    if len(targets) > 1 or any(row['booking_campus'] != 'target' for row in choices):
        raise serializers.ValidationError({'changes': '同一次修改的記帳方式與目標校區必須一致'})
    return Campus.objects.get(pk=targets.pop())


def check_remaining_groups(campus, reservations, destinations):
    """Booking the order to `campus` requires every active course group to be taught there."""
    resort_ids = {
        destinations.get(pk, row.resort_id)
        for pk, row in reservations.items() if row.status not in {'cancelled', 'deleted'}
    }
    if not resort_ids <= set(campus.resorts.values_list('pk', flat=True)):
        raise serializers.ValidationError({'changes': OTHER_GROUPS_REMAIN})


def apply_billing_resort(reservation, move):
    """Revenue attribution of a cross-campus move, stored in Reservation.billing_resort (same meaning as #237).

    `billing_resort_key` is billing_resort once `billing_resort_fixed`, else the resort itself.
    Staying on the source campus pins the resort the course was sold under (an earlier correction's pin is kept).
    Booking to the target campus records the new resort and releases any earlier pin, so later resort changes
    inside that campus keep the revenue and top-up account on the resort actually used.
    """
    cross = (move or {}).get('cross_campus')
    if not cross:
        return
    if cross['booking_campus'] == 'source':
        if not reservation.billing_resort_fixed:
            reservation.billing_resort_id = move['previous_id']
            reservation.billing_resort_fixed = True
    else:
        reservation.billing_resort_id = move['new_id']
        reservation.billing_resort_fixed = False


def apply_lesson_campus(reservation, move):
    """The course group is taught by the target campus after a cross-campus move; any other move clears it."""
    if move:
        cross = move.get('cross_campus')
        reservation.lesson_campus_id = cross['target_campus_id'] if cross else None


def collection_resort_ids(reservations, items):
    """Billing resorts of every active course group once `items` are applied: where payment accounts are looked up."""
    moves = {item['reservation_id']: item['resort_change'] for item in items if item['resort_change']}
    ids = []
    for pk, row in reservations.items():
        if row.status in {'cancelled', 'deleted'}:
            continue
        move = moves.get(pk)
        probe = SimpleNamespace(resort_id=move['new_id'] if move else row.resort_id,
                                billing_resort_id=row.billing_resort_id, billing_resort_fixed=row.billing_resort_fixed)
        apply_billing_resort(probe, move)
        key = probe.billing_resort_id if probe.billing_resort_fixed else probe.resort_id
        if key:
            ids.append(key)
    return ids


def collection_bank_block(account):
    """Why top-up details cannot be written from this account ('' when complete); same check in preview and confirm."""
    if not account or not all(getattr(account, key) for key in ('bank_name', 'account_number', 'account_holder')):
        return '補款前請先在後台設定此校區可用的銀行、帳號及戶名'
    return ''


def audit_records(items, changes, actor, recorded_at):
    reasons = {change['reservation_id']: (change.get('cross_campus') or {}).get('manual_reason', '')
               for change in changes}
    records = []
    for item in items:
        move = item['resort_change']
        if not move or not move.get('cross_campus'):
            continue
        records.append({
            **move['cross_campus'], 'reservation_id': item['reservation_id'],
            'source_resort_id': move['previous_id'], 'source_resort_name': move['previous_name'],
            'target_resort_id': move['new_id'], 'target_resort_name': move['new_name'],
            'billing_resort_id': move['previous_id'] if move['cross_campus']['booking_campus'] == 'source' else move['new_id'],
            'manual_reason': reasons.get(item['reservation_id'], ''),
            'previous_amount': item['previous_amount'], 'new_amount': item['new_amount'],
            'actor_id': actor.pk, 'recorded_at': recorded_at,
        })
    return records
