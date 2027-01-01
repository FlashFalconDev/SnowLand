import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import F, OuterRef, Prefetch, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort, normalize_ability_levels
from Resorts.models import Campus, Resorts
from booking.models import Booking, Payment, Reservation
from booking.order_testing import exclude_test_orders
from booking.schedule_publication import photo_lessons


def photography_booking_filter():
    return photo_lessons()


DISCIPLINES = ('snowboard', 'ski', 'unknown')
RANK_PENDING, RANK_SCHEDULED, RANK_COMPLETED = 0, 1, 2
_SKI_WORD = re.compile(r'(?<![a-z])ski(?![a-z])')


def report_discipline(*texts):
    """Classify a lesson for this report only: snowboard, ski or unknown.

    Payroll keeps Coach.payroll.discipline_for, which folds unknown into ski.
    """
    text = ' '.join(str(value or '') for value in texts).lower()
    if '單板' in text or 'snowboard' in text:
        return 'snowboard'
    if '雙板' in text or _SKI_WORD.search(text):
        return 'ski'
    return 'unknown'


def latest_payment_status():
    """The order's latest live payment status; orders without a payment count as unpaid."""
    latest_payment = Payment.objects.live().filter(
        reservation_group_id=OuterRef('reservation__group_id'),
    ).order_by('-created_at', '-pk').values('status')[:1]
    return Coalesce(Subquery(latest_payment), Value('unpaid'))


def counted_lessons_q(schedule_statuses):
    """Booking rows counted as coach hours, shared by this report and season scheduling fairness.

    Callers alias ``payment_status=latest_payment_status()`` and exclude test orders.
    """
    return (
        (Q(is_scheduled=True) | Q(reservation__status='completed'))
        & Q(reservation__status__in=schedule_statuses)
        & ~(
            (Q(payment_status__in=('expired', 'refunded')) & ~Q(reservation__status='completed'))
            | Q(reservation__shared_course_class__status='cancelled')
            | photography_booking_filter()
            | Q(course_name__icontains='旅拍') | Q(course_type__icontains='旅拍')
            | Q(reservation__course_template__course_type__category__service_type='photo')
            | Q(course_template__course_type__category__service_type='photo')
        )
    )


def workload_lessons(*, tenant, campus_ids, start, end, resort, schedule_statuses):
    """Bookings counted by the coach workload report and its lesson drill-down."""
    lessons = exclude_test_orders(Booking.objects.live(), 'reservation__group').alias(
        payment_status=latest_payment_status(),
    ).filter(
        counted_lessons_q(schedule_statuses),
        date__range=(start, end),
        reservation__group__client=tenant,
        reservation__preferred_coach__client=tenant,
    )
    if campus_ids is not None:
        lessons = lessons.filter(reservation__group__campus_id__in=campus_ids)
    if resort:
        lessons = lessons.filter(reservation__resort=resort)
    return lessons


_SLOT_FIELDS = (
    'pk', 'reservation__preferred_coach_id', 'reservation__shared_course_class_id',
    'date', 'start_time', 'end_time', 'reservation__status', 'reservation__is_preferred_coach',
    'course_template_id', 'course_template__course_type__name', 'course_template__course_type__category__name',
    'reservation__course_type__name', 'reservation__course_type__category__name', 'course_type', 'course_name',
)


def workload_slots(lessons, extra_fields=()):
    """Group lessons into counted slots: {coach_id: {key: slot}}.

    A shared class can be represented by multiple reservations with different
    attendance statuses. It counts once per (class, date, time); a completed row
    takes precedence for that class, and the highest-status row represents it.
    """
    slots_by_coach = defaultdict(dict)
    fields = _SLOT_FIELDS + tuple(extra_fields)
    for values in lessons.order_by('pk').values_list(*fields).iterator():
        row = dict(zip(fields, values))
        if slot_seconds(row) > 0:
            add_workload_slot(slots_by_coach[row['reservation__preferred_coach_id']], row)
    return slots_by_coach


def slot_seconds(row):
    day = row['date']
    return int((datetime.combine(day, row['end_time']) - datetime.combine(day, row['start_time'])).total_seconds())


def slot_discipline(row):
    if row['course_template_id']:
        course_type_name = row['course_template__course_type__name']
        category_name = row['course_template__course_type__category__name']
    else:
        course_type_name = row['reservation__course_type__name']
        category_name = row['reservation__course_type__category__name']
    return report_discipline(category_name, course_type_name, row['course_type'], row['course_name'])


def add_workload_slot(slots, row):
    """Count one row (``_SLOT_FIELDS`` values) into one coach's slots."""
    duration = slot_seconds(row)
    if duration <= 0:
        return
    day, starts, ends = row['date'], row['start_time'], row['end_time']
    shared_id = row['reservation__shared_course_class_id']
    key = (shared_id, day, starts, ends) if shared_id else (row['pk'],)
    status = row['reservation__status']
    rank = (RANK_COMPLETED if status == 'completed'
            else RANK_PENDING if status == 'pending_coach_confirmation' else RANK_SCHEDULED)
    old = slots.get(key)
    if old is None:
        slots[key] = {
            'rank': rank, 'seconds': duration, 'specified': bool(row['reservation__is_preferred_coach']),
            'discipline': slot_discipline(row),
            'rows': 1, 'row': row,
        }
        return
    old['specified'] = old['specified'] or bool(row['reservation__is_preferred_coach'])
    old['rows'] += 1
    if rank > old['rank']:
        old['rank'], old['row'] = rank, row


def workload_resorts(tenant, campus_ids):
    resorts = Resorts.objects.filter(client=tenant)
    if campus_ids is not None:
        # A completed lesson corrected to another campus's resort stays reportable by its own campus.
        corrected = Reservation.objects.live().filter(
            group__client=tenant, group__campus_id__in=campus_ids, billing_resort_fixed=True,
        ).exclude(resort_id=None).values('resort_id')
        resorts = resorts.filter(Q(campuses__id__in=campus_ids) | Q(pk__in=corrected))
    return resorts.order_by('display_order', 'id').distinct()


def coach_workload(*, tenant, campus_ids, start, end, resort, schedule_statuses, can_view_settings):
    resorts = workload_resorts(tenant, campus_ids)
    report = {
        'start': start.isoformat(), 'end': end.isoformat(),
        'has_visible_dates': start <= end,
        'resorts': list(resorts.values('id', 'display_name')),
        'coaches': [],
    }
    if start > end:
        return report

    lessons = workload_lessons(
        tenant=tenant, campus_ids=campus_ids, start=start, end=end, resort=resort,
        schedule_statuses=schedule_statuses,
    )
    coaches = Coach.objects.filter(client=tenant)
    if campus_ids is not None:
        coaches = coaches.filter(campuses__id__in=campus_ids)
    if resort:
        coaches = coaches.filter(coachresort__resort=resort)

    slots_by_coach = workload_slots(lessons)

    roster_ids = set(coaches.values_list('pk', flat=True))
    coaches = Coach.objects.filter(client=tenant, pk__in=roster_ids | slots_by_coach.keys())
    campuses = Campus.objects.filter(client=tenant)
    if campus_ids is not None:
        campuses = campuses.filter(pk__in=campus_ids)
    if can_view_settings:
        coaches = coaches.prefetch_related(
            Prefetch('campuses', queryset=campuses.order_by('display_order', 'pk'), to_attr='report_campuses'),
            Prefetch('coachresort_set', queryset=CoachResort.objects.filter(resort__in=resorts).select_related(
                'resort',
            ).order_by('resort__display_order', 'pk'), to_attr='report_resorts'),
            Prefetch('course_levels', queryset=CoachCourseLevel.objects.filter(
                course_type__category__client=tenant,
            ).select_related('course_type').order_by('course_type__name', 'pk'), to_attr='report_courses'),
        )
    leave_days = defaultdict(set)
    for coach_id, first, last in CoachLeaveRequest.objects.filter(
        coach_id__in=roster_ids, status='approved', start_date__lte=end, end_date__gte=start,
    ).values_list('coach_id', 'start_date', 'end_date'):
        first, last = max(first, start), min(last, end)
        leave_days[coach_id].update(first + timedelta(days=offset) for offset in range((last - first).days + 1))

    season = _scheduling_season(tenant, roster_ids) if can_view_settings else None
    if season:
        report['scheduling_season'] = {
            'start': season['start'].isoformat(), 'end': season['end'].isoformat(),
            'band_hours': season['fairness'].band / 60,
        }

    for coach in coaches.order_by('name', 'pk'):
        slots = list(slots_by_coach.get(coach.pk, {}).values())
        on_roster = coach.pk in roster_ids
        discipline_seconds = dict.fromkeys(DISCIPLINES, 0)
        discipline_lessons = dict.fromkeys(DISCIPLINES, 0)
        for slot in slots:
            discipline_seconds[slot['discipline']] += slot['seconds']
            discipline_lessons[slot['discipline']] += 1
        report['coaches'].append({
            'id': coach.pk, 'name': coach.name,
            'lesson_count': len(slots),
            'assigned_seconds': sum(slot['seconds'] for slot in slots),
            'completed_seconds': sum(slot['seconds'] for slot in slots if slot['rank'] == RANK_COMPLETED),
            'pending_seconds': sum(slot['seconds'] for slot in slots if slot['rank'] == RANK_PENDING),
            'specified_seconds': sum(slot['seconds'] for slot in slots if slot['specified']),
            'discipline_seconds': discipline_seconds,
            'discipline_lessons': discipline_lessons,
            'leave_days': len(leave_days[coach.pk]) if on_roster else None,
            'settings': {
                'availability': coach.get_availability_status_display(),
                'auto_assignment_enabled': coach.auto_assignment_enabled,
                'customer_selectable': coach.customer_selectable,
                'is_support_coach': coach.is_support_coach,
                'schedule_visibility': coach.get_schedule_visibility_display(),
                'languages': [dict(Coach.LANGUAGE_CHOICES).get(code, code) for code in coach.languages],
                'assignment_score': coach.assignment_score,
                'hour_ratio': str(coach.hour_ratio),
                'snowboard_share_pct': coach.snowboard_share_pct,
                'season_seconds': season['fairness'].minutes[coach.pk, season['start']] * 60 if season else None,
                'season_adjusted_seconds': int(season['fairness'].adjusted_minutes(coach, season['start']) * 60)
                if season else None,
                'campuses': [campus.name for campus in coach.report_campuses],
                'resorts': [{
                    'id': link.resort_id, 'name': link.resort.display_name,
                    'priority': link.resort_priority, 'weight': link.assignment_score,
                    'auto_assignment_enabled': link.resort.auto_scheduling_enabled,
                } for link in coach.report_resorts],
                'courses': [{
                    'id': level.pk, 'name': level.course_type.name, 'order': level.course_order,
                    'ability_levels': normalize_ability_levels(level.ability_levels),
                    'price_level': level.get_price_level_display(),
                } for level in coach.report_courses],
            } if can_view_settings and on_roster else None,
        })
    report['coaches'].sort(key=lambda row: -row['assigned_seconds'])
    return report


def _scheduling_season(tenant, coach_ids):
    """Tenant-wide season totals exactly as automatic scheduling sees them."""
    from Client.tenant_settings import scheduler_fairness_settings
    from booking.season_fairness import display_season, load_season_fairness

    bounds = display_season(timezone.localdate(timezone=ZoneInfo('Asia/Taipei')), scheduler_fairness_settings(tenant))
    if bounds is None:
        return None
    fairness = load_season_fairness(tenant.pk, coach_ids, {}, seasons={bounds[0]: bounds[1]})
    return {'start': bounds[0], 'end': bounds[1], 'fairness': fairness}


_RESERVATION_STATUS_LABELS = dict(Reservation.STATUS_CHOICES)
_PAYMENT_STATUS_LABELS = dict(Payment.STATUS_CHOICES)


def coach_workload_lessons(*, tenant, coach, campus_ids, start, end, resort, schedule_statuses):
    """Lesson rows behind one coach's workload totals, with no student or contact data."""
    rows = []
    if start <= end:
        lessons = workload_lessons(
            tenant=tenant, campus_ids=campus_ids, start=start, end=end, resort=resort,
            schedule_statuses=schedule_statuses,
        ).filter(reservation__preferred_coach=coach).annotate(current_payment_status=F('payment_status'))
        slots = workload_slots(lessons, extra_fields=(
            'reservation__group_id', 'reservation__group__created_at', 'reservation__group__campus__name',
            'reservation__resort__display_name', 'current_payment_status',
        )).get(coach.pk, {}).values()
        for slot in slots:
            row = slot['row']
            created_at, group_id = row['reservation__group__created_at'], row['reservation__group_id']
            # Same display number as the order list (`sn` in admin serializers).
            created_day = f'{created_at:%Y%m%d}' if created_at else '00000000'
            status = row['reservation__status']
            payment = row['current_payment_status']
            rows.append({
                'booking_id': row['pk'],
                'date': row['date'].isoformat(),
                'start_time': row['start_time'].strftime('%H:%M'),
                'end_time': row['end_time'].strftime('%H:%M'),
                'seconds': slot['seconds'],
                'order_sn': f'{created_day}-{group_id:04d}',
                'campus': row['reservation__group__campus__name'] or '',
                'resort': row['reservation__resort__display_name'] or '',
                'course_name': row['course_name'] or row['course_template__course_type__name']
                or row['reservation__course_type__name'] or '',
                'discipline': slot['discipline'],
                'status': status,
                'status_label': _RESERVATION_STATUS_LABELS.get(status, status),
                'specified': slot['specified'],
                'payment_status': payment,
                'payment_status_label': _PAYMENT_STATUS_LABELS.get(payment, payment),
                'shared_class': row['reservation__shared_course_class_id'] is not None,
                'merged_rows': slot['rows'],
            })
    rows.sort(key=lambda item: (item['date'], item['start_time'], item['end_time'], item['booking_id']))
    return {
        'coach': {'id': coach.pk, 'name': coach.name},
        'start': start.isoformat(), 'end': end.isoformat(),
        'lessons': rows,
        'total_seconds': sum(item['seconds'] for item in rows),
    }


NO_RESORT_LABEL = '未填雪場'


def resort_daily(*, tenant, campus_ids, start, end, resort, schedule_statuses, include_unpaid=False):
    """Lessons and students per (lesson date, resort).

    Booking.date is the lesson's calendar date; the request's start/end are
    read as those dates (Asia/Taipei, same as the coach workload report).
    Uses the coach workload lesson rules. Default counts only orders whose
    latest payment is paid; include_unpaid also counts unpaid scheduled
    lessons that workload_lessons keeps (it still drops cancelled, expired or
    refunded unpaid, test, photo and soft-deleted rows).

    - lessons: a shared class counts once per (class, date, time); a private
      lesson once per booking (same key as workload_slots).
    - student_visits: sum of reservation.number_of_people over every lesson row.
    - distinct_students: number_of_people counted once per reservation per day,
      so a group taking a morning and an afternoon lesson counts once.
    """
    if start > end:
        return []
    lessons = workload_lessons(
        tenant=tenant, campus_ids=campus_ids, start=start, end=end, resort=resort,
        schedule_statuses=schedule_statuses,
    )
    if not include_unpaid:
        lessons = lessons.filter(payment_status='paid')
    fields = (
        'pk', 'reservation_id', 'reservation__shared_course_class_id', 'date', 'start_time', 'end_time',
        'reservation__resort_id', 'reservation__resort__display_name', 'reservation__resort__display_order',
        'reservation__number_of_people',
        'course_template_id', 'course_template__course_type__name', 'course_template__course_type__category__name',
        'reservation__course_type__name', 'reservation__course_type__category__name', 'course_type', 'course_name',
    )
    rows = {}
    for values in lessons.order_by('pk').values_list(*fields).iterator():
        row = dict(zip(fields, values))
        day = row['date']
        key = (day, row['reservation__resort_id'])
        entry = rows.get(key)
        if entry is None:
            entry = rows[key] = {
                'date': day,
                'resort_id': row['reservation__resort_id'],
                'resort': row['reservation__resort__display_name'] or NO_RESORT_LABEL,
                'order': row['reservation__resort__display_order'],
                'lesson_keys': {}, 'student_visits': 0, 'reservations': {},
                'visits_by_discipline': dict.fromkeys(DISCIPLINES, 0),
            }
        if row['course_template_id']:
            names = (row['course_template__course_type__category__name'], row['course_template__course_type__name'])
        else:
            names = (row['reservation__course_type__category__name'], row['reservation__course_type__name'])
        discipline = report_discipline(*names, row['course_type'], row['course_name'])
        shared_id = row['reservation__shared_course_class_id']
        lesson_key = (shared_id, row['start_time'], row['end_time']) if shared_id else (row['pk'],)
        entry['lesson_keys'].setdefault(lesson_key, discipline)
        people = row['reservation__number_of_people'] or 0
        entry['student_visits'] += people
        entry['visits_by_discipline'][discipline] += people
        entry['reservations'][row['reservation_id']] = people
    result = []
    for entry in sorted(rows.values(), key=lambda item: (
        item['date'], item['resort_id'] is None, item['order'] if item['order'] is not None else 0, item['resort'],
    )):
        by_discipline = dict.fromkeys(DISCIPLINES, 0)
        for discipline in entry['lesson_keys'].values():
            by_discipline[discipline] += 1
        result.append({
            'date': entry['date'].isoformat(),
            'resort_id': entry['resort_id'],
            'resort': entry['resort'],
            'lessons': len(entry['lesson_keys']),
            'student_visits': entry['student_visits'],
            'distinct_students': sum(entry['reservations'].values()),
            'lessons_by_discipline': by_discipline,
            'student_visits_by_discipline': entry['visits_by_discipline'],
        })
    return result
