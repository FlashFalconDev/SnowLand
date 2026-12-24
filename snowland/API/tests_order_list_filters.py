import csv
import io
from datetime import date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from Client.models import Client, ModuleInfo, ModuleSetting
from Coach.models import Coach
from Control.models import TenantStaffMembership
from Resorts.models import Campus
from booking.models import Booking, CancellationRequest, OrderAmendment, OrderRevision, Payment, Reservation, ReservationGroup


class OrderListFilterTests(TestCase):
    url = '/api/admin/snowland/orders/'
    first = date(2026, 12, 1)
    last = date(2026, 12, 3)

    @classmethod
    def setUpTestData(cls):
        cls.tenant = Client.objects.create(name='測試租戶', internal_code='snowland')
        cls.campus = Campus.objects.create(client=cls.tenant, name='測試校區', code='east')
        cls.coach = Coach.objects.create(client=cls.tenant, name='測試教練')
        cls.hq = User.objects.create_superuser('filter-hq', password='test-password')

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.hq)

    def order(self, *, created=None, campus=None):
        group = ReservationGroup.objects.create(client=self.tenant, campus=campus or self.campus)
        if created:
            local_time = datetime.combine(created, time(0, 30), tzinfo=ZoneInfo('Asia/Taipei'))
            ReservationGroup.objects.filter(pk=group.pk).update(created_at=local_time)
        return group

    def reservation(self, order, *days, coach=None, status='created'):
        reservation = Reservation.objects.create(group=order, preferred_coach=coach, status=status)
        Booking.objects.bulk_create([
            Booking(reservation=reservation, date=day, start_time=time(9), end_time=time(11), is_scheduled=bool(coach))
            for day in days
        ])
        return reservation

    def orders(self, **filters):
        response = self.api.get(self.url, filters)
        self.assertEqual(response.status_code, 200, response.data)
        return [row['id'] for row in response.data['data']['list']]

    def test_created_dates_include_both_boundaries_in_local_time(self):
        first = self.order(created=self.first)
        last = self.order(created=self.last)
        self.order(created=self.first - timedelta(days=1))
        self.order(created=self.last + timedelta(days=1))
        self.assertEqual(self.orders(date_basis='created', start=self.first, end=self.last), [last.pk, first.pk])

        self.reservation(first, self.last + timedelta(days=1))
        self.reservation(last, self.last, coach=self.coach)
        self.assertEqual(self.orders(date_basis='created', start=self.first, end=self.last, unassigned_coach='1'), [first.pk])

    def test_lesson_dates_include_both_boundaries_and_deduplicate_orders(self):
        multi = self.order()
        self.reservation(multi, self.first, self.last)
        first = self.order()
        self.reservation(first, self.first)
        last = self.order()
        self.reservation(last, self.last, coach=self.coach)
        cancelled = self.order()
        self.reservation(cancelled, self.first, status='cancelled')
        deleted = self.order()
        self.reservation(deleted, self.first).bookings.update(is_deleted=True)
        outside = self.order()
        self.reservation(outside, self.first - timedelta(days=1))
        self.assertCountEqual(self.orders(date_basis='lesson', start=self.first, end=self.last),
                              [multi.pk, first.pk, last.pk])

    def test_unassigned_requires_same_lesson_when_filtering_by_lesson_date(self):
        mixed = self.order()
        self.reservation(mixed, self.first, coach=self.coach)
        self.reservation(mixed, self.last + timedelta(days=1))
        matching = self.order()
        self.reservation(matching, self.last)
        self.reservation(matching, self.first, coach=self.coach)
        assigned = self.order()
        self.reservation(assigned, self.last, coach=self.coach)
        self.reservation(assigned, self.first, status='cancelled')
        self.assertEqual(self.orders(date_basis='lesson', start=self.first, end=self.last, unassigned_coach='1'),
                         [matching.pk])
        self.assertCountEqual(self.orders(unassigned_coach='1'), [mixed.pk, matching.pk])

    def test_invalid_parameters_return_actionable_messages(self):
        for params, message in (
            ({'date_basis': 'payment'}, '日期依據'),
            ({'start': self.first}, '同時填寫'),
            ({'end': self.first}, '同時填寫'),
            ({'start': '20261201', 'end': self.last}, 'YYYY-MM-DD'),
            ({'start': self.last, 'end': self.first}, '366 天'),
            ({'start': self.first, 'end': self.first + timedelta(days=366)}, '366 天'),
            ({'unassigned_coach': 'yes'}, '0 或 1'),
        ):
            with self.subTest(params=params):
                response = self.api.get(self.url, params)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(message, response.data['msg'])
        self.assertEqual(self.orders(start=self.first, end=self.first + timedelta(days=365)), [])

    def test_campus_manager_only_matches_visible_lessons_in_their_campus(self):
        manager = User.objects.create_user('filter-manager')
        profile = TenantStaffMembership.objects.create(
            client=self.tenant, user=manager, is_manager=True, role='campus_manager',
            admin_permissions=['order_view'],
        )
        profile.campuses.add(self.campus)
        self.api.force_authenticate(manager)
        today = timezone.localdate()
        outside = today + timedelta(days=11)
        visible = self.order()
        self.reservation(visible, today + timedelta(days=10))
        mixed = self.order()
        self.reservation(mixed, today, coach=self.coach)
        self.reservation(mixed, outside)
        other = Campus.objects.create(client=self.tenant, name='另一校區', code='west')
        self.reservation(self.order(campus=other), today)
        self.assertCountEqual(self.orders(), [visible.pk, mixed.pk])
        self.assertEqual(self.orders(unassigned_coach='1'), [visible.pk])
        self.assertEqual(self.orders(date_basis='lesson', start=outside, end=outside), [])

    def amendment(self, group, status='topup_due', amount=100, native=None, deleted=False, revision_deleted=False):
        revision = OrderRevision.objects.create(
            group=group, version=group.revisions.count() + 1, is_deleted=revision_deleted,
        )
        return OrderAmendment.all_objects.create(
            group=group, revision=revision, request_key=uuid4(), request_fingerprint='test',
            reason='fixture', previous_total=1000, new_total=1100, difference_amount=100,
            balance_amount=amount, status=status, is_deleted=deleted,
            currency_snapshot={} if native is None else {'currency': 'JPY', 'balance_amount': native},
        )

    def topup_order(self, *, payment='paid', reservation_status='created', **amendment):
        group = self.order(created=self.first)
        self.reservation(group, self.first, status=reservation_status)
        if payment:
            Payment.objects.create(reservation_group=group, status=payment)
        self.amendment(group, **amendment)
        return group

    def test_unreported_topups_exclude_inactive_and_nonpositive_balances(self):
        due = self.topup_order()
        native = self.topup_order(amount=0, native=300)
        reported = self.topup_order(status='topup_reported')
        for status in ('settled', 'cancelled', 'superseded', 'refund_due', 'refund_account_due', 'included_in_order', 'no_difference'):
            self.topup_order(status=status)
        for payment in ('unpaid', 'pending', 'refunded', 'expired', None):
            self.topup_order(payment=payment)
        self.topup_order(amount=0)
        self.topup_order(amount=-100)
        self.topup_order(amount=100, native=0)
        self.topup_order(amount=100, native=-100)
        self.topup_order(deleted=True)
        self.topup_order(revision_deleted=True)
        self.topup_order(reservation_status='cancelled')
        self.topup_order(reservation_status='deleted')
        cancelling = self.topup_order()
        CancellationRequest.objects.create(group=cancelling, reason='schedule', status='requested')
        stale_paid = self.topup_order()
        Payment.objects.create(reservation_group=stale_paid, status='refunded')
        Payment.objects.create(reservation_group=due, status='paid')
        Payment.objects.create(reservation_group=due, status='unpaid', is_deleted=True)
        self.amendment(due)
        self.amendment(due, status='superseded')
        self.assertCountEqual(self.orders(payment_status='topup_due'), [due.pk, native.pk])

        module = ModuleInfo.objects.create(module_sid='booking', module_name='booking')
        ModuleSetting.objects.create(client=self.tenant, module=module, settings={'order_refund_charge_enabled': True})
        self.assertCountEqual(
            self.orders(workflow='payments', balance_status='topup', payment_status='topup_due'),
            [due.pk, native.pk],
        )
        self.assertIn(reported.pk, self.orders(workflow='payments', balance_status='topup', page_size=100))
        self.assertEqual(self.orders(workflow='payments', balance_status='refund', payment_status='topup_due'), [])

    def test_unreported_topups_paginate_and_export_same_order_scope(self):
        due = self.topup_order()
        other = self.topup_order()
        self.topup_order(status='topup_reported')
        self.amendment(due)
        Payment.objects.create(reservation_group=due, status='paid')
        self.reservation(due, self.first)
        filters = {'payment_status': 'topup_due', 'start': self.first, 'end': self.last, 'date_basis': 'created'}
        ids = []
        for page in (1, 2):
            response = self.api.get(self.url, {**filters, 'page': page, 'page_size': 1})
            self.assertEqual(response.status_code, 200, response.data)
            data = response.data['data']
            self.assertEqual((data['total'], data['total_pages'], data['page']), (2, 2, page))
            ids.extend(row['id'] for row in data['list'])
        self.assertCountEqual(ids, [due.pk, other.pk])
        self.assertEqual(self.orders(**filters, search=due.order_number), [due.pk])
        self.assertEqual(self.orders(**{**filters, 'start': self.last}), [])
        self.assertEqual(self.orders(**filters, status='cancelled'), [])
        self.assertCountEqual(self.orders(**filters, unassigned_coach='1'), ids)
        unassigned_ids = []
        for page in (1, 2):
            response = self.api.get(self.url, {**filters, 'unassigned_coach': '1', 'page': page, 'page_size': 1})
            self.assertEqual(response.status_code, 200, response.data)
            data = response.data['data']
            self.assertEqual((data['total'], data['total_pages'], data['page']), (2, 2, page))
            unassigned_ids.extend(row['id'] for row in data['list'])
        self.assertCountEqual(unassigned_ids, ids)

        response = self.api.get(self.url + 'export/', filters)
        self.assertEqual(response.status_code, 200, response.content)
        rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
        self.assertCountEqual([row[0] for row in rows[1:]], [due.order_number, due.order_number, other.order_number])
        response = self.api.get(self.url + 'export/', {**filters, 'export': 'xlsx', 'search': other.order_number})
        self.assertEqual(response.status_code, 200, response.content)
        from openpyxl import load_workbook
        rows = list(load_workbook(io.BytesIO(response.content)).active.values)
        self.assertEqual([row[0] for row in rows[1:]], [other.order_number])
        response = self.api.get(self.url + 'export/', {'start': self.first, 'end': self.last})
        self.assertEqual(len(list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))), 5)
