"""Private slot capacity shared by availability, checkout and payment."""

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict, replace
from datetime import date, datetime, time
from itertools import chain

from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from Client.tenant_settings import booking_capacity_recheck_enabled
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Coursekit.models import CourseSession, CourseTemplate
from Resorts.models import Resorts
from .closures import active_booking_closures, closed_slot_message, matching_booking_closure
from .models import Booking, Payment, Reservation, StaffLinkCapacityHold, StaffLinkCoachHold
from .operations import PAYMENT_RECONCILIATION, PAYMENT_WINDOW_STATUSES
from .staff_link_snapshot import public_staff_cart_snapshot
from .tenant_scope import selected_coach_for_school


PAYMENT_CAPACITY_CODE = 'slot_full_at_payment'
PAYMENT_CAPACITY_MESSAGE = '這個時段剛剛已經額滿，這筆訂單先不收款，我們的客服會與您聯絡協助改期。'
PAID_CAPACITY_REVISION_REASON = '付款後發現時段已滿，需主管跟進'


@dataclass(frozen=True)
class Slot:
    template: CourseTemplate
    date: date
    start_time: time
    end_time: time
    resort_id: int | None = None


@dataclass(frozen=True)
class SlotUnavailable:
    code: str
    message_zh: str
    date: str
    start_time: str
    end_time: str
    template_id: int
    template_name: str
    occupied: int | None
    capacity: int | None
    resort_id: int | None = None

    def as_public_dict(self):
        # resort_id is internal (used to match support-coach slots per resort), not part of the API payload.
        data = asdict(self)
        data.pop('resort_id', None)
        return data


def active_staff_link_holds(*, client_id):
    now = timezone.now()
    campus_resorts = Resorts.objects.filter(pk=OuterRef('resort_id'), campuses=OuterRef('staff_link__campus_id'))
    template_resorts = CourseTemplate.objects.filter(pk=OuterRef('course_template_id')).filter(
        Q(resorts=OuterRef('resort_id'))
        | Q(resorts__isnull=True, pricing_options__is_active=True, pricing_options__resort_id=OuterRef('resort_id')),
    )
    return StaffLinkCapacityHold.objects.filter(
        client_id=client_id, released_at__isnull=True, expires_at__gt=now,
        staff_link__client_id=client_id, staff_link__is_active=True,
        staff_link__used_at__isnull=True, staff_link__expires_at__gt=now,
        staff_link__campus__is_active=True, staff_link__campus__client_id=client_id,
        course_template__is_active=True, course_template__shared_class_enabled=False,
        course_template__course_type__category__client_id=client_id, resort__client_id=client_id,
    ).filter(Exists(campus_resorts), Exists(template_resorts))


def active_staff_link_coach_holds(*, client_id):
    return StaffLinkCoachHold.objects.filter(
        capacity_hold_id__in=active_staff_link_holds(client_id=client_id).values('pk'),
    )


def private_template_bookings(template, resort_id, *, course_type_wide=False):
    """course_type_wide: every template of the course type, because they share one coach pool."""
    if course_type_wide:
        scope = Q(course_template__course_type_id=template.course_type_id) | Q(
            course_template__isnull=True, reservation__course_template__course_type_id=template.course_type_id,
        )
    else:
        scope = Q(course_template=template) | Q(course_template__isnull=True, reservation__course_template=template)
    bookings = Booking.objects.live().filter(
        reservation__shared_course_class__isnull=True,
    ).filter(scope).exclude(reservation__status__in=['cancelled', 'deleted'])
    if resort_id is None:
        return bookings
    # Historical bookings can lack a resort. Count them where their campus
    # could have hosted the lesson, or in any partition if it is also unknown.
    return bookings.filter(
        Q(reservation__resort_id=resort_id)
        | Q(reservation__resort__isnull=True, reservation__group__campus__resorts__pk=resort_id)
        | Q(reservation__resort__isnull=True, reservation__group__campus__isnull=True),
    )


def private_template_holds(template, resort_id, exclude_staff_link_id, *, course_type_wide=False):
    holds = active_staff_link_holds(client_id=template.course_type.category.client_id).filter(
        course_template__course_type_id=template.course_type_id,
    ) if course_type_wide else active_staff_link_holds(client_id=template.course_type.category.client_id).filter(
        course_template=template,
    )
    holds = holds.exclude(staff_link_id=exclude_staff_link_id)
    return holds.filter(resort_id=resort_id) if resort_id is not None else holds


def occupied_count(slot, *, exclude_group_id=None, paid_only=False, exclude_staff_link_id=None,
                   exclude_reservation_ids=()):
    # A reservation can have more than one matching live lesson.
    interval = {'date': slot.date, 'start_time': slot.start_time, 'end_time': slot.end_time}
    bookings = private_template_bookings(slot.template, slot.resort_id).filter(**interval).exclude(reservation_id__in=exclude_reservation_ids)
    if exclude_group_id is not None:
        bookings = bookings.exclude(reservation__group_id=exclude_group_id)
        paid = Exists(Payment.objects.live().filter(reservation_group_id=OuterRef('reservation__group_id'), status='paid'))
        if paid_only:
            bookings = bookings.filter(paid)
        else:
            bookings = bookings.filter(Q(paid) | Q(reservation__group_id__lt=exclude_group_id))
    holds = private_template_holds(slot.template, slot.resort_id, exclude_staff_link_id).filter(**interval)
    # Read both counts in one statement so checkout cannot move a hold to a
    # reservation between the availability reads.
    # Group by the fixed date, so explicit and legacy template references count together.
    reservation_count = bookings.order_by().values('date').annotate(
        total=Count('reservation_id', distinct=True),
    ).values('total')
    hold_count = holds.order_by().values('course_template').annotate(total=Count('pk')).values('total')
    occupied = CourseTemplate.objects.filter(pk=slot.template.pk).annotate(
        total=Coalesce(Subquery(reservation_count), 0) + Coalesce(Subquery(hold_count), 0),
    ).values_list('total', flat=True).first()
    return occupied or 0


def occupied_by_interval(template, dates, *, resort_id=None, exclude_staff_link_id=None):
    """Use one statement for the calendar, including atomic hold conversions."""
    interval = ('date', 'start_time', 'end_time')
    bookings = private_template_bookings(template, resort_id).filter(date__in=dates).order_by().values(*interval).annotate(
        total=Count('reservation_id', distinct=True),
    )
    holds = private_template_holds(template, resort_id, exclude_staff_link_id).filter(date__in=dates).order_by().values(*interval).annotate(
        total=Count('pk'),
    )
    occupancy = defaultdict(int)
    for day, start, end, count in bookings.values_list(*interval, 'total').union(
        holds.values_list(*interval, 'total'), all=True,
    ):
        occupancy[day, start, end] += count
    return occupancy


def party_limit_message(template, people):
    """Private lessons: max_capacity is the most people in one booking."""
    limit = template.max_capacity or 6
    if people is not None and not template.shared_class_enabled and people > limit:
        return f'此課程每堂最多 {limit} 人，您選了 {people} 人。'
    return None


def coachless_service(template):
    """Photography and other non-coach services are not bounded by the coach pool."""
    from .api_views import infer_cart_item_service_type

    return infer_cart_item_service_type(template.course_type, [template.name]) == 'photo'


def private_coach_pool(template, resort_id, *, include_support=False):
    """Coaches who may teach this template at the resort.

    None: coaches do not bound bookings (no resort, a photography service, or a manually
    scheduled resort/template that never had coaches configured).
    []: coach service without any usable coach, which blocks bookings (free <= 0).
    Support coaches (is_support_coach) are outside the public online capacity;
    staff-created orders pass include_support=True to count them.
    """
    from .scheduler import coach_matches_course_template

    client_id = template.course_type.category.client_id
    resort = Resorts.objects.filter(pk=resort_id, client_id=client_id).first() if resort_id is not None else None
    if resort is None or coachless_service(template):
        return None
    if not resort.auto_scheduling_enabled:
        # A manual-scheduling resort with no coach links at all keeps the
        # "wait for manual coach assignment" flow instead of being blocked.
        linked = CoachResort.objects.filter(resort_id=resort_id, coach__client_id=client_id).values('coach_id')
        if not CoachCourseLevel.objects.filter(coach_id__in=linked, course_type=template.course_type).exists():
            return None
    coaches = Coach.objects.filter(
        client_id=client_id, pk__in=CoachResort.objects.filter(resort_id=resort_id).values('coach_id'),
    ).exclude(availability_status='unavailable')
    if not include_support:
        coaches = coaches.filter(is_support_coach=False)
    coaches = list(coaches)
    levels = {}
    for level in CoachCourseLevel.objects.filter(
        coach__in=coaches, course_type=template.course_type,
    ).order_by('pk'):
        levels.setdefault(level.coach_id, level)
    allowed = set(template.allowed_coaches.values_list('id', flat=True))
    return [
        coach.pk for coach in coaches if coach.pk in levels and coach_matches_course_template(
            coach, template, coach_course_level=levels[coach.pk], allowed_coach_ids=allowed,
        )
    ]


class PrivateCoachAvailability:
    """Free qualified coaches per interval: pool minus busy coaches and coachless bookings or holds."""

    def __init__(self, template, dates, resort_id, *, exclude_group_id=None, paid_only=False,
                 exclude_staff_link_id=None, exclude_reservation_ids=(), include_support=False,
                 coach_assignments=None, extra_coach_slots=()):
        self.pool = private_coach_pool(template, resort_id, include_support=include_support)
        if self.pool is None:
            return
        client_id = template.course_type.category.client_id
        dates = list(dates)

        def settled(bookings):
            bookings = bookings.filter(date__in=dates).exclude(reservation_id__in=exclude_reservation_ids)
            if exclude_group_id is None:
                return bookings
            bookings = bookings.exclude(reservation__group_id=exclude_group_id)
            paid = Exists(Payment.objects.live().filter(reservation_group_id=OuterRef('reservation__group_id'), status='paid'))
            if paid_only:
                return bookings.filter(paid)
            return bookings.filter(Q(paid) | Q(reservation__group_id__lt=exclude_group_id))

        self.busy = defaultdict(list)
        # Lessons the scheduler may still move keep their coach busy: the move
        # has to stay inside the same pool, so they cannot be treated as free.
        occupying = settled(coach_occupancy_bookings())
        occupying_pks = []
        coach_assignments = coach_assignments or {}
        for pk, reservation_id, coach_id, day, start, end in occupying.values_list(
            'pk', 'reservation_id', 'reservation__preferred_coach_id', 'date', 'start_time', 'end_time',
        ):
            occupying_pks.append(pk)
            coach_id = coach_assignments.get(reservation_id, coach_id)
            if coach_id in self.pool:
                self.busy[coach_id].append((day, start, end))
        for coach_id, interval in held_coach_slots(
            client_id=client_id, dates=dates, exclude_staff_link_id=exclude_staff_link_id,
        ):
            if coach_id in self.pool:
                self.busy[coach_id].append(interval)
        for coach_id, interval in extra_coach_slots:
            if coach_id in self.pool:
                self.busy[coach_id].append(interval)
        self.leave = defaultdict(set)
        if dates and self.pool:
            for coach_id, start, end in CoachLeaveRequest.objects.filter(
                coach_id__in=self.pool, status='approved', start_date__lte=max(dates), end_date__gte=min(dates),
            ).values_list('coach_id', 'start_date', 'end_date'):
                self.leave[coach_id].update(day for day in dates if start <= day <= end)
        # Lessons of any template sharing this course type's pool that hold no
        # coach inside the pool each still need one. Released (expired unpaid)
        # orders do not count, and one reservation needs one coach however
        # many lesson rows it was split into.
        self.unassigned_bookings = []
        unassigned = settled(exclude_released_payments(
            private_template_bookings(template, resort_id, course_type_wide=True),
        )).exclude(pk__in=occupying_pks).order_by().values_list(
            'reservation_id', 'date', 'start_time', 'end_time',
        ).distinct()
        self.unassigned_bookings.extend(unassigned)
        self.unassigned_holds = []
        rows, link_snapshots = Counter(), {}
        for link_id, snapshot, key_template, day, start, end, resort_name in private_template_holds(
            template, resort_id, exclude_staff_link_id, course_type_wide=True,
        ).filter(date__in=dates).values_list(
            'staff_link_id', 'staff_link__cart_snapshot', 'course_template_id', 'date', 'start_time', 'end_time', 'resort__name',
        ):
            link_snapshots.setdefault(link_id, snapshot)
            rows[link_id, (key_template, day, start, end, resort_name)] += 1
        coaches_by_link = {link_id: snapshot_slot_coaches(snapshot) for link_id, snapshot in link_snapshots.items()}
        named_ids = {coach for slots in coaches_by_link.values() for coaches in slots.values() for coach in coaches}
        # A hold naming a working coach outside this pool (another template's
        # coach) is carried by that coach; only coachless holds, or holds naming
        # a coach who became unavailable, need a coach from this pool.
        carried = set(self.pool) | set(Coach.objects.filter(pk__in=named_ids).exclude(
            availability_status='unavailable',
        ).values_list('pk', flat=True))
        for (link_id, key), count in rows.items():
            named = len(coaches_by_link[link_id].get(key, set()) & carried)
            self.unassigned_holds.extend([key[1:4]] * max(0, count - named))

    def free(self, day, start, end):
        if self.pool is None:
            return math.inf
        taken = sum(
            1 for coach_id in self.pool
            if day in self.leave[coach_id]
            or any(d == day and s < end and e > start for d, s, e in self.busy[coach_id])
        )
        overlapping = {rid for rid, d, s, e in self.unassigned_bookings if d == day and s < end and e > start}
        taken += len(overlapping) + sum(1 for d, s, e in self.unassigned_holds if d == day and s < end and e > start)
        return len(self.pool) - taken


def floating_capacity_slots(tenant, intervals, *, exclude_staff_link_id=None):
    """Template pools with existing reservations or holds that may still need a coach."""
    slots_by_date = defaultdict(list)
    for day, start, end in intervals:
        slots_by_date[day].append((start, end))
    bookings = exclude_released_payments(Booking.objects.live().filter(
        date__in=slots_by_date, reservation__group__client=tenant,
        reservation__shared_course_class__isnull=True,
    ).exclude(reservation__status__in=('cancelled', 'deleted'))).exclude(
        pk__in=coach_occupancy_bookings().values('pk'),
    ).annotate(pool_template=Coalesce('course_template_id', 'reservation__course_template_id'))
    holds = active_staff_link_holds(client_id=tenant.pk).exclude(
        staff_link_id=exclude_staff_link_id,
    ).filter(date__in=slots_by_date)
    rows = chain(
        bookings.order_by().values_list('pool_template', 'reservation__resort_id', 'date', 'start_time', 'end_time'),
        holds.order_by().values_list('course_template_id', 'resort_id', 'date', 'start_time', 'end_time'),
    )
    affected = {
        (template_id, resort_id, day, start, end) for template_id, resort_id, day, start, end in rows
        if template_id and resort_id and any(
            other_start < end and other_end > start for other_start, other_end in slots_by_date[day]
        )
    }
    templates = CourseTemplate.objects.filter(
        course_type__category__client=tenant, shared_class_enabled=False,
    ).select_related('course_type__category').in_bulk({row[0] for row in affected})
    result = defaultdict(set)
    for template_id, resort_id, day, start, end in affected:
        if template_id in templates:
            result[templates[template_id], resort_id].add((day, start, end))
    return result


def slot_reason(slot, code, message, *, occupied=None, capacity=None):
    return SlotUnavailable(
        code=code, message_zh=message, date=slot.date.isoformat(),
        start_time=slot.start_time.strftime('%H:%M'), end_time=slot.end_time.strftime('%H:%M'),
        template_id=slot.template.pk, template_name=slot.template.name, occupied=occupied, capacity=capacity,
        resort_id=slot.resort_id,
    )


def template_open_on(template, day, today):
    return template.is_active and all((
        not template.course_start_date or day >= template.course_start_date,
        not template.course_end_date or day <= template.course_end_date,
        not template.booking_open_date or today >= template.booking_open_date,
        not template.booking_close_date or today <= template.booking_close_date,
    ))


def slot_unavailable_reasons(
    slot, *, requested=1, exclude_group_id=None, paid_only=False, exclude_staff_link_id=None,
    exclude_reservation_ids=(), closures=(), resort_id=None, check_capacity=True,
    now=None, coach_id=None, coach_busy=(), shared_class=None, requested_students=None, free_coaches=None,
    include_support=False, coach_assignments=None,
):
    if resort_id is not None and slot.resort_id is None:
        slot = replace(slot, resort_id=resort_id)
    reasons = []
    if matching_booking_closure(
        closures, day=slot.date, resort_id=slot.resort_id, template_id=slot.template.pk,
        start_time=slot.start_time, end_time=slot.end_time,
    ):
        reasons.append(slot_reason(slot, 'closed', closed_slot_message(slot.date)))
    if now is not None and (slot.date, slot.start_time) <= (now.date(), now.time()):
        reasons.append(slot_reason(slot, 'started', '此時段已開始上課，請改選其他日期或時段。'))
    if now is not None and not template_open_on(slot.template, slot.date, now.date()):
        reasons.append(slot_reason(slot, 'closed', '此課程目前未開放預約，請改選其他日期或課程。'))
    if coach_id and any(d == slot.date and start < slot.end_time and end > slot.start_time
                        for d, start, end in coach_busy):
        reasons.append(slot_reason(slot, 'coach_occupied', '所選教練在此時段已被占用，請改選教練或時段。'))
    if slot.template.shared_class_enabled:
        if requested_students is not None:
            reason = shared_class_unavailable(slot, shared_class, requested_students)
            if reason:
                reasons.append(reason)
    else:
        # max_capacity limits people in one booking, not how many bookings share a slot.
        message = party_limit_message(slot.template, requested_students)
        if message:
            reasons.append(slot_reason(slot, 'party_too_large', message, capacity=slot.template.max_capacity or 6))
        if check_capacity:
            if free_coaches is None:
                free_coaches = PrivateCoachAvailability(
                    slot.template, [slot.date], slot.resort_id, exclude_group_id=exclude_group_id, paid_only=paid_only,
                    exclude_staff_link_id=exclude_staff_link_id, exclude_reservation_ids=exclude_reservation_ids,
                    include_support=include_support, coach_assignments=coach_assignments,
                ).free(slot.date, slot.start_time, slot.end_time)
            if free_coaches < requested:
                reasons.append(slot_reason(
                    slot, 'full',
                    f'所選的 {slot.date} {slot.start_time:%H:%M}–{slot.end_time:%H:%M} 目前沒有可用教練，請改選其他日期或時段。',
                ))
    return reasons


def shared_class_unavailable(slot, shared_class, requested):
    if shared_class:
        if shared_class.is_deleted or shared_class.status == 'cancelled':
            return slot_reason(slot, 'closed', '此團體班已取消，請選其他時段')
        if shared_class.reservations.live().filter(status='completed').exists():
            return slot_reason(slot, 'closed', '此團體班已完課，請選其他時段')
        occupied, capacity = shared_class.registered_students, shared_class.max_capacity
    elif slot.template.shared_class_fixed_dates:
        return slot_reason(slot, 'closed', '此團體班僅開放學校已公布的日期與時段，請重新選課')
    else:
        occupied, capacity = 0, slot.template.max_capacity or 6
    if occupied + requested > capacity:
        return slot_reason(slot, 'full', '此團體班名額已滿，請選其他時段', occupied=occupied, capacity=capacity)
    return None


def exclude_released_payments(bookings):
    """Drop lessons of unpaid orders whose payment window has closed."""
    payments = Payment.objects.live().filter(reservation_group_id=OuterRef('reservation__group_id'))
    latest_payment = payments.order_by('-created_at', '-pk').values('pk')[:1]
    expired_payment = Payment.objects.live().filter(pk=OuterRef('_latest_payment')).filter(
        Q(status='expired') | Q(status='unpaid', expires_at__lte=timezone.now()),
    )
    unfinished = Reservation.objects.live().filter(group_id=OuterRef('reservation__group_id')).exclude(
        status__in=('cancelled', 'deleted', 'completed'),
    )
    blocked = unfinished.filter(
        ~Q(status__in=PAYMENT_WINDOW_STATUSES) | Q(shared_course_class__status='collecting'),
    )
    # Release explicit deadlines immediately. The expiry job also handles legacy
    # payment records without a stored deadline using the school's hold policy.
    return bookings.alias(_latest_payment=Subquery(latest_payment)).exclude(
        Exists(expired_payment) & ~Exists(payments.filter(PAYMENT_RECONCILIATION)) & ~Exists(blocked)
        & ~Q(reservation__status='completed'),
    )


def coach_occupancy_bookings(coach_ids=None):
    bookings = Booking.objects.live().filter(reservation__preferred_coach_id__isnull=False).exclude(
        reservation__status__in=('cancelled', 'deleted'),
    )
    if coach_ids is not None:
        bookings = bookings.filter(reservation__preferred_coach_id__in=coach_ids)
    bookings = exclude_released_payments(bookings)
    # Explicit requests awaiting manual scheduling still own their coach.
    return bookings.filter(
        Q(is_scheduled=True) | Q(reservation__status='manually_assigned')
        | Q(reservation__is_preferred_coach=True, reservation__status='created'),
    )


def snapshot_slot_coaches(snapshot):
    coaches = defaultdict(set)
    for item in public_staff_cart_snapshot(snapshot):
        try:
            coach_id = int(item.get('coach'))
        except (TypeError, ValueError):
            continue
        for course in item.get('courses') or []:
            try:
                key = (int(course['courseTemplateId']), date.fromisoformat(course['date']),
                       parse_booking_time(course['timeSlotStart']), parse_booking_time(course['timeSlotEnd']), item['resort'])
            except (KeyError, TypeError, ValueError):
                continue
            coaches[key].add(coach_id)
    return coaches


def held_coach_slots(*, client_id, dates=None, exclude_staff_link_id=None):
    holds = active_staff_link_holds(client_id=client_id).exclude(staff_link_id=exclude_staff_link_id)
    if dates is not None:
        holds = holds.filter(date__in=dates)
    snapshots = {}
    for link_id, snapshot, template, day, start, end, resort in holds.values_list(
        'staff_link_id', 'staff_link__cart_snapshot', 'course_template_id', 'date',
        'start_time', 'end_time', 'resort__name',
    ):
        if link_id not in snapshots:
            snapshots[link_id] = snapshot_slot_coaches(snapshot)
        for coach_id in snapshots[link_id].get((template, day, start, end, resort), ()):
            yield coach_id, (day, start, end)
    if client_id is not None:
        transfers = active_staff_link_coach_holds(client_id=client_id).exclude(
            capacity_hold__staff_link_id=exclude_staff_link_id,
        )
        if dates is not None:
            transfers = transfers.filter(date__in=dates)
        for coach_id, day, start, end in transfers.values_list('coach_id', 'date', 'start_time', 'end_time'):
            yield coach_id, (day, start, end)


def customer_coach_occupancy(tenant, coach_ids, dates=None, *, exclude_staff_link_id=None, coach_assignments=None):
    if not coach_ids:
        return {}
    busy = defaultdict(list)
    coach_assignments = coach_assignments or {}
    bookings = coach_occupancy_bookings().filter(
        Q(reservation__preferred_coach_id__in=coach_ids) | Q(reservation_id__in=coach_assignments),
    )
    if dates is not None:
        bookings = bookings.filter(date__in=dates)
    for reservation_id, coach_id, day, start, end in bookings.values_list(
        'reservation_id', 'reservation__preferred_coach_id', 'date', 'start_time', 'end_time',
    ):
        coach_id = coach_assignments.get(reservation_id, coach_id)
        if coach_id in coach_ids:
            busy[coach_id].append((day, start, end))
    for coach_id, slot in held_coach_slots(
        client_id=tenant.pk if tenant else None, dates=dates, exclude_staff_link_id=exclude_staff_link_id,
    ):
        if coach_id in coach_ids:
            busy[coach_id].append(slot)
    return busy


def coach_leave_dates(coach_id, dates):
    return {
        day for start, end in CoachLeaveRequest.objects.filter(
            coach_id=coach_id, status='approved', start_date__lte=max(dates), end_date__gte=min(dates),
        ).values_list('start_date', 'end_date') for day in dates if start <= day <= end
    } if dates else set()


def lock_booking_resources(*, template_ids=(), coach_ids=()):
    # Writers already hold the tenant lock. Stable row ordering also coordinates
    # with console paths that lock the same coaches or templates.
    list(CourseTemplate.objects.select_for_update().filter(pk__in=template_ids).order_by('pk').values_list('pk', flat=True))
    list(Coach.objects.select_for_update().filter(pk__in=coach_ids).order_by('pk').values_list('pk', flat=True))


def concurrent_requests(counts):
    """Coaches needed at once per slot, counting other requests that overlap it in the same coach pool."""
    needed = {}
    for slot in counts:
        peers = [
            (other, count) for other, count in counts.items()
            if other.resort_id == slot.resort_id and other.date == slot.date
            and other.template.course_type_id == slot.template.course_type_id
            and other.start_time < slot.end_time and other.end_time > slot.start_time
        ]
        points = {max(other.start_time, slot.start_time) for other, _ in peers}
        needed[slot] = max(
            sum(count for other, count in peers if other.start_time <= point < other.end_time) for point in points
        )
    return needed


def checkout_conflicts(slots, *, exclude_staff_link_id=None, exclude_reservation_ids=(), include_support=False,
                       coach_assignments=None):
    counts = Counter(slots)
    needed = concurrent_requests(counts)
    return [
        reason for slot in counts
        for reason in slot_unavailable_reasons(
            slot, requested=needed[slot], exclude_staff_link_id=exclude_staff_link_id,
            exclude_reservation_ids=exclude_reservation_ids, include_support=include_support,
            coach_assignments=coach_assignments,
        )
    ]


def held_private_slots(tenant, slots, *, exclude_staff_link_id=None):
    holds = active_staff_link_holds(client_id=tenant.pk).exclude(staff_link_id=exclude_staff_link_id).filter(
        date__in={slot.date for slot in slots}, course_template_id__in={slot.template.pk for slot in slots},
    ).values_list('course_template_id', 'date', 'start_time', 'end_time', 'resort_id')
    held = set(holds)
    any_resort = {key[:4] for key in held}
    return [
        slot for slot in slots
        if (slot.template.pk, slot.date, slot.start_time, slot.end_time, slot.resort_id) in held
        or (slot.resort_id is None and (slot.template.pk, slot.date, slot.start_time, slot.end_time) in any_resort)
    ]


def booking_slot(booking):
    template = booking.course_template or booking.reservation.course_template
    return Slot(template, booking.date, booking.start_time, booking.end_time, booking.reservation.resort_id) if template else None


def reschedule_capacity_conflicts(tenant, before, after, *, required_slots=(), include_support=False):
    """Check additional capacity only, including all retained lessons on those slots."""
    old_counts = Counter(slot for slots in before.values() for slot in slots if slot)
    new_counts = Counter(slot for slots in after.values() for slot in slots if slot)
    required = set(required_slots)
    increased = [slot for slot, count in new_counts.items() if count > old_counts[slot] and slot not in required]
    if not booking_capacity_recheck_enabled(tenant):
        increased = held_private_slots(tenant, increased)
    recheck = required.union(increased)
    needed = concurrent_requests(new_counts)
    return [
        reason for slot in new_counts if slot in recheck
        for reason in slot_unavailable_reasons(
            slot, requested=needed[slot], exclude_reservation_ids=after.keys(), include_support=include_support,
        )
    ]


def parse_booking_time(value):
    try:
        return datetime.strptime(value, '%H:%M:%S').time()
    except ValueError:
        return datetime.strptime(value, '%H:%M').time()


def cart_booking_slots(tenant, cart, *, split_reservations=False):
    course_groups = [item.get('courses') or [] for item in cart]
    templates = CourseTemplate.objects.filter(course_type__category__client=tenant).select_related('course_type__category').in_bulk(
        {course.get('courseTemplateId') for courses in course_groups for course in courses if course.get('courseTemplateId')},
    )
    slot_resorts = []
    for item, courses in zip(cart, course_groups):
        coach = selected_coach_for_school(item.get('coach'), tenant.pk)
        group_slots = []
        for course in courses:
            template = templates.get(int(course['courseTemplateId'])) if course.get('courseTemplateId') else None
            if template:
                group_slots.append(Slot(
                    template, datetime.strptime(course['date'], '%Y-%m-%d').date(),
                    parse_booking_time(course['timeSlotStart']), parse_booking_time(course['timeSlotEnd']),
                ))
        slot_resorts.extend(
            (slot, item.get('resort'), coach.pk if coach else None)
            for slot in (group_slots if split_reservations else dict.fromkeys(group_slots))
        )
    return slot_resorts


def checkout_booking_conflicts(tenant, requests, *, exclude_staff_link_id=None, check_capacity=None,
                               validate_sessions=False, include_support=False, coach_assignments=None,
                               lock_resources=True):
    """Recheck public or staff requests after the enclosing transaction locks the tenant."""
    if lock_resources:
        lock_booking_resources(
            template_ids={slot.template.pk for slot, _, _ in requests},
            coach_ids={coach_id for _, _, coach_id in requests if coach_id},
        )
    resort_ids = dict(Resorts.objects.filter(
        client=tenant, name__in={name for _, name, _ in requests},
    ).values_list('name', 'pk'))
    requests = [(replace(slot, resort_id=resort_ids.get(name)), name, coach) for slot, name, coach in requests]
    conflicts = checkout_closure_conflicts(tenant, [slot for slot, _, _ in requests])
    if conflicts:
        return conflicts
    configured_sessions = defaultdict(set)
    if validate_sessions:
        for template_id, start, end, active in CourseSession.objects.filter(
            template_id__in={slot.template.pk for slot, _, _ in requests},
        ).values_list('template_id', 'start_time', 'end_time', 'is_active'):
            configured_sessions[template_id]
            if active:
                configured_sessions[template_id].add((start, end))

    now = timezone.localtime()
    dates = {slot.date for slot, _, _ in requests}
    coach_ids = {coach_id for _, _, coach_id in requests if coach_id}
    busy = customer_coach_occupancy(
        tenant, coach_ids, dates, exclude_staff_link_id=exclude_staff_link_id,
        coach_assignments=coach_assignments,
    )
    leave_dates = {coach_id: coach_leave_dates(coach_id, dates) for coach_id in coach_ids}
    for slot, _, coach_id in requests:
        if slot.end_time <= slot.start_time or (
            slot.template.pk in configured_sessions
            and (slot.start_time, slot.end_time) not in configured_sessions[slot.template.pk]
        ):
            conflicts.append(slot_reason(slot, 'closed', '所選課程時段已變更，請重新選擇。'))
            continue
        slots = busy.get(coach_id, [])
        if coach_id and slot.date in leave_dates[coach_id]:
            slots = [*slots, (slot.date, time.min, time.max)]
        conflicts.extend(slot_unavailable_reasons(
            slot, now=now, check_capacity=False, coach_id=coach_id, coach_busy=slots,
        ))
        if coach_id:
            busy[coach_id].append((slot.date, slot.start_time, slot.end_time))
    if conflicts:
        return conflicts
    if check_capacity is None:
        check_capacity = booking_capacity_recheck_enabled(tenant)
    private_slots = [slot for slot, _, _ in requests if not slot.template.shared_class_enabled]
    if not check_capacity and private_slots:
        # An explicit hold promises the last place even when ordinary private
        # capacity rechecks are disabled for this school.
        private_slots = held_private_slots(tenant, private_slots, exclude_staff_link_id=exclude_staff_link_id)
    return checkout_conflicts(
        private_slots, exclude_staff_link_id=exclude_staff_link_id, include_support=include_support,
        coach_assignments=coach_assignments,
    )


def checkout_closure_conflicts(tenant, slots):
    if not slots:
        return []
    days = [slot.date for slot in slots]
    closures = active_booking_closures(tenant, min(days), max(days))
    if not closures:
        return []
    return [
        reason for slot in dict.fromkeys(slots)
        for reason in slot_unavailable_reasons(
            slot, closures=closures, check_capacity=False,
        )
    ]


def slot_conflict_response(conflicts):
    return {
        'code': {'closed': 'slot_closed', 'started': 'slot_started',
                 'coach_occupied': 'coach_occupied', 'full': 'slot_full',
                 'party_too_large': 'party_too_large'}[conflicts[0].code],
        'message': conflicts[0].message_zh,
        'conflicts': [reason.as_public_dict() for reason in conflicts],
    }


def group_capacity_conflicts(group, *, paid_only=False):
    """Use each lesson's selected template, with the reservation as a legacy fallback."""
    bookings = Booking.objects.live().filter(
        reservation__group=group, reservation__shared_course_class__isnull=True,
    ).exclude(reservation__status__in=['cancelled', 'deleted']).select_related(
        'course_template__course_type__category', 'reservation__course_template__course_type__category',
        'reservation__preferred_coach',
    ).order_by('date', 'start_time', 'pk')
    reservations_by_slot = {}
    for booking in bookings:
        coach = booking.reservation.preferred_coach
        if coach and coach.is_support_coach:
            # Staff assigned a support coach: the lesson sits outside the public online capacity.
            continue
        template = booking.course_template or booking.reservation.course_template
        if template and template.course_type.category.client_id == group.client_id:
            slot = Slot(template, booking.date, booking.start_time, booking.end_time, booking.reservation.resort_id)
            reservations_by_slot.setdefault(slot, set()).add(booking.reservation_id)
    needed = concurrent_requests({slot: len(ids) for slot, ids in reservations_by_slot.items()})
    return [
        reason for slot in reservations_by_slot
        for reason in slot_unavailable_reasons(
            slot, requested=needed[slot], exclude_group_id=group.pk, paid_only=paid_only,
        )
    ]


def capacity_payment_hold(group, payment):
    if (payment is not None and payment.status != 'unpaid') or not booking_capacity_recheck_enabled(group.client):
        return None, None
    if group.reservations.live().exclude(status__in=['cancelled', 'deleted']).filter(
        Q(status__in=['manually_assigned', 'pending_coach_confirmation'])
        | Q(bookings__is_deleted=False, bookings__is_scheduled=True),
    ).exists():
        return None, None
    if group_capacity_conflicts(group):
        return PAYMENT_CAPACITY_MESSAGE, PAYMENT_CAPACITY_CODE
    return None, None


def record_paid_capacity_conflict(group, payment, *, user=None):
    """Call on a paid transition inside the transaction holding the tenant, order and payment locks."""
    stored = dict(payment.DataJSON) if isinstance(payment.DataJSON, dict) else {}
    if stored.get('capacity_conflict') or not booking_capacity_recheck_enabled(group.client):
        return
    conflicts = group_capacity_conflicts(group, paid_only=True)
    if conflicts:
        from .operations import record_order_revision

        stored['capacity_conflict'] = {
            'detected_at': timezone.now().isoformat(),
            'conflicts': [reason.as_public_dict() for reason in conflicts],
        }
        payment.DataJSON = stored
        payment.save(update_fields=['DataJSON', 'updated_at'])
        record_order_revision(group, user=user, reason=PAID_CAPACITY_REVISION_REASON)
