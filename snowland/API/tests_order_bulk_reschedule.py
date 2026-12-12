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


class BulkRescheduleUnassignedAndSelectAllTests(TestCase):
    """不指定、沒有教練的待排課堂次；依篩選全選＋預覽；匯入時建立的人工排定可勾選放掉。"""

    setUp = BulkRescheduleTests.setUp
    coach = BulkRescheduleTests.coach
    bulk_url = BulkRescheduleTests.bulk_url
    manual = BulkRescheduleTests.manual
    order = BulkRescheduleTests.order
    post = BulkRescheduleTests.post
    state = BulkRescheduleTests.state
    result_for = BulkRescheduleTests.result_for

    preview_url = '/api/admin/snowland/orders/bulk-reschedule/preview/'

    def import_order(self, *, days=3, status='manual_assignment_needed', coach=None, batch=True, paid=True, **fields):
        from booking.operations import record_order_revision

        group, reservation = self.order(days=days)
        reservation.status = status
        reservation.preferred_coach = coach
        for key, value in fields.items():
            setattr(reservation, key, value)
        reservation.save()
        if coach:
            reservation.bookings.update(is_scheduled=True)
        Payment.objects.filter(reservation_group=group).update(
            status='paid' if paid else 'pending',
            DataJSON={'import_source': '內部導入', 'source_order_number': f'QA-{group.pk}'},
        )
        record_order_revision(group, change_type='create', reason='QA匯入',
                              import_metadata={'import_batch_id': 99} if batch else None)
        return group, reservation

    def post_json(self, url, body):
        return self.api.post(url, body, format='json')

    def test_reschedules_unassigned_manual_needed_lesson_and_failed_lesson(self):
        self.coach()
        needed_group, needed = self.import_order(days=3)
        failed_group, failed = self.import_order(days=4, status='auto_assignment_failed')
        response = self.post([needed_group.pk, failed_group.pk])
        for group, reservation in ((needed_group, needed), (failed_group, failed)):
            with self.subTest(order=group.pk):
                row = self.result_for(response, group)
                self.assertEqual(row['outcome'], 'rescheduled', row)
                self.assertIsNone(row['reservations'][0]['previous_coach'])
                coach_id, status, designated, scheduled = self.state(reservation)
                self.assertIsNotNone(coach_id)
                self.assertEqual((status, designated, scheduled), ('auto_assigned', False, [True]))
        self.assertEqual(OrderRevision.objects.get(group=needed_group, reason='批次改回自動排課').change_type, 'modify')

    def test_unassigned_lesson_that_cannot_be_scheduled_stays_unassigned_and_unchanged(self):
        group, reservation = self.import_order(days=3)  # 沒有任何教練可排
        row = self.result_for(self.post([group.pk]), group)
        self.assertEqual((row['outcome'], row['reason_code']), ('kept', 'no_coach'))
        self.assertEqual(self.state(reservation), (None, 'manual_assignment_needed', False, [False]))
        self.assertFalse(OrderRevision.objects.filter(group=group, reason='批次改回自動排課').exists())

    def test_customer_designated_without_coach_is_never_touched(self):
        self.coach()
        group, reservation = self.import_order(days=3, is_preferred_coach=True)
        row = self.result_for(self.post([group.pk]), group)
        self.assertEqual((row['outcome'], row['reason_code']), ('skipped', 'customer_designated'))
        self.assertEqual(self.state(reservation), (None, 'manual_assignment_needed', True, [False]))

    def test_unassigned_lesson_of_unpaid_import_or_regular_order_is_skipped_with_reason(self):
        self.coach()
        unpaid_group, unpaid = self.import_order(days=3, paid=False)
        regular_group, regular = self.order(days=4)
        regular.status = 'manual_assignment_needed'
        regular.save(update_fields=['status'])
        response = self.post([unpaid_group.pk, regular_group.pk])
        self.assertEqual(self.result_for(response, unpaid_group)['reason_code'], 'import_unpaid')
        self.assertEqual(self.result_for(response, regular_group)['reason_code'], 'not_eligible')
        self.assertEqual(self.state(unpaid)[1], 'manual_assignment_needed')
        self.assertEqual(self.state(regular)[1], 'manual_assignment_needed')

    def test_import_created_manual_assignment_is_kept_unless_the_checkbox_is_ticked(self):
        coach = self.coach()
        import_group, import_reservation = self.import_order(days=3, status='manually_assigned', coach=coach)
        later_group, later_reservation = self.order(days=4)
        self.manual(later_reservation, coach)
        response = self.post([import_group.pk, later_group.pk])
        row = self.result_for(response, import_group)
        self.assertEqual((row['outcome'], row['reason_code']), ('skipped', 'import_manual_kept'))
        self.assertEqual(self.state(import_reservation)[:2], (coach.pk, 'manually_assigned'))
        self.assertEqual(self.result_for(response, later_group)['outcome'], 'rescheduled', '非匯入建立的人工排定照舊放掉')

        ticked = self.post_json(self.bulk_url, {'order_ids': [import_group.pk], 'release_import_manual': True})
        self.assertEqual(self.result_for(ticked, import_group)['outcome'], 'rescheduled')
        self.assertEqual(self.state(import_reservation)[1], 'auto_assigned')

    def test_ticking_the_checkbox_never_releases_customer_designated_or_orders_without_import_batch(self):
        coach = self.coach()
        designated_group, designated = self.import_order(days=3, status='manually_assigned', coach=coach, is_preferred_coach=True)
        row = self.result_for(self.post_json(self.bulk_url, {
            'order_ids': [designated_group.pk], 'release_import_manual': True}), designated_group)
        self.assertEqual(row['reason_code'], 'customer_designated')
        self.assertEqual(self.state(designated)[:3], (coach.pk, 'manually_assigned', True))

    def test_release_flag_must_be_boolean(self):
        response = self.post_json(self.bulk_url, {'order_ids': [self.group.pk], 'release_import_manual': 'yes'})
        self.assertEqual(response.status_code, 400)

    def test_keep_manual_flag_must_be_boolean(self):
        for bad in ('yes', 1, None, []):
            with self.subTest(bad=bad):
                for url in (self.bulk_url, self.preview_url):
                    response = self.post_json(url, {'order_ids': [self.group.pk], 'keep_manual': bad})
                    self.assertEqual(response.status_code, 400, (url, bad, response.data))
        response = self.post_json(self.bulk_url, {'filters': {'date_basis': 'lesson'}, 'keep_manual': 'x'})
        self.assertEqual(response.status_code, 400)

    def test_retry_from_select_all_with_keep_manual_never_releases_backoffice_manual_lessons(self):
        """依篩選全選執行後，「再試一次」改以 order_ids 送出；帶 keep_manual 時仍不放掉後台手動排定。"""
        coach = self.coach()
        self.manual(self.reservation, coach)
        # 同一張單再加一堂「不指定、沒教練」的待排堂次（會被重新排課）。
        waiting = Reservation.objects.create(
            group=self.group, resort=self.resort, status='manual_assignment_needed', course_type=self.kind,
            course_template=self.template, max_ability_level='no_exp',
        )
        Booking.objects.create(reservation=waiting, date=timezone.localdate() + timedelta(days=3),
                               start_time=time(14), end_time=time(18), course_template=self.template)
        preview = self.post_json(self.preview_url, {'order_ids': [self.group.pk], 'keep_manual': True})
        self.assertEqual(preview.status_code, 200, preview.data)
        by_reservation = {row['reservation_id']: row for row in preview.data['data']['orders'][0]['reservations']}
        self.assertEqual(by_reservation[self.reservation.pk]['reason_code'], 'manual_kept')
        response = self.post_json(self.bulk_url, {'order_ids': [self.group.pk], 'keep_manual': True})
        self.assertEqual(response.status_code, 200, response.data)
        row = self.result_for(response, self.group)
        by_reservation = {item['reservation_id']: item for item in row['reservations']}
        self.assertEqual(by_reservation[self.reservation.pk]['reason_code'], 'manual_kept')
        self.assertEqual(by_reservation[self.reservation.pk]['outcome'], 'skipped')
        self.assertEqual(self.state(self.reservation)[:2], (coach.pk, 'manually_assigned'), '後台手動排定原封不動')
        # 沒帶旗標的 order_ids 模式仍維持單筆／手動勾選的既有行為（放掉重排）。
        again = self.post_json(self.bulk_url, {'order_ids': [self.group.pk]})
        self.assertNotEqual(
            {item['reservation_id']: item for item in self.result_for(again, self.group)['reservations']}[
                self.reservation.pk]['reason_code'], 'manual_kept')

    def test_preview_lists_orders_and_lessons_without_writing_anything(self):
        coach = self.coach()
        self.manual(self.reservation, coach)
        needed_group, needed = self.import_order(days=4)
        import_group, import_reservation = self.import_order(days=5, status='manually_assigned', coach=coach)
        designated_group, _ = self.import_order(days=6, is_preferred_coach=True)
        before = OrderRevision.objects.count()
        with patch('booking.scheduler.assign_coachs', side_effect=AssertionError('預覽不可排課')):
            response = self.post_json(self.preview_url, {
                'order_ids': [self.group.pk, needed_group.pk, import_group.pk, designated_group.pk]})
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        by_order = {row['order_id']: row for row in data['orders']}
        self.assertEqual(by_order[self.group.pk]['reservations'][0]['action'], 'release')
        self.assertEqual(by_order[self.group.pk]['reservations'][0]['coach']['id'], coach.pk)
        self.assertEqual(by_order[needed_group.pk]['reservations'][0]['action'], 'schedule')
        self.assertEqual(by_order[import_group.pk]['reservations'][0]['reason_code'], 'import_manual_kept')
        self.assertEqual(by_order[designated_group.pk]['reservations'][0]['reason_code'], 'customer_designated')
        lesson = by_order[needed_group.pk]['reservations'][0]['lessons'][0]
        self.assertEqual(lesson['date'], (timezone.localdate() + timedelta(days=4)).isoformat())
        self.assertEqual((lesson['start_time'], lesson['end_time']), ('09:00', '13:00'))
        self.assertEqual(data['summary'], {'orders': 4, 'release': 1, 'schedule': 1, 'skip': 2, 'orders_with_work': 2})
        self.assertEqual(OrderRevision.objects.count(), before)
        self.assertEqual(self.state(self.reservation)[:2], (coach.pk, 'manually_assigned'))
        self.assertEqual(self.state(needed)[:2], (None, 'manual_assignment_needed'))
        ticked = self.post_json(self.preview_url, {'order_ids': [import_group.pk], 'release_import_manual': True})
        self.assertEqual(ticked.data['data']['orders'][0]['reservations'][0]['action'], 'release')

    def retire_base_order(self):
        # setUp 的訂單狀態是 created、沒有教練，會被「依篩選全選」算進去；這幾個測試只看自己建的單。
        Reservation.objects.filter(pk=self.reservation.pk).update(status='completed')

    def test_select_all_uses_the_list_filters_and_the_backend_batches_by_lesson_date(self):
        self.retire_base_order()
        self.coach()
        groups = [self.import_order(days=day)[0] for day in (9, 7, 8)]
        outside, _ = self.import_order(days=40)
        first = timezone.localdate() + timedelta(days=7)
        filters = {'date_basis': 'lesson', 'start': first.isoformat(),
                   'end': (first + timedelta(days=5)).isoformat(), 'unassigned_coach': '1'}
        with patch('API.order_bulk_reschedule.MAX_ORDERS', 2):
            page = self.post_json(self.preview_url, {'filters': filters})
            self.assertEqual(page.status_code, 200, page.data)
            data = page.data['data']
            self.assertEqual(data['order_ids'], [groups[1].pk, groups[2].pk], '日期早的先處理')
            self.assertEqual((data['total_matching'], data['remaining'], data['has_more']), (3, 3, True))
            self.assertNotIn(outside.pk, data['order_ids'])
            rest = self.post_json(self.preview_url, {'filters': filters, 'after': data['next_after']})
            self.assertEqual(rest.data['data']['order_ids'], [groups[0].pk])
            self.assertFalse(rest.data['data']['has_more'])

    def test_select_all_execute_requires_the_previewed_batch_and_processes_only_that_batch(self):
        self.retire_base_order()
        self.coach()
        self.coach()
        groups = [self.import_order(days=day)[0] for day in (7, 8, 9)]
        filters = {'unassigned_coach': '1', 'search': ''}
        with patch('API.order_bulk_reschedule.MAX_ORDERS', 2):
            preview = self.post_json(self.preview_url, {'filters': filters}).data['data']
            stale = self.post_json(self.bulk_url, {'filters': filters, 'expected_order_ids': [groups[0].pk]})
            self.assertEqual(stale.status_code, 409)
            missing = self.post_json(self.bulk_url, {'filters': filters})
            self.assertEqual(missing.status_code, 409, '依篩選全選必須帶預覽的訂單清單')
            done = self.post_json(self.bulk_url, {
                'filters': filters, 'expected_order_ids': preview['order_ids']})
            self.assertEqual(done.status_code, 200, done.data)
            data = done.data['data']
            self.assertEqual(data['summary'], {'rescheduled': 2, 'kept': 0, 'skipped': 0})
            self.assertEqual(data['order_ids'], [groups[0].pk, groups[1].pk])
            self.assertTrue(data['has_more'])
            statuses = [Reservation.objects.get(group=group).status for group in groups]
            self.assertEqual(statuses, ['auto_assigned', 'auto_assigned', 'manual_assignment_needed'])
            nxt = self.post_json(self.preview_url, {'filters': filters, 'after': data['next_after']}).data['data']
            self.assertEqual(nxt['order_ids'], [groups[2].pk])

    def test_select_all_stays_within_the_staff_campus_and_rejects_unknown_filters(self):
        self.retire_base_order()
        self.coach()
        own, _ = self.import_order(days=3)
        foreign_group, foreign_reservation = self.order(days=3, campus=self.other_campus, resort=self.other_resort)
        foreign_reservation.status = 'manual_assignment_needed'
        foreign_reservation.save(update_fields=['status'])
        user = get_user_model().objects.create_user('qa-campus-selectall')
        profile = TenantStaffMembership.objects.create(
            client=self.tenant, user=user, is_manager=True, role='assistant',
            all_campuses=False, admin_permissions=['order_view', 'order_edit'],
        )
        profile.campuses.set([self.campus])
        api = APIClient()
        api.force_authenticate(user)
        response = api.post(self.preview_url, {'filters': {'unassigned_coach': '1'}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['order_ids'], [own.pk])
        bad = self.post_json(self.preview_url, {'filters': {'client_id': '1'}})
        self.assertEqual(bad.status_code, 400)

    def test_empty_select_all_gives_a_clear_message(self):
        response = self.post_json(self.preview_url, {'filters': {'search': 'no-such-order-xyz'}})
        self.assertEqual(response.status_code, 400)


class BulkRescheduleReviewRound1Tests(TestCase):
    """獨立審查第 1 輪：空批不卡死、依篩選全選不放後台手動排定、日期驗證、409、created 狀態、查詢數。"""

    setUp = BulkRescheduleUnassignedAndSelectAllTests.setUp
    coach = BulkRescheduleUnassignedAndSelectAllTests.coach
    bulk_url = BulkRescheduleTests.bulk_url
    preview_url = BulkRescheduleUnassignedAndSelectAllTests.preview_url
    manual = BulkRescheduleTests.manual
    order = BulkRescheduleTests.order
    post = BulkRescheduleTests.post
    state = BulkRescheduleTests.state
    result_for = BulkRescheduleTests.result_for
    import_order = BulkRescheduleUnassignedAndSelectAllTests.import_order
    post_json = BulkRescheduleUnassignedAndSelectAllTests.post_json
    retire_base_order = BulkRescheduleUnassignedAndSelectAllTests.retire_base_order

    # 審查第 1 條：整批都被跳過但後面還有單，預覽要給下一批游標，下一批要找得到可處理的單。
    def test_a_fully_skipped_batch_still_offers_a_cursor_and_the_next_batch_has_the_work(self):
        self.retire_base_order()
        self.coach()
        unpaid = [self.import_order(days=day, paid=False)[0] for day in (7, 8)]
        good, _ = self.import_order(days=9)
        filters = {'unassigned_coach': '1'}
        with patch('API.order_bulk_reschedule.MAX_ORDERS', 2):
            first = self.post_json(self.preview_url, {'filters': filters}).data['data']
            self.assertEqual(first['order_ids'], [group.pk for group in unpaid])
            self.assertEqual(first['summary']['orders_with_work'], 0)
            self.assertTrue(first['has_more'])
            self.assertIsNotNone(first['next_after'], '整批跳過時預覽也要帶游標，前端才能往下一批')
            second = self.post_json(self.preview_url, {'filters': filters, 'after': first['next_after']}).data['data']
            self.assertEqual(second['order_ids'], [good.pk])
            self.assertEqual(second['summary']['orders_with_work'], 1)

    def test_select_all_batches_skip_orders_that_can_never_be_processed(self):
        self.retire_base_order()
        coach = self.coach()
        # 匯入建立的人工排定（沒勾選項）、鎖定、客人指定、已開始：粗篩就排除，不佔批次名額。
        kept = [self.import_order(days=day, status='manually_assigned', coach=coach)[0] for day in (7, 8)]
        locked, _ = self.import_order(days=9, scheduling_locked=True)
        designated, _ = self.import_order(days=10, is_preferred_coach=True)
        good, _ = self.import_order(days=11)
        with patch('API.order_bulk_reschedule.MAX_ORDERS', 2):
            data = self.post_json(self.preview_url, {'filters': {'date_basis': 'lesson'}}).data['data']
        self.assertEqual(data['order_ids'], [good.pk])
        self.assertEqual(data['total_matching'], 1)
        self.assertTrue(set(data['order_ids']).isdisjoint({group.pk for group in kept} | {locked.pk, designated.pk}))

    # 審查第 2 條（小陌決定）：依篩選全選時，後台手動安排的人工排定一律不放。
    def test_select_all_never_releases_backoffice_manual_assignments_even_when_ticked(self):
        self.retire_base_order()
        coach = self.coach()
        manual_group, manual_reservation = self.order(days=7)
        self.manual(manual_reservation, coach)
        import_group, import_reservation = self.import_order(days=8, status='manually_assigned', coach=coach)
        filters = {'date_basis': 'lesson'}
        unticked = self.post_json(self.preview_url, {'filters': filters, 'release_import_manual': False})
        self.assertEqual(unticked.status_code, 400, '沒有可處理的單時要明確告知，不是放掉手動排定')
        for ticked in (self.post_json(self.preview_url, {'filters': filters, 'release_import_manual': True}),):
            self.assertEqual(ticked.data['data']['order_ids'], [import_group.pk])
            self.assertEqual(ticked.data['data']['orders'][0]['reservations'][0]['action'], 'release')
        done = self.post_json(self.bulk_url, {
            'filters': filters, 'release_import_manual': True, 'expected_order_ids': [import_group.pk]})
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(self.state(manual_reservation)[:2], (coach.pk, 'manually_assigned'), '後台手動安排的單原封不動')
        self.assertEqual(self.state(import_reservation)[1], 'auto_assigned')

    def test_plan_reports_manual_kept_for_non_import_orders_only_in_select_all_mode(self):
        from API.order_bulk_reschedule import _plan_order

        coach = self.coach()
        group, reservation = self.order(days=7)
        self.manual(reservation, coach)
        for release in (False, True):
            with self.subTest(release=release):
                filtered = _plan_order(group, release_import_manual=release, filters_mode=True)
                self.assertEqual(filtered[0]['code'], 'manual_kept')
        # 單筆／手動勾選的既有行為不變：非匯入的人工排定照舊放掉。
        self.assertIsNone(_plan_order(group, release_import_manual=False)[0]['code'])

    def test_select_all_release_only_touches_import_batch_orders_and_never_customer_designated(self):
        self.retire_base_order()
        coach = self.coach()
        designated_group, designated = self.import_order(
            days=7, status='manually_assigned', coach=coach, is_preferred_coach=True)
        no_batch_group, no_batch = self.import_order(days=8, status='manually_assigned', coach=coach, batch=False)
        batch_group, batch = self.import_order(days=9, status='manually_assigned', coach=coach)
        data = self.post_json(self.preview_url, {
            'filters': {'date_basis': 'lesson'}, 'release_import_manual': True}).data['data']
        self.assertEqual(data['order_ids'], [batch_group.pk], '沒有 import_batch_id 的匯入單與客人指定單都不在批次裡')
        self.assertEqual(self.state(designated)[:3], (coach.pk, 'manually_assigned', True))
        self.assertEqual(self.state(no_batch)[:2], (coach.pk, 'manually_assigned'))

    # 審查第 5 條
    def test_cursor_date_must_be_a_real_calendar_date(self):
        self.coach()
        for bad in ('2027-02-30', '2027-13-01', '0000-00-00'):
            with self.subTest(date=bad):
                response = self.post_json(self.preview_url, {
                    'filters': {'unassigned_coach': '1'}, 'after': {'date': bad, 'id': 1}})
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('分批游標無效', str(response.data))

    def test_execute_with_a_batch_that_emptied_after_preview_asks_for_a_new_preview_with_409(self):
        self.retire_base_order()
        self.coach()
        group, reservation = self.import_order(days=7)
        filters = {'unassigned_coach': '1'}
        preview = self.post_json(self.preview_url, {'filters': filters}).data['data']
        self.assertEqual(preview['order_ids'], [group.pk])
        Reservation.objects.filter(pk=reservation.pk).update(status='completed')
        response = self.post_json(self.bulk_url, {'filters': filters, 'expected_order_ids': preview['order_ids']})
        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn('重新預覽', response.data['msg'])

    # 審查第 6 條
    def test_created_status_without_coach_is_reschedulable(self):
        self.coach()
        group, reservation = self.import_order(days=7, status='created')
        row = self.result_for(self.post([group.pk]), group)
        self.assertEqual(row['outcome'], 'rescheduled', row)
        self.assertEqual(self.state(reservation)[1], 'auto_assigned')

    def test_created_status_of_unpaid_import_is_still_blocked(self):
        self.coach()
        group, reservation = self.import_order(days=7, status='created', paid=False)
        row = self.result_for(self.post([group.pk]), group)
        self.assertEqual((row['outcome'], row['reason_code']), ('skipped', 'import_unpaid'))
        self.assertEqual(self.state(reservation)[1], 'created')

    def test_preview_does_not_look_up_import_origin_per_order(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        coach = self.coach()
        groups = [self.import_order(days=7 + index, status='manually_assigned', coach=coach)[0] for index in range(6)]

        def count(ids):
            with CaptureQueriesContext(connection) as queries:
                response = self.post_json(self.preview_url, {'order_ids': ids})
            self.assertEqual(response.status_code, 200, response.data)
            return len(queries), queries

        few, _ = count([groups[0].pk, groups[1].pk])
        many, queries = count([group.pk for group in groups])
        per_order = (many - few) / 4
        self.assertLessEqual(per_order, 8, f'每張訂單約 {per_order} 個查詢')
        revision_lookups = [q for q in queries if 'booking_orderrevision' in q['sql'] and 'import_batch_id' in q['sql']]
        self.assertEqual(len(revision_lookups), 1, '匯入來源整批只查一次')
