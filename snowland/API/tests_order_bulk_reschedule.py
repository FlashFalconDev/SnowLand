from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from API import tests_order_assignment_scope as fixtures
from Client.models import Client
from Control.models import TenantStaffMembership
from Coursekit.models import CourseCategory, CourseType
from booking.models import Booking, OrderRevision, Payment, Reservation, ReservationGroup, SharedCourseClass
from booking.scheduler import assign_coachs as real_assign_coachs


class BulkRescheduleTests(TestCase):
    setUp = fixtures.OrderAssignmentScopeTests.setUp
    coach = fixtures.OrderAssignmentScopeTests.coach
    bulk_url = '/api/admin/snowland/orders/bulk-reschedule/'

    def manual(self, reservation, coach, **fields):
        reservation.preferred_coach = coach
        reservation.status = 'manually_assigned'
        for key, value in fields.items():
            setattr(reservation, key, value)
        reservation.save()
        reservation.bookings.update(is_scheduled=True)
        return reservation

    def order(self, *, days=3, campus=None, tenant=None, resort=None):
        group = ReservationGroup.objects.create(client=tenant or self.tenant, campus=campus or self.campus)
        reservation = Reservation.objects.create(
            group=group, resort=resort or self.resort, status='created', course_type=self.kind,
            course_template=self.template, max_ability_level='no_exp',
        )
        Booking.objects.create(reservation=reservation, date=timezone.localdate() + timedelta(days=days),
                               start_time=time(9), end_time=time(13), course_template=self.template)
        Payment.objects.create(reservation_group=group, status='pending')
        return group, reservation

    def post(self, ids, api=None):
        return (api or self.api).post(self.bulk_url, {'order_ids': ids}, format='json')

    def state(self, reservation):
        reservation.refresh_from_db()
        return (reservation.preferred_coach_id, reservation.status, reservation.is_preferred_coach,
                list(reservation.bookings.values_list('is_scheduled', flat=True)))

    def result_for(self, response, group):
        self.assertEqual(response.status_code, 200, response.data)
        return next(row for row in response.data['data']['results'] if row['order_id'] == group.pk)

    def test_reschedules_manual_lesson_with_revision_and_no_notification(self):
        original = self.coach()
        self.manual(self.reservation, original)
        before = OrderRevision.objects.filter(group=self.group).count()
        response = self.post([self.group.pk])
        row = self.result_for(response, self.group)
        self.assertEqual(row['outcome'], 'rescheduled', row)
        self.assertEqual(response.data['data']['summary'], {'rescheduled': 1, 'kept': 0, 'skipped': 0})
        coach_id, status, designated, scheduled = self.state(self.reservation)
        self.assertIsNotNone(coach_id)
        self.assertEqual(status, 'auto_assigned')
        self.assertFalse(designated)
        self.assertEqual(scheduled, [True])
        lesson = row['reservations'][0]
        self.assertEqual(lesson['previous_coach']['id'], original.pk)
        self.assertEqual(lesson['coach']['id'], coach_id)
        revisions = OrderRevision.objects.filter(group=self.group)
        self.assertEqual(revisions.count(), before + 1)
        self.assertEqual(revisions.latest('pk').reason, '批次改回自動排課')
        self.assertEqual(mail.outbox, [])

    def test_matches_single_order_save_and_schedule(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        twin, twin_reservation = self.order(days=5)
        self.manual(twin_reservation, coach)
        single = self.api.put(self.url, {
            'action': 'schedule', 'reservation_updates': [{'reservation_id': self.reservation.pk, 'coach_id': None}],
        }, format='json')
        self.assertEqual(single.status_code, 200, single.data)
        bulk = self.post([twin.pk])
        self.assertEqual(self.result_for(bulk, twin)['outcome'], 'rescheduled')
        self.assertEqual(self.state(self.reservation), self.state(twin_reservation))
        self.assertEqual(self.state(twin_reservation)[:2], (coach.pk, 'auto_assigned'))
        self.assertEqual(OrderRevision.objects.filter(group=self.group).count(),
                         OrderRevision.objects.filter(group=twin).count())

    def test_skips_customer_designated_locked_started_shared_and_photo_with_reasons(self):
        coach = self.coach()
        cases = {}
        group, reservation = self.order(days=4)
        cases['customer_designated'] = (group, self.manual(reservation, coach, is_preferred_coach=True))
        group, reservation = self.order(days=5)
        cases['locked'] = (group, self.manual(reservation, coach, scheduling_locked=True))
        group, reservation = self.order(days=-1)
        cases['started'] = (group, self.manual(reservation, coach))
        group, reservation = self.order(days=6)
        shared = SharedCourseClass.objects.create(
            client=self.tenant, campus=self.campus, resort=self.resort, template=self.template,
            date=timezone.localdate() + timedelta(days=6), start_time=time(9), end_time=time(13),
            ability_level='level1',
        )
        cases['shared_class'] = (group, self.manual(reservation, coach, shared_course_class=shared))
        group, reservation = self.order(days=7)
        photo_category = CourseCategory.objects.create(client=self.tenant, name='QA寫真', service_type='photo')
        photo_kind = CourseType.objects.create(category=photo_category, name='QA寫真服務')
        cases['photography'] = (group, self.manual(reservation, coach, course_type=photo_kind))
        before = {code: self.state(reservation) for code, (_, reservation) in cases.items()}

        response = self.post([group.pk for group, _ in cases.values()])
        for code, (group, reservation) in cases.items():
            with self.subTest(code=code):
                row = self.result_for(response, group)
                self.assertEqual((row['outcome'], row['reason_code']), ('skipped', code))
                self.assertTrue(row['message'])
                self.assertEqual(row['reservations'][0]['reason_code'], code)
                self.assertEqual(self.state(reservation), before[code])
                self.assertFalse(OrderRevision.objects.filter(group=group).exists())

    def test_skips_imported_order_when_unpaid_or_resort_auto_scheduling_is_off(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        self.payment.DataJSON = {'import_source': '內部導入', 'source_order_number': 'QA-001'}
        self.payment.save(update_fields=['DataJSON'])
        row = self.result_for(self.post([self.group.pk]), self.group)
        self.assertEqual(row['reason_code'], 'import_unpaid')
        self.payment.status = 'paid'
        self.payment.save(update_fields=['status'])
        self.resort.auto_scheduling_enabled = False
        self.resort.save(update_fields=['auto_scheduling_enabled'])
        row = self.result_for(self.post([self.group.pk]), self.group)
        self.assertEqual(row['reason_code'], 'resort_auto_off')
        self.assertEqual(self.state(self.reservation)[:2], (coach.pk, 'manually_assigned'))

    def test_keeps_original_coach_when_solver_fails_or_leaves_lesson_unassigned(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        before = self.state(self.reservation)
        for name, mocked in (
            ('solver failed', {'return_value': (False, {'error': '找不到教練', 'reservation_id': self.reservation.pk})}),
            ('solver silent', {'return_value': (True, {})}),
            ('solver error', {'side_effect': RuntimeError('boom')}),
        ):
            with self.subTest(name), patch('booking.scheduler.assign_coachs', **mocked):
                row = self.result_for(self.post([self.group.pk]), self.group)
                self.assertEqual(row['outcome'], 'kept', row)
                self.assertEqual(self.state(self.reservation), before)
                self.assertFalse(OrderRevision.objects.filter(group=self.group).exists())

    def test_keeps_original_coach_when_no_coach_is_available(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        coach.availability_status = 'unavailable'
        coach.save(update_fields=['availability_status'])
        row = self.result_for(self.post([self.group.pk]), self.group)
        self.assertEqual((row['outcome'], row['reason_code']), ('kept', 'no_coach'))
        self.assertEqual(self.state(self.reservation), (coach.pk, 'manually_assigned', False, [True]))

    def test_one_failed_order_does_not_stop_the_others(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        other, other_reservation = self.order(days=5)
        self.manual(other_reservation, coach)

        def flaky(reservations_to_assign=None, **kwargs):
            if any(row.group_id == self.group.pk for row in reservations_to_assign):
                raise RuntimeError('boom')
            return real_assign_coachs(reservations_to_assign, **kwargs)

        with patch('booking.scheduler.assign_coachs', side_effect=flaky):
            response = self.post([self.group.pk, other.pk])
        self.assertEqual(self.result_for(response, self.group)['outcome'], 'kept')
        self.assertEqual(self.result_for(response, other)['outcome'], 'rescheduled')
        self.assertEqual(self.state(self.reservation)[:2], (coach.pk, 'manually_assigned'))
        self.assertEqual(self.state(other_reservation)[:2], (coach.pk, 'auto_assigned'))

    def test_validates_selection_and_caps_at_fifty_orders(self):
        for body in ({}, {'order_ids': []}, {'order_ids': ['1']}, {'order_ids': [0]}, {'order_ids': 5}):
            with self.subTest(body=body):
                self.assertEqual(self.api.post(self.bulk_url, body, format='json').status_code, 400)
        response = self.post(list(range(1, 52)))
        self.assertEqual(response.status_code, 400)
        self.assertIn('50', response.data['msg'])
        self.assertEqual(self.post(list(range(100000, 100050))).status_code, 200)

    def test_requires_order_edit_and_own_campus(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        other_campus_order, other_reservation = self.order(campus=self.other_campus, resort=self.other_resort)
        self.manual(other_reservation, self.coach(campus=self.other_campus, resort=self.other_resort))
        user = get_user_model().objects.create_user('qa-campus-staff')
        profile = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, is_manager=True, role='assistant',
            all_campuses=False, admin_permissions=['order_view'],
        )
        profile.campuses.set([self.campus])
        api = APIClient()
        api.force_authenticate(user)
        self.assertEqual(self.post([self.group.pk], api).status_code, 403)

        profile.admin_permissions = ['order_view', 'order_edit']
        profile.save(update_fields=['admin_permissions'])
        denied = self.post([self.group.pk, other_campus_order.pk], api)
        self.assertEqual(denied.status_code, 403, denied.data)
        self.assertEqual(self.state(self.reservation)[1], 'manually_assigned')
        self.assertEqual(self.state(other_reservation)[1], 'manually_assigned')
        self.assertEqual(self.result_for(self.post([self.group.pk], api), self.group)['outcome'], 'rescheduled')

        profile.role = 'campus_manager'
        profile.save(update_fields=['role'])
        self.assertEqual(self.post([self.group.pk], api).status_code, 403)

    def test_other_tenant_order_is_not_found_and_untouched(self):
        other_tenant = Client.objects.get(internal_code='other')
        foreign = ReservationGroup.objects.create(client=other_tenant)
        reservation = Reservation.objects.create(group=foreign, status='manually_assigned', max_ability_level='no_exp')
        row = self.result_for(self.post([foreign.pk]), foreign)
        self.assertEqual((row['outcome'], row['reason_code']), ('skipped', 'not_found'))
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, 'manually_assigned')

    def test_list_filter_returns_manual_non_designated_orders(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        designated, reservation = self.order(days=4)
        self.manual(reservation, coach, is_preferred_coach=True)
        self.order(days=5)
        url = '/api/admin/snowland/orders/'
        response = self.api.get(url, {'manual_non_designated': '1', 'page_size': 1})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['total'], 1)
        self.assertEqual([row['id'] for row in response.data['data']['list']], [self.group.pk])
        self.assertEqual(self.api.get(url, {'manual_non_designated': 'x'}).status_code, 400)
