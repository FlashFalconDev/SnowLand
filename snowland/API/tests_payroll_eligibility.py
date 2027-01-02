from datetime import timedelta

from django.db import transaction
from rest_framework.test import APIClient
from django.test import TestCase

from API.tests_payroll_cross_period import DECEMBER, JANUARY, PayrollCrossPeriodSetup
from Coach.models import Coach, CoachPayRule, PayrollCourseSupplement, PayrollStatement
from Coach.payroll import add_payroll_adjustment, calculate_payroll_statement
from Coach.payroll_eligibility import RECALCULATE, SOURCE_KEY
from Coach.payroll_review import withdraw_statement
from Coursekit.models import CourseTemplate
from Resorts.models import Campus
from booking.models import Booking, Reservation, ReservationGroup, SharedCourseClass
from booking.operations import record_order_revision


class PayrollEligibilityTests(PayrollCrossPeriodSetup, TestCase):
    def test_publish_requires_recalculation_after_lesson_changes(self):
        another = Reservation.objects.create(group=self.group, preferred_coach=self.coach, status='completed')
        different_coach = Coach.objects.create(client=self.client_tenant, name='QA replacement')
        for change in ('group', 'coach', 'day', 'cancel'):
            with self.subTest(change=change), transaction.atomic():
                draft = self.calculate(DECEMBER)
                if change == 'group':
                    Booking.objects.filter(pk=self.booking_1.pk).update(reservation=another)
                elif change == 'coach':
                    Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=different_coach)
                elif change == 'day':
                    Booking.objects.filter(pk=self.booking_1.pk).update(date=DECEMBER[1] - timedelta(days=1))
                else:
                    Reservation.objects.filter(pk=self.reservation.pk).update(status='cancelled')
                with self.assertRaisesMessage(ValueError, '請重新計算草稿'):
                    self.publish(draft)
                draft.refresh_from_db()
                self.assertEqual(draft.status, 'draft')
                transaction.set_rollback(True)

    def calculate_for(self, coach, campus, period=DECEMBER):
        return calculate_payroll_statement(coach=coach, campus=campus, period_start=period[0], period_end=period[1])

    def test_effective_payroll_reserves_work_when_schedule_changes(self):
        spare = Coach.objects.create(client=self.client_tenant, name='QA replacement')
        CoachPayRule.objects.create(coach=spare, discipline='snowboard', hourly_rate=1000, specified_fee=500)
        west = Campus.objects.create(client=self.client_tenant, name='QA West', code='west')
        for change in ('coach', 'day', 'campus', 'group'):
            with self.subTest(change=change), transaction.atomic():
                draft = self.publish(self.calculate(DECEMBER))
                original_pay = draft.course_pay
                self.assertGreater(original_pay, 0)
                original_lines = list(draft.lines.order_by('id').values())
                coach, campus, period = self.coach, self.campus, DECEMBER
                if change == 'coach':
                    Reservation.objects.filter(pk=self.reservation.pk).update(preferred_coach=spare)
                    coach = spare
                elif change == 'day':
                    Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0])
                    period = JANUARY
                elif change == 'campus':
                    ReservationGroup.objects.filter(pk=self.group.pk).update(campus=west)
                    campus = west
                else:
                    group = ReservationGroup.objects.create(client=self.client_tenant, campus=west)
                    another = Reservation.objects.create(group=group, preferred_coach=self.coach,
                        status='completed', course_type=self.course_type, coach_fee=1000)
                    Booking.objects.filter(pk=self.booking_1.pk).update(reservation=another)
                    campus = west
                result = self.calculate_for(coach, campus, period)
                self.assertFalse(result.lines.filter(booking=self.booking_1, line_type__in=('course', 'specified')).exists())
                self.assertEqual(list(draft.lines.order_by('id').values()), original_lines)
                transaction.set_rollback(True)

    def test_distinct_original_coaches_have_separate_shared_work(self):
        spare = Coach.objects.create(client=self.client_tenant, name='QA Co-instructor')
        CoachPayRule.objects.create(coach=spare, discipline='snowboard', hourly_rate=1000)
        template = CourseTemplate.objects.create(course_type=self.course_type, name='QA Shared', duration_hours=2)
        for original_coach, legacy in ((self.coach, False), (spare, False), (self.coach, True), (spare, True)):
            with self.subTest(original_coach=original_coach, legacy=legacy), transaction.atomic():
                shared = SharedCourseClass.objects.create(client=self.client_tenant, campus=self.campus,
                    resort=self.resort, template=template, date=DECEMBER[1], start_time=self.booking_1.start_time,
                    end_time=self.booking_1.end_time, ability_level='no_exp', status='ready')
                group = ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus)
                another = Reservation.objects.create(group=group, preferred_coach=original_coach,
                    status='manually_assigned' if legacy else 'completed', course_type=self.course_type,
                    shared_course_class=shared)
                alias = Booking.objects.create(reservation=another, date=DECEMBER[1],
                    start_time=self.booking_1.start_time, end_time=self.booking_1.end_time, course_name='QA 單板')
                Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
                record_order_revision(group, user=self.user, reason='QA shared course assignment')
                paid = self.publish(self.calculate(DECEMBER))
                if legacy:
                    line = paid.lines.get(line_type='course')
                    line.metadata.pop(SOURCE_KEY)
                    line.save(update_fields=['metadata'])
                Reservation.objects.filter(pk=another.pk).update(preferred_coach=spare, status='completed')
                result = self.calculate_for(spare, self.campus)
                self.assertEqual(result.lines.filter(line_type='course', booking=alias).count(), int(original_coach == spare))
                transaction.set_rollback(True)

    def shared_order(self, shared, coach, status='completed'):
        group = ReservationGroup.objects.create(client=self.client_tenant, campus=self.campus)
        reservation = Reservation.objects.create(group=group, preferred_coach=coach, status=status,
            course_type=self.course_type, shared_course_class=shared)
        lesson = Booking.objects.create(reservation=reservation, date=shared.date, start_time=shared.start_time,
            end_time=shared.end_time, course_name='QA 單板')
        record_order_revision(group, user=self.user, reason='QA shared course assignment')
        return reservation, lesson

    def shared_class(self, day=DECEMBER[1]):
        template = CourseTemplate.objects.create(course_type=self.course_type, name='QA Shared', duration_hours=2)
        return SharedCourseClass.objects.create(client=self.client_tenant, campus=self.campus, resort=self.resort,
            template=template, date=day, start_time=self.booking_1.start_time, end_time=self.booking_1.end_time,
            ability_level='no_exp', status='ready')

    def publish_shared(self, shared, *, legacy):
        Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
        paid = self.publish(self.calculate(DECEMBER))
        if legacy:
            line = paid.lines.get(line_type='course')
            line.metadata.pop(SOURCE_KEY)
            line.save(update_fields=['metadata'])

    def test_unpaid_part_of_a_shared_class_is_paid_to_the_coach_who_took_it_over(self):
        spare, substitute = (Coach.objects.create(client=self.client_tenant, name=f'QA coach {n}') for n in range(2))
        CoachPayRule.objects.create(coach=substitute, discipline='snowboard', hourly_rate=1000)
        for legacy in (False, True):
            with self.subTest(legacy=legacy), transaction.atomic():
                shared = self.shared_class()
                reservation, lesson = self.shared_order(shared, spare)
                self.publish_shared(shared, legacy=legacy)
                Reservation.objects.filter(pk=reservation.pk).update(preferred_coach=substitute)
                result = self.calculate_for(substitute, self.campus)
                self.assertEqual(result.lines.filter(line_type='course', booking=lesson).count(), 1)
                transaction.set_rollback(True)

    def test_order_absent_from_a_paid_shared_class_is_paid_when_taught_later(self):
        spare = Coach.objects.create(client=self.client_tenant, name='QA coach')
        CoachPayRule.objects.create(coach=spare, discipline='snowboard', hourly_rate=1000)
        for legacy in (False, True):
            for coach in (self.coach, spare):
                for target in ('private', 'another class', 'same class'):
                    with self.subTest(legacy=legacy, coach=coach, target=target), transaction.atomic():
                        shared = self.shared_class()
                        reservation, lesson = self.shared_order(shared, self.coach, 'manually_assigned')
                        self.publish_shared(shared, legacy=legacy)
                        Booking.objects.filter(pk=lesson.pk).update(date=JANUARY[0] + timedelta(days=5))
                        Reservation.objects.filter(pk=reservation.pk).update(
                            preferred_coach=coach, status='completed', shared_course_class={
                                'private': None, 'another class': self.shared_class(JANUARY[0] + timedelta(days=5)),
                                'same class': shared,
                            }[target],
                        )
                        result = self.calculate_for(coach, self.campus, JANUARY)
                        self.assertEqual(result.lines.filter(line_type='course', booking=lesson).count(), 1)
                        transaction.set_rollback(True)

    def test_paid_shared_class_moved_as_a_whole_is_not_paid_again_for_a_late_completion(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), transaction.atomic():
                shared = self.shared_class()
                reservation, lesson = self.shared_order(shared, self.coach, 'manually_assigned')
                self.publish_shared(shared, legacy=legacy)
                day = JANUARY[0] + timedelta(days=5)
                SharedCourseClass.objects.filter(pk=shared.pk).update(date=day)
                Booking.objects.filter(reservation__shared_course_class=shared).update(date=day)
                Reservation.objects.filter(pk=reservation.pk).update(status='completed')
                self.assertFalse(self.calculate(JANUARY).lines.filter(
                    line_type='course', booking__reservation__shared_course_class=shared).exists())
                transaction.set_rollback(True)

    def test_existing_draft_without_source_must_be_calculated_once_before_sending(self):
        draft = self.calculate(DECEMBER)
        line = draft.lines.get(line_type='course')
        line.metadata.pop(SOURCE_KEY)
        line.save(update_fields=['metadata'])
        with self.assertRaisesMessage(ValueError, '系統更新前計算的'):
            self.publish(draft)
        self.assertEqual(self.publish(self.calculate(DECEMBER)).status, 'review')

    def test_adjustment_only_draft_needs_recalculation_when_a_lesson_is_completed(self):
        Reservation.objects.filter(pk=self.reservation.pk).update(status='manually_assigned')
        draft = self.calculate(DECEMBER)
        adjustment = add_payroll_adjustment(statement=draft, description='QA allowance', amount=200)
        self.assertEqual(list(draft.lines.values_list('line_type', flat=True)), ['adjustment'])
        draft.refresh_from_db()

        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')
        with self.assertRaisesMessage(ValueError, RECALCULATE):
            self.publish(draft)
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'draft')

        updated = self.publish(self.calculate(DECEMBER))
        self.assertEqual(updated.status, 'review')
        self.assertTrue(updated.lines.filter(pk=adjustment.pk, total_amount=200).exists())
        self.assertTrue(updated.lines.filter(booking=self.booking_1, line_type='course').exists())

    def test_unchanged_withdrawn_draft_can_be_sent_again(self):
        first = self.publish(self.calculate(DECEMBER))
        withdrawn = withdraw_statement(first)
        self.assertEqual(self.publish(withdrawn).status, 'review')

    def test_manager_allowance_is_not_repeated_for_a_lesson_already_paid(self):
        CoachPayRule.objects.filter(coach=self.coach).update(supervisor_allowance=3000)
        Booking.objects.filter(pk=self.booking_2.pk).update(is_deleted=True)
        self.assertEqual(self.publish(self.calculate(DECEMBER)).supervisor_allowance, 3000)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0])
        self.assertEqual(self.calculate(JANUARY).total_amount, 0)

    def test_supplement_and_payroll_recognize_each_other(self):
        from Coach.payroll_supplements import available_supplement_bookings, verify_course_supplement

        def seal(booking):
            record_order_revision(self.group, user=self.user, reason='QA', completed_reservation_id=self.reservation.pk,
                                  completed_lessons=[{'booking_id': booking.pk}])
        with transaction.atomic():
            self.publish(self.calculate(DECEMBER))
            january = self.publish(self.calculate(JANUARY))
            PayrollStatement.objects.filter(pk=january.pk).update(status='confirmed')
            Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0] + timedelta(days=3))
            seal(self.booking_1)
            january.refresh_from_db()
            self.assertEqual(available_supplement_bookings(january), [])
            with self.assertRaisesMessage(ValueError, '不可重複補計'):
                verify_course_supplement(source_statement=january, booking_id=self.booking_1.pk, amount=2000,
                                         note='QA', actor=self.user)
            transaction.set_rollback(True)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0] + timedelta(days=3))
        january = self.calculate(JANUARY)
        january.lines.filter(booking=self.booking_1).delete()
        PayrollStatement.objects.filter(pk=january.pk).update(status='confirmed')
        seal(self.booking_1)
        january.refresh_from_db()
        verify_course_supplement(source_statement=january, booking_id=self.booking_1.pk, amount=2000, note='QA', actor=self.user)
        Booking.objects.filter(pk=self.booking_1.pk).update(date=DECEMBER[1])
        self.assertFalse(self.calculate(DECEMBER).lines.filter(booking=self.booking_1, line_type='course').exists())

    def test_shared_class_supplement_covers_its_coach_after_the_class_moves(self):
        from Coach.payroll_supplements import verify_course_supplement

        shared = self.shared_class()
        Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
        Booking.objects.filter(pk=self.booking_2.pk).update(is_deleted=True)
        self.shared_order(shared, self.coach)
        spare = Coach.objects.create(client=self.client_tenant, name='QA co-instructor')
        CoachPayRule.objects.create(coach=spare, discipline='snowboard', hourly_rate=1000)
        _, other_lesson = self.shared_order(shared, spare)
        record_order_revision(self.group, user=self.user, reason='QA seal', completed_reservation_id=self.reservation.pk,
                              completed_lessons=[{'booking_id': self.booking_1.pk}])

        december = self.calculate(DECEMBER)
        december.lines.filter(line_type='course').delete()
        PayrollStatement.objects.filter(pk=december.pk).update(status='confirmed')
        verify_course_supplement(source_statement=december, booking_id=self.booking_1.pk, amount=2000,
                                 note='QA', actor=self.user)

        day = JANUARY[0] + timedelta(days=5)
        SharedCourseClass.objects.filter(pk=shared.pk).update(date=day)
        Booking.objects.filter(reservation__shared_course_class=shared, is_deleted=False).update(date=day)
        self.assertFalse(self.calculate(JANUARY).lines.filter(line_type='course').exists())
        second_coach = self.calculate_for(spare, self.campus, JANUARY)
        self.assertEqual(list(second_coach.lines.filter(line_type='course').values_list('booking_id', flat=True)),
                         [other_lesson.pk])

    def test_finance_can_supplement_another_coach_registered_after_the_class_was_paid(self):
        from Coach.payroll_supplements import available_supplement_bookings, verify_course_supplement

        shared = self.shared_class()
        Reservation.objects.filter(pk=self.reservation.pk).update(shared_course_class=shared)
        Booking.objects.filter(pk=self.booking_2.pk).update(is_deleted=True)
        spare = Coach.objects.create(client=self.client_tenant, name='QA co-instructor')
        CoachPayRule.objects.create(coach=spare, discipline='snowboard', hourly_rate=1000)
        other = self.calculate_for(spare, self.campus, DECEMBER)
        self.publish(self.calculate(DECEMBER))
        PayrollStatement.objects.filter(status__in=('draft', 'review')).update(status='confirmed')
        order, lesson = self.shared_order(shared, spare)
        Booking.objects.filter(pk=lesson.pk).update(is_scheduled=True)
        record_order_revision(order.group, user=self.user, reason='QA seal', completed_reservation_id=order.pk,
                              completed_lessons=[{'booking_id': lesson.pk}])

        other.refresh_from_db()
        self.assertEqual([row.pk for row in available_supplement_bookings(other)], [lesson.pk])
        verify_course_supplement(source_statement=other, booking_id=lesson.pk, amount=2000, note='QA', actor=self.user)
        self.assertEqual(available_supplement_bookings(other), [])

    def test_old_inactive_statement_does_not_reserve_work(self):
        old = self.publish(self.calculate(DECEMBER))
        withdraw_statement(old)
        self.assertGreater(self.calculate(DECEMBER).course_pay, 0)
        PayrollStatement.objects.filter(pk=old.pk).update(is_deleted=True, status='paid')
        Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0])
        new = self.calculate(JANUARY)
        self.assertTrue(new.lines.filter(booking=self.booking_1, line_type='course').exists())


class PayrollSupplementAwardTests(PayrollCrossPeriodSetup, TestCase):
    def setUp(self):
        super().setUp()
        Booking.objects.filter(pk__in=(self.booking_1.pk, self.booking_2.pk)).update(is_scheduled=True)
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed', coach_fee=1000)
        self.reservation.refresh_from_db()
        self.statement = PayrollStatement.objects.create(coach=self.coach, campus=self.campus,
            period_start=DECEMBER[0], period_end=DECEMBER[1], status='confirmed')

    def options(self, booking_id):
        from Coach.payroll_supplements import available_supplement_bookings, supplement_amounts

        available = available_supplement_bookings(self.statement)
        quote = supplement_amounts(self.statement, available)[booking_id]
        return {award['kind']: award for award in quote['award_options']}

    def supplement(self, booking_id, keys=()):
        from Coach.payroll_supplements import verify_course_supplement

        return verify_course_supplement(source_statement=self.statement, booking_id=booking_id,
            amount=3000, note='QA checked', actor=self.user, award_keys=keys)

    def test_unchecked_awards_still_pay_and_only_selected_awards_are_reserved_after_a_move(self):
        for selected, expected in (((), (500, 500)), (('specified',), (0, 500)),
                                   (('specified', 'assistance'), (0, 0))):
            with self.subTest(selected=selected), transaction.atomic():
                options = self.options(self.booking_1.pk)
                self.assertEqual({kind: entry['amount'] for kind, entry in options.items()},
                                 {'specified': 500, 'assistance': 500})
                self.supplement(self.booking_1.pk, [options[kind]['key'] for kind in selected])
                Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0] + timedelta(days=5))
                january = self.calculate(JANUARY)
                self.assertEqual((january.specified_fees, january.assistance_pay), expected)
                self.assertFalse(january.lines.filter(booking=self.booking_1, line_type='course').exists())
                transaction.set_rollback(True)

    def test_paid_awards_are_hidden_and_stale_finance_selection_cannot_claim_twice(self):
        Booking.objects.filter(pk=self.booking_2.pk).update(date=DECEMBER[1] - timedelta(days=1))
        options = self.options(self.booking_2.pk)
        keys = [item['key'] for item in options.values()]
        row, created = self.supplement(self.booking_1.pk, keys)
        self.assertTrue(created)
        same, created = self.supplement(self.booking_1.pk, keys[::-1])
        self.assertFalse(created)
        self.assertEqual(same.pk, row.pk)
        self.assertEqual(self.options(self.booking_2.pk), {})
        with self.assertRaisesMessage(ValueError, '請重新載入並核對'):
            self.supplement(self.booking_2.pk, keys)
        self.assertEqual(PayrollCourseSupplement.objects.count(), 1)
        self.assertEqual(self.supplement(self.booking_2.pk)[0].included_awards, [])

    def test_unchecked_awards_stay_listed_and_settle_once_on_their_own(self):
        from Coach.payroll_supplements import supplement_choices, verify_course_supplement

        Booking.objects.filter(pk=self.booking_2.pk).update(date=DECEMBER[1] - timedelta(days=1))
        options = self.options(self.booking_1.pk)
        fee = {'source_statement': self.statement, 'booking_id': self.booking_1.pk, 'amount': 500,
               'note': 'QA fee', 'actor': self.user, 'fees_only': True}
        with self.assertRaisesMessage(ValueError, '請先登記本堂補計'):
            verify_course_supplement(**fee, award_keys=[options['specified']['key']])
        self.supplement(self.booking_1.pk)
        self.assertEqual({row['id']: row['fees_only'] for row in supplement_choices(self.statement)},
                         {self.booking_1.pk: True, self.booking_2.pk: False})
        self.supplement(self.booking_2.pk)
        for kind in ('specified', 'assistance'):
            left, = supplement_choices(self.statement)
            self.assertTrue(left['fees_only'])
            self.assertIn(kind, {award['kind'] for award in left['award_options']})
            with self.assertRaisesMessage(ValueError, '請勾選'):
                verify_course_supplement(**fee)
            self.assertTrue(verify_course_supplement(**fee, award_keys=[options[kind]['key']])[1])
            self.assertFalse(verify_course_supplement(**fee, award_keys=[options[kind]['key']])[1])
            with self.assertRaisesMessage(ValueError, '請重新載入並核對'):
                verify_course_supplement(**{**fee, 'note': 'QA again'}, award_keys=[options[kind]['key']])
        self.assertEqual(supplement_choices(self.statement), [])
        Booking.objects.filter(pk=self.booking_1.pk).update(date=JANUARY[0] + timedelta(days=5))
        january = self.calculate(JANUARY)
        self.assertEqual((january.course_pay, january.specified_fees, january.assistance_pay), (0, 0, 0))

    def test_awards_already_in_a_regular_payslip_are_not_offered(self):
        self.publish(self.calculate(JANUARY))
        self.assertEqual(self.options(self.booking_1.pk), {})

    def test_stale_draft_cannot_publish_awards_claimed_by_a_supplement(self):
        january = self.calculate(JANUARY)
        self.assertEqual((january.specified_fees, january.assistance_pay), (500, 500))
        self.supplement(self.booking_1.pk, [item['key'] for item in self.options(self.booking_1.pk).values()])
        with self.assertRaisesMessage(ValueError, '重新計算草稿'):
            self.publish(january)
        january = self.publish(self.calculate(JANUARY))
        self.assertEqual((january.specified_fees, january.assistance_pay), (0, 0))

    def test_supplement_charge_keys_survive_split_merge_coach_change_and_disabled_cutover(self):
        from booking.one_time_charges import complete_lesson_prices, merge_allocations, seed_allocations, store_allocations
        from Client.models import ModuleInfo, ModuleSetting

        module, _ = ModuleInfo.objects.get_or_create(module_sid='booking', defaults={'module_name': 'QA booking'})
        setting, _ = ModuleSetting.objects.update_or_create(client=self.client_tenant, module=module, defaults={
            'settings': {'lesson_completion_first_lesson_date': DECEMBER[0].isoformat()},
        })
        options = self.options(self.booking_1.pk)
        self.supplement(self.booking_1.pk, [item['key'] for item in options.values()])
        setting.settings = {}
        setting.save(update_fields=['settings'])

        replacement = Coach.objects.create(client=self.client_tenant, name='QA replacement')
        CoachPayRule.objects.create(coach=replacement, discipline='snowboard', hourly_rate=1000,
                                    specified_fee=500, assistance_hour_factor='0.5')
        sibling = Reservation.objects.create(group=self.group, preferred_coach=replacement, status='completed',
            course_type=self.course_type, coach_fee=1000, is_preferred_coach=True,
            equipment_assistance_time_slot=self.slot)
        Booking.objects.filter(pk=self.booking_1.pk).update(fee_snapshot={'course': 3000, 'coach': 1000})
        Booking.objects.filter(pk=self.booking_2.pk).update(fee_snapshot={'course': 2000, 'coach': 0})
        bookings = list(self.reservation.bookings.live())
        store_allocations(bookings, seed_allocations(self.reservation, bookings), record_empty=True)
        Booking.objects.filter(pk=self.booking_1.pk).update(reservation=sibling, date=JANUARY[0] + timedelta(days=5))
        Reservation.objects.filter(pk=self.reservation.pk).update(course_fee=2000, coach_fee=0)
        Reservation.objects.filter(pk=sibling.pk).update(course_fee=3000)
        self.reservation.refresh_from_db()
        sibling.refresh_from_db()
        moved = calculate_payroll_statement(coach=replacement, campus=self.campus,
            period_start=JANUARY[0], period_end=JANUARY[1])
        self.assertEqual((moved.course_pay, moved.specified_fees, moved.assistance_pay), (0, 0, 0))
        self.assertEqual(self.calculate(JANUARY).specified_fees, 0)

        source_bookings = list(sibling.bookings.live())
        target_bookings = list(self.reservation.bookings.live())
        self.assertTrue(complete_lesson_prices(sibling, source_bookings))
        self.assertTrue(complete_lesson_prices(self.reservation, target_bookings))
        merge_allocations(sibling, source_bookings, self.reservation, target_bookings)
        Booking.objects.filter(reservation=sibling).update(reservation=self.reservation)
        Reservation.objects.filter(pk=self.reservation.pk).update(course_fee=5000, coach_fee=1000)
        self.booking_1.refresh_from_db()
        self.assertEqual({award['key'] for award in self.booking_1.one_time_charge_allocations},
                         {award['key'] for award in options.values()})
        sibling.is_deleted = True
        sibling.save(update_fields=['is_deleted'], recalculate_fees=False)
        merged = self.calculate(JANUARY)
        self.assertEqual((merged.specified_fees, merged.assistance_pay), (0, 0))

    def test_finance_api_returns_awards_and_accepts_an_amount_below_reference(self):
        actor = self.user
        actor.is_staff = actor.is_superuser = True
        actor.save(update_fields=['is_staff', 'is_superuser'])
        api = APIClient()
        api.force_authenticate(actor)
        url = f'/api/admin/{self.client_tenant.internal_code}/payroll-statements/{self.statement.pk}/course-supplements/'
        before = api.get(url)
        self.assertEqual(before.status_code, 200, before.data)
        option, = before.data['data']['bookings']
        self.assertGreater(option['hourly_amount'], 0)
        keys = [award['key'] for award in option['award_options']]
        saved = api.post(url, {'booking_id': option['id'], 'amount': 1, 'note': 'QA low reference',
                               'verified': True, 'award_keys': keys}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        record, = api.get(url).data['data']['records']
        self.assertEqual(record['amount'], 1)
        self.assertEqual({award['key'] for award in record['included_awards']}, set(keys))
