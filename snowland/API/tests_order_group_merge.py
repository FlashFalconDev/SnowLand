from datetime import time, timedelta
from uuid import uuid4

from django.contrib.admin.models import LogEntry
from django.test import TestCase
from django.utils import timezone

from API import tests_order_assignment_scope as fixtures
from Client.models import Client
from Resorts.models import Resorts
from booking.models import (
    Booking, CourseEvaluation, MemberDetail, OrderAmendment, OrderRevision, Payment, Reservation, ReservationGroup,
)


class OrderGroupMergeTests(TestCase):
    coach = fixtures.OrderAssignmentScopeTests.coach

    def setUp(self):
        fixtures.OrderAssignmentScopeTests.setUp(self)
        self.merge_url = f'/api/admin/snowland/orders/{self.group.id}/group-merge/'
        self.target = self.reservation
        Reservation.objects.filter(pk=self.target.pk).update(
            number_of_people=2, course_fee=5000, coach_fee=300, payment_amount=5300, total_fee=5300)
        self.target.refresh_from_db()
        self.source = self.make_reservation(days=3, fee=4000)

    def make_reservation(self, days, fee, group=None, resort=None):
        reservation = Reservation.objects.create(
            group=group or self.group, resort=resort or self.resort, course_type=self.kind,
            course_template=self.template, max_ability_level='no_exp', number_of_people=2, status='created',
            course_fee=fee, language_fee=0)
        Booking.objects.create(reservation=reservation, date=timezone.localdate() + timedelta(days=days),
                               start_time=time(9), end_time=time(13), course_template=self.template)
        return reservation

    def merge(self, source=None, target=None):
        return self.api.post(self.merge_url, {
            'source_reservation_id': (source or self.source).pk,
            'target_reservation_id': (target or self.target).pk}, format='json')

    def totals(self, group=None):
        group = group or self.group
        live = group.reservations.live()
        return (sum(r.payment_amount for r in live), Booking.objects.live().filter(reservation__group=group).count())

    def test_merge_keeps_total_and_booking_count_and_soft_deletes_source(self):
        before = self.totals()
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.totals(), before)
        self.source.refresh_from_db()
        self.target.refresh_from_db()
        self.assertTrue(self.source.is_deleted)
        self.assertEqual(self.target.bookings.live().count(), 2)
        self.assertEqual(self.target.payment_amount, 5300 + 4000)
        revision = OrderRevision.objects.filter(group=self.group).latest('version')
        self.assertEqual(revision.difference_amount, 0)
        self.assertIn('併入同組', revision.reason)
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.target.pk), change_message__contains='併入同組').exists())

    def test_no_coach_leaves_group_for_auto_scheduling(self):
        self.assertEqual(self.merge().status_code, 200)
        self.target.refresh_from_db()
        self.assertIsNone(self.target.preferred_coach_id)
        self.assertFalse(self.target.bookings.live().filter(is_scheduled=True).exists())

    def test_target_coach_is_applied_to_moved_bookings(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=self.target).update(is_scheduled=True)
        response = self.merge()
        self.assertEqual(response.status_code, 200, response.data)
        self.target.refresh_from_db()
        self.assertEqual(self.target.preferred_coach_id, coach.pk)
        self.assertEqual(self.target.bookings.live().filter(is_scheduled=True).count(), 2)

    def test_coach_conflict_blocks_and_changes_nothing(self):
        coach = self.coach()
        Reservation.objects.filter(pk=self.target.pk).update(preferred_coach=coach, status='manually_assigned')
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        busy = self.make_reservation(days=3, fee=1, group=other_group)
        Reservation.objects.filter(pk=busy.pk).update(preferred_coach=coach, status='manually_assigned')
        Booking.objects.filter(reservation=busy).update(is_scheduled=True)
        before = self.totals()
        response = self.merge()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(self.totals(), before)
        self.source.refresh_from_db()
        self.assertFalse(self.source.is_deleted)
        self.assertEqual(self.source.bookings.live().count(), 1)
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(), 0)

    def test_only_source_has_coach_is_rejected(self):
        Reservation.objects.filter(pk=self.source.pk).update(preferred_coach=self.coach())
        self.assertEqual(self.merge().status_code, 400)

    def test_paid_order_gets_no_amendment(self):
        Payment.objects.filter(pk=self.payment.pk).update(status='paid')
        self.assertEqual(self.merge().status_code, 200)
        self.assertFalse(OrderAmendment.objects.filter(group=self.group).exists())

    def test_started_lessons_are_blocked(self):
        Booking.objects.filter(reservation=self.source).update(date=timezone.localdate() - timedelta(days=1))
        response = self.merge()
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_evaluated_lessons_are_blocked(self):
        MemberDetail.objects.create(reservation=self.target, insurance_data={'full_name': 'QA'})
        member = MemberDetail.objects.create(reservation=self.source, insurance_data={'full_name': 'QA'})
        CourseEvaluation.objects.create(booking=self.source.bookings.get(), member=member)
        self.assertEqual(self.merge().status_code, 409)
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_unsettled_amendment_blocks(self):
        from booking.operations import record_order_revision
        revision = record_order_revision(self.group, user=None)
        OrderAmendment.objects.create(
            group=self.group, revision=revision, request_key=uuid4(), request_fingerprint='x', reason='t',
            previous_total=1, new_total=2, difference_amount=1, balance_amount=1, status='topup_due')
        response = self.merge()
        self.assertEqual(response.status_code, 409)
        self.assertIn('尚未結清', response.data['msg'])

    def test_cross_order_is_rejected(self):
        other_group = ReservationGroup.objects.create(client=self.tenant, campus=self.campus)
        foreign = self.make_reservation(days=3, fee=100, group=other_group)
        response = self.merge(source=foreign)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Reservation.objects.get(pk=foreign.pk).is_deleted)

    def test_cross_resort_headcount_and_course_type_are_rejected(self):
        Reservation.objects.filter(pk=self.source.pk).update(resort=self.other_resort)
        self.assertIn('雪場', self.merge().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(resort=self.resort, number_of_people=3)
        self.assertIn('人數', self.merge().data['msg'])
        Reservation.objects.filter(pk=self.source.pk).update(number_of_people=2, course_type=None)
        self.assertIn('課程類型', self.merge().data['msg'])
        self.assertFalse(Reservation.objects.get(pk=self.source.pk).is_deleted)

    def test_candidates_lists_reasons(self):
        Reservation.objects.filter(pk=self.source.pk).update(number_of_people=3)
        response = self.api.get(f'{self.merge_url}?source={self.source.pk}')
        self.assertEqual(response.status_code, 200)
        row, = response.data['data']['targets']
        self.assertFalse(row['eligible'])
        self.assertIn('人數', row['reason'])
