"""Temporary hosted SQLite reproduction of the 224 review measurements."""
import random
from statistics import median
from time import perf_counter
from collections import Counter, defaultdict
from datetime import time, timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from Coach.models import Coach, CoachCourseLevel, CoachLeaveRequest, CoachResort
from Coursekit.models import CourseSession
from Resorts.models import Resorts
from booking.capacity import Slot
from booking.designated_coach_transfer import CoachTransferPlanner
from booking.models import Booking, Reservation, ReservationGroup

from .tests_designated_coach_transfer import TransferFixture

PARTS = ((9, 13), (13, 17), (9, 17))
LEVELS = ['no_exp', 'level1', 'level2', 'level3']


def hit(a, b):
    return a[0] == b[0] and a[1] < b[2] and b[1] < a[2]


def best_total(orders, busy):
    options = [[c for c in who if not any(hit(s, b) for s in slots for b in busy[c])] for slots, who in orders]
    taken, best = defaultdict(list), 0

    def go(i, n):
        nonlocal best
        if n + len(orders) - i <= best:
            return
        if i == len(orders):
            best = n
            return
        for c in options[i]:
            if not any(hit(s, t) for s in orders[i][0] for t in taken[c]):
                taken[c] += orders[i][0]
                go(i + 1, n + 1)
                del taken[c][-len(orders[i][0]):]
        go(i + 1, n)
    go(0, 0)
    return best


def best_split(orders, busy):
    """Like best_total, but an order may change coach once, between days, as the product's scheduler allows."""
    taken, best = defaultdict(list), 0

    def ok(c, slots):
        return not any(hit(s, b) for s in slots for b in busy[c]) and not any(hit(s, t) for s in slots for t in taken[c])

    def go(i, n):
        nonlocal best
        if n + len(orders) - i <= best:
            return
        if i == len(orders):
            best = n
            return
        slots, who = orders[i]
        for cut in range(len(slots)):
            for c in who:
                for d in (who if cut else [None]):
                    if d == c or not ok(c, slots[cut:]) or (cut and not ok(d, slots[:cut])):
                        continue
                    taken[c] += slots[cut:]
                    if cut:
                        taken[d] += slots[:cut]
                    go(i + 1, n + 1)
                    del taken[c][-len(slots[cut:]):]
                    if cut:
                        del taken[d][-cut:]
        go(i + 1, n)
    go(0, 0)
    return best


class HostedPreMainProbe(TransferFixture, TestCase):
    @classmethod
    def setUpClass(cls):
        if connection.vendor != 'sqlite':
            from unittest import SkipTest
            raise SkipTest('224 hosted benchmark only needs SQLite')
        super().setUpClass()
    def order(self, coach, slots, **fields):
        group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus, user=self.old_member)
        row = Reservation.objects.create(group=group, course_type=self.kind, course_template=self.template, preferred_coach=coach, **fields)
        for day, start, end in slots:
            Booking.objects.create(reservation=row, course_template=self.template, date=day, start_time=start, end_time=end,
                                   is_scheduled=bool(coach))
        return row

    def test_random(self):
        rng = random.Random(224320)
        other = Resorts.objects.create(client=self.tenant, name='R2', display_name='R2', auto_scheduling_enabled=False)
        self.campus.resorts.add(other); self.template.resorts.add(other)
        days = [self.day + timedelta(days=n) for n in range(4)]
        seen, examples = Counter(), []

        def lessons(most):
            first, length = rng.randint(0, 3), rng.randint(1, most)
            part = rng.choice(PARTS)
            return [(d, time(part[0]), time(part[1])) for d in days[first:first + length]]

        for _ in range(1010):
            Booking.all_objects.all().delete(); Reservation.all_objects.all().delete()
            CoachLeaveRequest.objects.all().delete(); Coach.objects.filter(client=self.tenant).delete()
            coaches = []
            for n in range(rng.randint(3, 6)):
                coach = Coach.objects.create(
                    client=self.tenant, name=f'c{n}', languages=rng.choice((['zh'], ['zh', 'en'], ['zh', 'yue'], ['en'], ['zh', 'en', 'yue'])),
                    availability_status='active' if n == 0 else rng.choice(('active',) * 5 + ('passive', 'unavailable')),
                    auto_assignment_enabled=n == 0 or rng.random() < .9)
                coach.campuses.add(self.campus)
                coach.top = rng.randint(1, 3)
                CoachCourseLevel.objects.create(coach=coach, course_type=self.kind, ability_levels=LEVELS[:coach.top + 1])
                coach.at = {self.resort.pk} if n == 0 else {r.pk for r in (self.resort, other) if rng.random() < .75}
                for resort_id in coach.at:
                    CoachResort.objects.create(coach=coach, resort_id=resort_id)
                coach.off = {rng.choice(days)} if n and rng.random() < .15 else set()
                for day in coach.off:
                    CoachLeaveRequest.objects.create(coach=coach, start_date=day, end_date=day, status='approved')
                coaches.append(coach)
            a, busy = coaches[0], defaultdict(list)
            original_slots = lessons(3)
            language, level = rng.choice(a.languages), rng.randint(0, a.top)
            original = self.order(a, original_slots, resort=self.resort, language=language, max_ability_level=LEVELS[level],
                                  status='auto_assigned', assignment_unpublished_until=timezone.now() + timedelta(days=10))
            busy[a.pk] += original_slots
            for coach in coaches[1:]:
                slots = lessons(2)
                if rng.random() < .35:
                    self.order(coach, slots, resort=self.resort, language='zh', max_ability_level='no_exp', status='auto_assigned', scheduling_locked=True)
                    busy[coach.pk] += slots
            for coach in coaches:
                busy[coach.pk] += [(day, time(0), time(23, 59)) for day in coach.off]

            def who(want, need, resort):
                return [c.pk for c in coaches if want in c.languages and c.top >= need and resort.pk in c.at
                        and c.availability_status != 'unavailable' and c.auto_assignment_enabled]
            orders = []
            for _ in range(rng.randint(1, 5)):
                want, need, resort, slots = rng.choice(('zh', 'zh', 'en', 'yue')), rng.randint(0, 3), rng.choice((self.resort, self.resort, other)), lessons(3)
                self.order(None, slots, resort=resort, language=want, max_ability_level=LEVELS[need], status='created')
                orders.append((slots, who(want, need, resort)))
            wanted = rng.choice(original_slots)
            before = best_total(orders, busy)
            good = {}
            for coach in coaches[1:]:
                if (coach.pk in who(language, level, self.resort) and coach.availability_status == 'active'
                        and not any(hit(s, b) for s in original_slots for b in busy[coach.pk])):
                    after = defaultdict(list, {k: list(v) for k, v in busy.items()})
                    after[a.pk] = [s for s in after[a.pk] if s not in original_slots] + [wanted]
                    after[coach.pk] += original_slots
                    good[coach.pk] = best_total(orders, after) >= before
            plan = CoachTransferPlanner(self.tenant).plan([(Slot(self.template, *wanted), self.resort.name, a.pk)])
            moved = plan[0].coach_id if plan else None
            short = before < sum(bool(w) for _, w in orders)
            seen['states'] += 1
            if moved is not None:
                seen['allowed'] += 1
                seen['ALLOWED BUT WRONG (harm or not qualified)'] += not good.get(moved, False)
                if not good.get(moved, False):
                    names = {c.pk: c.name for c in coaches}
                    fmt = lambda slots: [f'd{(x[0] - days[0]).days} {x[1]:%H}-{x[2]:%H}' for x in slots]
                    print('\nWRONG? state', seen['states'], 'moved to', names[moved], 'in my candidates', moved in good,
                          '| original', language, LEVELS[level], fmt(original_slots), '| wanted', fmt([wanted]))
                    for c in coaches:
                        print('   coach', c.name, c.languages, 'top', c.top, c.availability_status, 'auto', c.auto_assignment_enabled,
                              'at', sorted(c.at), 'off', [(d - days[0]).days for d in c.off], 'busy', fmt([b for b in busy[c.pk]]))
                    for slots, w in orders:
                        print('   waiting', fmt(slots), [names[x] for x in w])
                    after = defaultdict(list, {k: list(v) for k, v in busy.items()})
                    after[a.pk] = [x for x in after[a.pk] if x not in original_slots] + [wanted]
                    after[moved] += original_slots
                    planner = CoachTransferPlanner(self.tenant)
                    planner.plan([(Slot(self.template, *wanted), self.resort.name, a.pk)])
                    print('   mine: before', before, 'after', best_total(orders, after), '| with one coach change allowed:', best_split(orders, busy), best_split(orders, after))
                    seen['of those, still wrong when an order may change coach once'] += best_split(orders, after) < best_split(orders, busy)
                    for w in planner.waiting:
                        print('   planner waiting', fmt(w.slots), sorted(names[x] for x in w.coaches))
            elif any(good.values()):
                seen['refused although a harmless coach exists, no shortage before' if not short
                     else 'refused although a harmless coach exists, waiting orders already short'] += 1
                examples.append((before, orders, wanted, good))
            else:
                seen['correctly refused'] += 1
        print('\n[random database states]', dict(seen))
        for row in examples[:2]:
            print('   example', row)

    def test_queries(self):
        month = (self.day.replace(day=1) + timedelta(days=32)).replace(day=1)
        for start, end in ((13, 17), (9, 17)):
            CourseSession.objects.create(template=self.template, start_time=time(start), end_time=time(end))
        for n in range(12):
            self.add_coach(f'k{n}')
        url = f'/booking/snowland/api/course-templates/{self.template.pk}/available-dates/'
        params = {'month': month.strftime('%Y-%m'), 'resort': self.resort.name, 'coach_id': self.scheduled_coach.pk}
        session = self.template.sessions.get(start_time=time(9), end_time=time(13))
        roster_url = '/booking/snowland/api/coaches/'
        api = self.api_for(self.member)
        print()
        made_days = made_orders = 0
        for busy_days, waiting in ((4, 0), (4, 12), (8, 12), (8, 40), (27, 40), (27, 120)):
            for n in range(made_days, busy_days):
                self.original_reservation(self.scheduled_coach, days=(month + timedelta(days=n),))
                row = Reservation.objects.latest('pk')
                row.bookings.update(end_time=time(17))
            for n in range(made_orders, waiting):  # half-day, full-day and three-day waiting orders
                part = PARTS[n % 3]
                self.order(None, [(month + timedelta(days=(n * 5) % 24 + s), time(part[0]), time(part[1])) for s in range(1 + n % 3)],
                           resort=self.resort, language='zh', max_ability_level='no_exp', status='created')
            made_days, made_orders = busy_days, waiting
            roster_params = {
                'resort': self.resort.name, 'courseTemplate': self.template.pk, 'campus_id': self.campus.pk,
                'courseDates': month.isoformat(), 'timeSlot': session.pk, 'abilityLevel': 'no_exp', 'language': 'zh',
            }
            # Warm each path and then record an equal number of samples for both versions.
            for label, path, filter_params in (('calendar', url, params), ('roster', roster_url, roster_params)):
                api.get(path, filter_params)
                elapsed, counts = [], []
                for _ in range(3):
                    with CaptureQueriesContext(connection) as queries:
                        started = perf_counter()
                        response = api.get(path, filter_params)
                        elapsed.append(perf_counter() - started)
                    counts.append(len(queries))
                    self.assertEqual(response.status_code, 200, response.data)
                if label == 'calendar':
                    offered = sum(str(month + timedelta(days=n)) in response.data['available_dates'] for n in range(busy_days))
                else:
                    offered = self.scheduled_coach.pk in {row['pk'] for row in response.data['coach_list']}
                print(f'[224 metrics] {label} busy={busy_days} waiting={waiting} queries={counts} median={median(elapsed):.3f}s A={offered}', flush=True)
