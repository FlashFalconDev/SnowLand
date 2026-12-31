"""Option prices share one request's reads (speed) without changing any amount (same quotes), and show
the designation difference only when asked."""
import json
import os
from contextlib import nullcontext
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from API import order_amendment_option_prices as module
from API.tests_order_amendment_breakdown import OrderAmendmentBreakdownTests as Base
from Coach.models import Coach, CoachCourseLevel, CoachResort
from Coursekit.models import CoursePricing, CourseTemplate
from Resorts.models import EquipmentAssistanceTimeSlot, EquipmentPricingTier, ResortFee


class OptionPricesSharedReadsTests(TestCase):
    # The fixtures and helpers of the breakdown tests, without running its tests again.
    staff = Base.staff
    draft = Base.draft
    preview = Base.preview
    prices_for = Base.prices_for

    def setUp(self):
        Base.setUp(self)
        ResortFee.objects.create(resort=self.resort_a, fee_type='coach_director', price=2600)
        for index in range(19):
            coach = Coach.objects.create(client=self.tenant, name=f'QA教練{index}', languages=['zh'],
                                         customer_selectable=index != 17)
            coach.campuses.add(self.campus_a)
            CoachResort.objects.create(coach=coach, resort=self.resort_a)
            CoachCourseLevel.objects.create(
                coach=coach, course_type=self.reservation.course_type,
                price_level='director' if index % 4 == 0 else 'Lv1', ability_levels=['no_exp'])
        self.coaches = list(Coach.objects.filter(client=self.tenant).order_by('pk'))
        self.director = Coach.objects.get(name='QA教練0')
        self.booking.course_template = self.template
        self.booking.save()
        full = CourseTemplate.objects.create(course_type=self.template.course_type, name='QA全天',
                                             duration_hours=6, max_capacity=4)
        full.resorts.add(self.resort_a)
        CoursePricing.objects.create(resort=self.resort_a, base_price_off_peak=18000, peak_season_surcharge=0,
                                     additional_person_fee=0, max_capacity=4).templates.add(full)
        EquipmentPricingTier.objects.create(resort=self.resort_a, min_people=1, max_people=4, price=350)
        EquipmentAssistanceTimeSlot.objects.create(resort=self.resort_a, label='QA協助')

    def everything(self, designated=False):
        """All three menus, plus the designation difference for every coach (what the old menu returned)."""
        if designated:
            self.reservation.is_preferred_coach = True
            self.reservation.preferred_coach = self.coaches[1]
            self.reservation.save()
        coaches = self.prices_for('coaches')
        reprice = {}
        for coach in self.coaches:
            response = self.api.get(self.url_prices, {
                'reservation_id': self.reservation.pk, 'field': 'coach_reprice', 'coach_id': coach.pk})
            self.assertEqual(response.status_code, 200, response.data)
            reprice.update(response.data['data']['coach_reprice'])
        return json.dumps({'coaches': coaches, 'reprice': reprice, 'equipment': self.prices_for('equipment'),
                           'templates': self.prices_for('templates', self.booking.pk)}, sort_keys=True)

    def test_shared_reads_give_the_same_amounts_as_reading_every_time(self):
        for designated in (False, True):
            with self.subTest(designated=designated):
                shared = self.everything(designated)
                with patch.object(module, 'shared_quote_reads', nullcontext):
                    separate = self.everything(designated)
                self.assertEqual(shared, separate)
                self.assertIn('2600', shared)  # director level coaches are priced at their own fee

    def test_dump_for_before_after_comparison(self):
        if not os.environ.get('PRICE_DUMP'):
            self.skipTest('manual before/after comparison')
        with open(os.environ['PRICE_DUMP'], 'w', encoding='utf8') as handle:
            handle.write(self.everything(False) + '\n' + self.everything(True))

    def test_designation_difference_is_priced_only_on_request(self):
        coaches = self.prices_for('coaches')
        self.assertEqual(coaches['coach_reprice'], {})
        self.assertEqual(len(coaches['coaches']), 19)  # one is not open to designation
        coach = self.director
        response = self.api.get(self.url_prices, {
            'reservation_id': self.reservation.pk, 'field': 'coach_reprice', 'coach_id': coach.pk})
        self.assertEqual(response.data['data']['coach_reprice'], {str(coach.pk): 2600})
        self.assertEqual(response.data['data']['coaches'], {})
        # Each coach's own quote, taken by itself, gives the same amount.
        self.assertEqual(self.preview(self.draft(
            is_preferred_coach=True, preferred_coach_id=coach.pk, reprice_coach_fee=True))['difference_amount'], 2600)
        self.assertEqual(self.api.get(self.url_prices, {
            'reservation_id': self.reservation.pk, 'field': 'coach_reprice'}).status_code, 400)
        self.assertEqual(self.api.get(self.url_prices, {
            'reservation_id': self.reservation.pk, 'field': 'coach_reprice', 'coach_id': 'x'}).status_code, 400)

    def test_designation_difference_keeps_the_permission_gate(self):
        finance_only = self.staff('qa-reprice-finance', ['order_payments'])
        response = finance_only.get(self.url_prices, {
            'reservation_id': self.reservation.pk, 'field': 'coach_reprice', 'coach_id': self.director.pk})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('2600', json.dumps(getattr(response, 'data', {})))

    def test_menu_query_count_does_not_grow_with_the_number_of_coaches(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.prices_for('coaches')
            return len(queries)

        full = count()
        Coach.objects.exclude(pk__in=[c.pk for c in self.coaches[:3]]).delete()
        few = count()
        self.assertLess(full, 100)
        # Only the per-coach candidate lookup remains: one query per coach.
        self.assertLessEqual(full - few, 17 * 2)

    def test_coach_menu_shares_legacy_equipment_lookup(self):
        slot = EquipmentAssistanceTimeSlot.objects.get(resort=self.resort_a, label='QA協助')
        self.reservation.equipment = 'purchaseAssistanceTime'
        self.reservation.equipment_assistance_time_slot = slot
        self.reservation.need_equipment = True
        self.reservation.equipment_rental_fee = 350
        self.reservation.save(recalculate_fees=False)
        with CaptureQueriesContext(connection) as queries:
            prices = self.prices_for('coaches')
        self.assertEqual(len(prices['coaches']), 19)
        history_reads = [query for query in queries if 'one_time_charge_allocations' in query['sql']
                         and 'IS NULL' in query['sql']]
        self.assertEqual(len(history_reads), 1)

    def test_reads_are_not_kept_between_requests(self):
        before = self.prices_for('coaches')['coaches'][str(self.director.pk)]
        ResortFee.objects.filter(resort=self.resort_a, fee_type='coach_director').update(price=3100)
        self.reservation.is_preferred_coach = False
        self.reservation.save()
        after = self.api.get(self.url_prices, {
            'reservation_id': self.reservation.pk, 'field': 'coach_reprice', 'coach_id': self.director.pk,
        }).data['data']['coach_reprice'][str(self.director.pk)]
        self.assertEqual(after, 3100)
        self.assertEqual(before, 0)
