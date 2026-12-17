from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone
from rest_framework.exceptions import APIException

from .capacity import coach_occupancy_bookings, lock_booking_resources
from .models import Booking, Reservation, ReservationGroup
from .operations import outstanding_amendments, record_order_revision
from .schedule_publication import movable_assignments
from .scheduler import is_conflict

PREVIEW_SECONDS = 300
PREVIEW_SALT = 'staff-booking.auto-yield.v1'
LESSON_ZONE = ZoneInfo('Asia/Tokyo')


class YieldConflict(APIException):
    status_code = 409
    default_detail = '讓位條件已變更，請重新預覽。'
    default_code = 'staff_yield_changed'


def request_slots(slots):
    requests = defaultdict(list)
    for slot, _, coach_id in slots:
        if coach_id:
            requests[coach_id].append((slot.date, slot.start_time, slot.end_time))
    return requests


def conflicting_reservations(requests):
    dates = {day for slots in requests.values() for day, _, _ in slots}
    matches = defaultdict(list)
    for reservation_id, coach_id, day, start, end in coach_occupancy_bookings(requests).filter(
        date__in=dates,
    ).values_list('reservation_id', 'reservation__preferred_coach_id', 'date', 'start_time', 'end_time'):
        if is_conflict(day, start, end, requests[coach_id]):
            matches[reservation_id].append((day, start, end))
    return matches


def lock_affected_orders(tenant, campus, requests, slots):
    # Caller holds the tenant lock, as in checkout and other link mutations.
    ids = conflicting_reservations(requests)
    candidates = Reservation.objects.live().filter(pk__in=ids, group__client=tenant, group__campus=campus)
    groups = candidates.values('group_id')
    list(ReservationGroup.objects.live().select_for_update().filter(
        pk__in=groups,
    ).order_by('pk').values_list('pk', flat=True))
    locked = set(candidates.select_for_update().order_by('pk').values_list('pk', flat=True))
    list(Booking.objects.live().select_for_update().filter(
        reservation_id__in=locked,
    ).order_by('pk').values_list('pk', flat=True))
    lock_booking_resources(template_ids={slot.template.pk for slot, _, _ in slots}, coach_ids=requests)
    if set(conflicting_reservations(requests)) != locked:
        raise YieldConflict()
    return locked


def accept_evidence(reservation, lessons):
    # The unpublished deadline is set only by the scheduler when it first
    # allocates an unpublished auto-assignment. Corroborate it with history.
    if not reservation.assignment_unpublished_until or reservation.preferred_coach.schedule_visibility == 'full':
        return False
    revisions = list(reservation.group.revisions.live().order_by('-version').values_list('snapshot', flat=True))
    latest = None
    for snapshot in revisions:
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('reservations'), list):
            return False
        for row in snapshot['reservations']:
            if not isinstance(row, dict):
                return False
            if row.get('id') != reservation.pk:
                continue
            if row.get('status') == 'pending_coach_confirmation':
                return False
            if latest is None:
                latest = row
    if not latest:
        return False
    # Checkout records the creation snapshot before its first automatic assignment.
    created = latest.get('status') == 'created' and latest.get('coach_id') is None
    auto = latest.get('status') == 'auto_assigned' and latest.get('coach_id') == reservation.preferred_coach_id
    if not (created or auto):
        return False
    snapshot_lessons = latest.get('bookings')
    return isinstance(snapshot_lessons, list) and all(isinstance(row, dict) for row in snapshot_lessons) and {
        (row.get('id'), row.get('date'), row.get('start_time'), row.get('end_time')) for row in snapshot_lessons
    } == {
        (lesson.pk, lesson.date.isoformat(), lesson.start_time.strftime('%H:%M'), lesson.end_time.strftime('%H:%M'))
        for lesson in lessons
    }


def blocked_reason(reservation, lessons, movable_ids, cutoff):
    group = reservation.group
    if reservation.is_preferred_coach:
        return '客人指定的教練不可讓位'
    if reservation.status != 'auto_assigned' or reservation.scheduling_locked or reservation.shared_course_class_id:
        return '僅未鎖定的自動私人排課可讓位'
    if not lessons or any((lesson.date, lesson.start_time) <= (cutoff.date(), cutoff.time()) for lesson in lessons):
        return '整組每一堂都須距開課超過 48 小時'
    if reservation.pk not in movable_ids or not accept_evidence(reservation, lessons):
        return '已通知、可能已接課，或缺少尚未公布的排課證據'
    if (group.is_deleted or group.is_test or group.cancellation_requests.exclude(status='rejected').exists()
            or outstanding_amendments(group).exists() or reservation.requires_support_confirmation):
        return '這組涉及取消、試單、差額或支援排課，請先由行政核對'
    payment = group.latest_live_payment()
    if not payment or payment.status not in ('paid', 'unpaid'):
        return '原付款狀態需要先由行政核對'
    return ''


def preview_conflicts(tenant, campus, requests, *, now=None):
    now = now or timezone.now()
    cutoff = (now + timedelta(hours=48)).astimezone(LESSON_ZONE)
    matches = conflicting_reservations(requests)
    movable = set(movable_assignments(now).filter(pk__in=matches).values_list('pk', flat=True))
    reservations = Reservation.objects.live().filter(pk__in=matches).select_related('group', 'preferred_coach')
    groups = []
    for reservation in reservations.order_by('pk'):
        if reservation.group.client_id != tenant.pk or reservation.group.campus_id != campus.pk:
            groups.append({'can_yield': False, 'reason': '教練另有跨校區或不在權限內的安排'})
            continue
        lessons = list(reservation.bookings.live().order_by('date', 'start_time', 'pk'))
        reason = blocked_reason(reservation, lessons, movable, cutoff)
        groups.append({
            'reservation_id': reservation.pk,
            'order_number': reservation.group.order_number,
            'course_group': reservation.group.reservations.live().filter(pk__lt=reservation.pk).count() + 1,
            'can_yield': not reason,
            'reason': reason or '符合尚未公布的自動課條件，整組回行政待排',
            'lessons': [
                {'date': lesson.date.isoformat(), 'start': lesson.start_time.isoformat(),
                 'end': lesson.end_time.isoformat(), 'id': lesson.pk}
                for lesson in lessons
            ],
        })
    return groups


def yield_signature(tenant, actor, details, groups):
    return {'tenant': tenant.pk, 'actor': actor.pk, 'details': details, 'groups': groups}


def sign_yield_preview(state):
    return signing.dumps(state, salt=PREVIEW_SALT, serializer=YieldJSONSerializer)


def require_yield_preview(token, expected):
    try:
        presented = signing.loads(token, salt=PREVIEW_SALT, max_age=PREVIEW_SECONDS, serializer=YieldJSONSerializer)
    except (signing.BadSignature, TypeError, ValueError) as exc:
        raise YieldConflict('預覽已過期或無效，請重新預覽。') from exc
    if presented != expected:
        raise YieldConflict()


class YieldJSONSerializer(signing.JSONSerializer):
    def dumps(self, obj):
        import json
        return json.dumps(obj, cls=DjangoJSONEncoder, separators=(',', ':')).encode('latin-1')


def move_groups_to_staff(ids, *, actor, link):
    by_order = defaultdict(list)
    for reservation in Reservation.objects.live().filter(pk__in=ids).select_related('group').order_by('pk'):
        by_order[reservation.group].append({
            'reservation_id': reservation.pk, 'coach_id': reservation.preferred_coach_id,
        })
    Reservation.objects.live().filter(pk__in=ids).update(
        preferred_coach=None, status='manual_assignment_needed', assignment_unpublished_until=None,
    )
    Booking.objects.live().filter(reservation_id__in=ids).update(is_scheduled=False)
    for group, previous in by_order.items():
        reason = '員工確認指定教練讓位，原課組回行政待排'
        total = sum(reservation.payment_amount for reservation in group.reservations.live()
                    .exclude(status__in=('deleted', 'cancelled')))
        record_order_revision(
            group, user=actor, reason=reason, previous_total=total,
            displaced_reservation_ids=[item['reservation_id'] for item in previous],
            adjustment_details={'kind': 'staff_auto_yield', 'staff_link_id': link.pk, 'assignments': previous},
        )
        LogEntry.objects.create(
            user=actor, content_type=ContentType.objects.get_for_model(group), object_id=str(group.pk),
            object_repr=group.order_number[:200], action_flag=CHANGE, change_message=reason,
        )
