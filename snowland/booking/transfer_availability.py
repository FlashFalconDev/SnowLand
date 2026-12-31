"""Request-local inputs for designated-coach transfers and capacity checks."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, time
from math import inf

from django.db.models import Q
from django.utils import timezone

from Coach.employment import is_employed_on
from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Coursekit.models import CourseTemplate
from Resorts.models import Resorts

from . import scheduler
from .capacity import (
    active_staff_link_coach_holds, active_staff_link_holds, coach_occupancy_bookings, coachless_service,
    exclude_released_payments, parse_booking_time,
)
from .models import Booking, Reservation
from .staff_link_snapshot import public_staff_cart_snapshot


@dataclass
class WaitingLessons:
    slots: tuple
    coaches: set


class TransferAvailability:
    def __init__(self, tenant, dates, *, exclude_staff_link_id=None):
        self.tenant = tenant
        self.coaches = {coach.pk: coach for coach in Coach.objects.filter(client=tenant)}
        self.resorts = {resort.name: resort for resort in Resorts.objects.filter(client=tenant).prefetch_related('campuses')}
        self.resort_campuses = {resort.pk: {campus.pk for campus in resort.campuses.all()} for resort in self.resorts.values()}
        self.campuses = defaultdict(set)
        for coach_id, campus_id in Coach.objects.filter(client=tenant, campuses__client=tenant).values_list('pk', 'campuses'):
            self.campuses[campus_id].add(coach_id)
        self.resort_coaches = defaultdict(set)
        for resort_id, coach_id in CoachResort.objects.filter(coach__client=tenant).values_list('resort_id', 'coach_id'):
            self.resort_coaches[resort_id].add(coach_id)
        self.levels = {}
        for level in CoachCourseLevel.objects.filter(coach__client=tenant).order_by('pk'):
            self.levels.setdefault((level.coach_id, level.course_type_id), level)
        self.templates = CourseTemplate.objects.filter(course_type__category__client=tenant).select_related(
            'course_type__category',
        ).in_bulk()
        self.rosters = defaultdict(set)
        for template_id, coach_id in CourseTemplate.allowed_coaches.through.objects.filter(
            coursetemplate__course_type__category__client=tenant,
        ).values_list('coursetemplate_id', 'coach_id'):
            self.rosters[template_id].add(coach_id)

        self.rejected = defaultdict(set)
        for reservation_id, coach_id in Reservation.rejected_coaches.through.objects.filter(
            reservation__group__client=tenant,
        ).values_list('reservation_id', 'coach_id'):
            self.rejected[reservation_id].add(coach_id)

        live = exclude_released_payments(Booking.objects.live().filter(
            Q(reservation__group__client=tenant) | Q(reservation__group__client__isnull=True) & (
                Q(reservation__resort__client=tenant) | Q(course_template__course_type__category__client=tenant)
                | Q(course_template__isnull=True, reservation__course_template__course_type__category__client=tenant)
            ), reservation__shared_course_class__isnull=True,
        ).exclude(reservation__status__in=('cancelled', 'deleted')))
        occupying = coach_occupancy_bookings()
        self.waiting = list(live.filter(date__gte=timezone.localdate()).exclude(pk__in=occupying.values('pk'))
                            .select_related('reservation__group'))
        self.waiting_by_date = defaultdict(list)
        for lesson in self.waiting:
            self.waiting_by_date[lesson.date].append(lesson)
        dates = set(dates) | self.waiting_by_date.keys()
        self.held = defaultdict(list)
        self.holds = list(active_staff_link_holds(client_id=tenant.pk).exclude(
            staff_link_id=exclude_staff_link_id,
        ).select_related('staff_link', 'resort').order_by('pk'))
        self.held_transfers = list(active_staff_link_coach_holds(client_id=tenant.pk).exclude(
            capacity_hold__staff_link_id=exclude_staff_link_id,
        ).values_list('coach_id', 'date', 'start_time', 'end_time'))
        self.unnamed_holds = []
        self.hold_demands = self._hold_demands()
        dates.update(day for demand in self.hold_demands for day, _, _ in demand.slots)
        self.occupied = list(occupying.filter(
            Q(reservation__group__client=tenant) | Q(reservation__preferred_coach__client=tenant), date__in=dates,
        ).values_list('reservation_id', 'reservation__preferred_coach_id', 'date', 'start_time', 'end_time'))
        self.leaves = defaultdict(list)
        if dates:
            for coach_id, start, end in CoachLeaveRequest.objects.filter(
                coach__client=tenant, status='approved', start_date__lte=max(dates), end_date__gte=min(dates),
            ).values_list('coach_id', 'start_date', 'end_date'):
                self.leaves[coach_id].append((start, end))
        self._capacity_pools = {}

    def eligible(self, template_ids, *, resort_id, campus_id, language, ability, course_type_id=None,
                 rejected=(), designated_id=None, lesson_dates=()):
        templates = [self.templates.get(template_id) for template_id in template_ids]
        if any(template_id and template_id not in self.templates for template_id in template_ids):
            return set()
        eligible_ids = set()
        for coach_id in self.resort_coaches[resort_id]:
            coach = self.coaches[coach_id]
            if coach_id in rejected or (designated_id and coach_id != designated_id):
                continue
            if not designated_id and (not coach.auto_assignment_enabled or coach.is_support_coach):
                continue
            if scheduler.coach_profile_reasons(
                coach, client_id=self.tenant.pk, campus_id=campus_id, language=language,
                campus_coaches=self.campuses[campus_id], lesson_dates=lesson_dates,
            ):
                continue
            for template in templates:
                level = self.levels.get((coach.pk, template.course_type_id if template else course_type_id))
                if (not level or not scheduler.coach_teaches_ability(level, ability)
                        or not scheduler.coach_matches_course_template(
                            coach, template, coach_course_level=level,
                            allowed_coach_ids=self.rosters[template.pk] if template else (),
                        )):
                    break
            else:
                eligible_ids.add(coach_id)
        return eligible_ids

    def on_leave(self, coach_id, day):
        return any(start <= day <= end for start, end in self.leaves[coach_id])

    def busy(self, assignments=None, extra=()):
        busy = defaultdict(list, {coach_id: list(slots) for coach_id, slots in self.held.items()})
        assignments = assignments or {}
        for reservation_id, coach_id, day, start, end in self.occupied:
            busy[assignments.get(reservation_id, coach_id)].append((day, start, end))
        for coach_id, day, start, end in self.held_transfers:
            busy[coach_id].append((day, start, end))
        for coach_id, slot in extra:
            busy[coach_id].append(slot)
        return busy

    def _hold_demands(self):
        holds_by_link = defaultdict(list)
        for hold in self.holds:
            holds_by_link[hold.staff_link_id].append(hold)
        demands = []
        for holds in holds_by_link.values():
            link = holds[0].staff_link
            by_slot = defaultdict(list)
            for hold in reversed(holds):
                by_slot[hold.course_template_id, hold.date, hold.start_time, hold.end_time, hold.resort.name].append(hold)
            for item in public_staff_cart_snapshot(link.cart_snapshot):
                item_holds = []
                for course in item['courses']:
                    try:
                        key = (int(course['courseTemplateId']), date.fromisoformat(course['date']),
                               parse_booking_time(course['timeSlotStart']), parse_booking_time(course['timeSlotEnd']),
                               item['resort'])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if by_slot[key]:
                        item_holds.append(by_slot[key].pop())
                if item_holds:
                    demands.extend(self._waiting_hold(item_holds, item))
            for leftover in by_slot.values():
                for hold in leftover:
                    demands.extend(self._waiting_hold([hold], {}))
        return demands

    def _waiting_hold(self, holds, item):
        intervals = tuple((hold.date, hold.start_time, hold.end_time) for hold in holds)
        coach = self.coaches.get(int(item['coach'])) if str(item.get('coach') or '').isdecimal() else None
        if coach and all(is_employed_on(coach, day) for day, _, _ in intervals):
            self.held[coach.pk].extend(intervals)
            if coach.availability_status != 'unavailable':
                return []
        self.unnamed_holds.extend(holds)
        counts = item.get('abilityLevelCounts')
        levels = [level for level, count in counts.items() if type(count) is int and count > 0] if isinstance(counts, dict) else []
        ability = max(levels, key=scheduler.ability_level_index, default=item.get('abilityLevel'))
        candidates = self.eligible(
            {hold.course_template_id for hold in holds}, resort_id=holds[0].resort_id,
            campus_id=holds[0].staff_link.campus_id, language=item.get('language') or 'zh', ability=ability,
            lesson_dates={day for day, _, _ in intervals},
        )
        return [WaitingLessons(intervals, candidates)]

    def waiting_demands(self, check):
        by_reservation = defaultdict(list)
        today = timezone.localdate()
        for lesson in self.waiting:
            check()
            if lesson.date >= today:
                by_reservation[lesson.reservation_id].append(lesson)
        demands = list(self.hold_demands)
        for lessons in by_reservation.values():
            check()
            row = lessons[0].reservation
            templates = {lesson.course_template_id or row.course_template_id for lesson in lessons}
            if templates and all(template in self.templates and coachless_service(self.templates[template]) for template in templates):
                continue
            candidates = self.eligible(
                templates, resort_id=row.resort_id, campus_id=row.group.campus_id, language=row.language,
                course_type_id=row.course_type_id, ability=row.max_ability_level, rejected=self.rejected[row.pk],
                designated_id=row.preferred_coach_id if row.is_preferred_coach else None,
                lesson_dates={lesson.date for lesson in lessons},
            )
            demands.append(WaitingLessons(tuple((lesson.date, lesson.start_time, lesson.end_time) for lesson in lessons), candidates))
        return demands

    def free(self, slot, resort, busy, *, include_support=False):
        template = self.templates.get(slot.template.pk, slot.template)
        if resort is None or coachless_service(template):
            return inf
        pool_key = (template.pk, resort.pk, include_support)
        if pool_key not in self._capacity_pools:
            pool = set()
            for coach_id in self.resort_coaches[resort.pk]:
                coach = self.coaches[coach_id]
                level = self.levels.get((coach_id, template.course_type_id))
                if (level and coach.availability_status != 'unavailable' and (include_support or not coach.is_support_coach)
                        and scheduler.coach_matches_course_template(coach, template, level, self.rosters[template.pk])):
                    pool.add(coach_id)
            self._capacity_pools[pool_key] = pool
        interval = (slot.date, slot.start_time, slot.end_time)
        available = sum(
            is_employed_on(self.coaches[coach_id], slot.date)
            and not self.on_leave(coach_id, slot.date)
            and not scheduler.is_conflict(*interval, busy[coach_id])
            for coach_id in self._capacity_pools[pool_key]
        )
        waiting = set()
        for lesson in self.waiting_by_date.get(slot.date, ()):
            row = lesson.reservation
            kind = self.templates.get(lesson.course_template_id or row.course_template_id)
            same_resort = row.resort_id == resort.pk or (row.resort_id is None and (
                row.group.campus_id is None or row.group.campus_id in self.resort_campuses[resort.pk]
            ))
            if (kind and kind.course_type_id == template.course_type_id and same_resort
                    and scheduler.is_conflict(*interval, ((lesson.date, lesson.start_time, lesson.end_time),))):
                waiting.add(row.pk)
        unnamed = sum(self.templates[hold.course_template_id].course_type_id == template.course_type_id
                      and hold.resort_id == resort.pk and scheduler.is_conflict(*interval, ((hold.date, hold.start_time, hold.end_time),))
                      for hold in self.unnamed_holds if hold.course_template_id in self.templates)
        return available - len(waiting) - unnamed

    def coach_busy(self, coach_ids, dates):
        busy = self.busy()
        return {coach_id: busy[coach_id] + [(day, time.min, time.max) for day in dates if self.on_leave(coach_id, day)]
                for coach_id in coach_ids}
